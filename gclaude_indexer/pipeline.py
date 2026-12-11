# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The chain of steps, without the interface: their order, what runs before
and after each one, and the `run` table (time per step, effective engine,
model) that `quality.compare_runs` reads.

The interface (`web/background_runs.py`) adds threads, progress and the
pause button around it; `tools/index_folder.py` runs it from start to
finish on one connection. Both go through here, so a step that gains a
"before" or an "after" gains it for both.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .auto_settings import resolve_auto_settings
from .config import ProjectConfig
from .conversion import convert
from .extraction import extract_pages
from .file_status import CONVERSION_FINISHED, EXTRACTION_FINISHED, WINDOW_DONE, in_params
from .invalidation import apply_pending_changes
from .orchestrator import EngineDecision, decide_engine, run_classification
from .run_control import OperationCancelled
from .scanning import scan
from .update_plan import SourceFolderUnavailable, stale_page_paths
from .windows_prep import prepare_windows

STEP_ORDER: tuple[str, ...] = ("scan", "conversion", "extraction", "windows", "classification")

# Every `step` an event is recorded under (`events.record_event`), each with a
# `step.<step>.title` label for the live log. The ones outside `STEP_ORDER`
# record real events but are not steps of the chain: `STEP_ORDER` drives
# `next_pending_step`/`step_status` (the progress table and the "Run next
# step"/"Run all steps" buttons), and `import` has its own button,
# `diagnostics` runs inside classification, `update` before the scan,
# `relocation` when the output folder moves, `instructions` when the user's
# part of the project instructions repeats the automatic block. The step
# names are stored in `event.step`, so they never change.
# Every recorded step is here.
LOG_STEPS: frozenset[str] = frozenset(STEP_ORDER) | {"import", "diagnostics", "update", "relocation", "instructions"}


class SourceFolderMissing(Exception):
    """The project opens with its source folder offline (pen drive, network,
    another machine's Drive); the steps that read the originals
    (`STEPS_READING_SOURCE`) do not: a missing folder would look like an
    empty collection."""

    def __init__(self, path: str):
        super().__init__(path)
        self.path = path


# The steps that read the original files. Windows and classification read
# only the database (and the output folder), so they run with the source
# folder offline.
STEPS_READING_SOURCE: frozenset[str] = frozenset({"scan", "conversion", "extraction"})


def _apply_pending_changes(
    conn, config, *, should_stop=None, language=None, listed=None, warn_unverified=True,
) -> bool:
    """What changed in the folder is invalidated before the scan records it
    (see `invalidation.apply_pending_changes`). An unreachable folder or a
    pause leaves the index as it was: the scan right after finds the same
    folder, or stops at once. `False` in that case: the warning about the
    unverified files may not have gone out."""
    try:
        apply_pending_changes(
            conn, config, language=language, should_stop=should_stop, listed=listed,
            warn_unverified=warn_unverified,
        )
    except (SourceFolderUnavailable, OperationCancelled):
        return False
    return True


# Every step function takes the same keyword-only options and ignores the
# ones it has no use for:
#   should_stop      cooperative pause (`run_control.py`);
#   language         language of the log;
#   files            scan only: the walk the caller already made;
#   on_progress      scan only: `(files_done, bytes_done)`;
#   run_state        dict shared by the steps of one execution;
#   decision         classification only: the engine decided for this run;
#   resolve_settings scan only: resolve window, overlap, characters per page
#                    and OCR language from what the scan found.


def _scan_step(
    conn, config, *, should_stop=None, language=None, files=None, on_progress=None, run_state=None,
    resolve_settings=True, **_options,
):
    applied = _apply_pending_changes(conn, config, should_stop=should_stop, language=language, listed=files)
    if applied and run_state is not None:
        # This run's warning about the unverified files has already gone out
        # (or there was none to give).
        run_state["unverified_warned"] = True
    result = scan(conn, config, should_stop=should_stop, language=language, files=files, on_progress=on_progress)
    if getattr(result, "released_copies", None) and (should_stop is None or not should_stop()):
        # The original of a copy changed content and the scan released the
        # copy. Without this second pass the copy stays out of the index
        # until the next run: its row is gone, and the first scan has
        # already gone past it (or saw it, in memory, as a copy). The
        # automatic update, run again, sees the copy as a new document and
        # invalidates its group; the scan records it. Only once: the second
        # pass changes nobody's content, so it releases no copy, and a
        # folder that never stops changing cannot hold the run here. The
        # listing is the same (the folder did not change), and the warning
        # about the unverified files already went out in the first pass.
        if _apply_pending_changes(
            conn, config, should_stop=should_stop, language=language, listed=files, warn_unverified=False,
        ):
            again = scan(conn, config, should_stop=should_stop, language=language, files=files)
            result.discovered += again.discovered
            result.updated += again.updated
            result.waiting_updated += again.waiting_updated
            result.released_copies |= again.released_copies
    if resolve_settings and (should_stop is None or not should_stop()):
        # Window, overlap, characters per page and OCR language come from
        # what the scan found (`auto_settings.py`). A paused scan does not
        # resolve them: the inventory is half done, and the next scan, which
        # completes it, is the one that decides.
        resolve_auto_settings(conn, config, language=language)
    return result


def _conversion_step(conn, config, *, should_stop=None, language=None, **_options):
    return convert(conn, config, should_stop=should_stop, language=language)


def _extraction_step(conn, config, *, should_stop=None, language=None, run_state=None, **_options):
    # "Continue" starts the chain here, past the scan: a database
    # left with stale pages would stop on them again. Repaired files go
    # back to 'discovered' and are read again by the next run.
    if stale_page_paths(conn):
        # The warning about the unverified files only goes out here when the
        # run started at the extraction; the scan of the same chain has
        # already given it.
        warned = bool(run_state and run_state.get("unverified_warned"))
        _apply_pending_changes(
            conn, config, should_stop=should_stop, language=language, warn_unverified=not warned,
        )
    return extract_pages(conn, config, should_stop=should_stop, language=language)


def _windows_step(conn, config, *, should_stop=None, language=None, **_options):
    return prepare_windows(conn, config, should_stop=should_stop, language=language)


def _classification_step(conn, config, *, should_stop=None, language=None, decision=None, **_options):
    return run_classification(conn, config, should_stop=should_stop, language=language, decision=decision)


STEP_FUNCTIONS: dict[str, Callable] = {
    "scan": _scan_step,
    "conversion": _conversion_step,
    "extraction": _extraction_step,
    "windows": _windows_step,
    "classification": _classification_step,
}


# Which `file.status` values mean "this step is done with this file", per
# step. Shared by the `run` record and the interface's count, total and
# weight queries, so they can never disagree about what counts as finished.
DONE_STATUSES: dict[str, tuple[str, ...]] = {
    "conversion": CONVERSION_FINISHED,
    "extraction": EXTRACTION_FINISHED,
}


def count_files_in(conn, statuses: tuple[str, ...]) -> int:
    marks, values = in_params(statuses)
    return conn.execute(f"SELECT COUNT(*) FROM file WHERE status IN ({marks})", values).fetchone()[0]


def done_count(conn, step: str) -> int:
    """How much of `step`'s work the database shows as done: rows in `file`
    for the scan, finished files for conversion and extraction, groups with
    windows, classified windows. The difference across a step is the
    `items` of its `run` row."""
    if step == "scan":
        return conn.execute("SELECT COUNT(*) FROM file").fetchone()[0]
    if step in DONE_STATUSES:
        return count_files_in(conn, DONE_STATUSES[step])
    if step == "windows":
        return conn.execute("SELECT COUNT(DISTINCT group_key) FROM window").fetchone()[0]
    if step == "classification":
        return conn.execute("SELECT COUNT(*) FROM window WHERE status = ?", (WINDOW_DONE,)).fetchone()[0]
    return 0


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


@dataclass(frozen=True)
class StepRun:
    """A step that has started: its open `run` row, the count it started
    from and the engine decided for it."""

    step: str
    run_id: int
    baseline: int
    decision: EngineDecision


@dataclass(frozen=True)
class StepResult:
    """A finished step: its `run` row and what the step returned."""

    run: StepRun
    value: object  # what the step function returned


def begin_step(
    conn, config: ProjectConfig, step: str, *, language: str | None = None,
    decision: EngineDecision | None = None,
) -> StepRun:
    """Checks the source folder (only for `STEPS_READING_SOURCE`), decides
    the engine and opens the step's `run` row. A missing folder raises
    `SourceFolderMissing` before anything is recorded.

    `run.engine` is the *effective* engine (`decide_engine` resolves the
    "automatic" sentinel to the engine that will run), not the configured
    one: recording "automatic" while `item.engine` receives `rules` or
    `local` would leave the benchmark (`quality.compare_runs`), which
    groups by one and queries the other, unable to match them. The
    classification step receives this same decision instead of deciding
    again. `decision` passed in: the caller already decided for the whole
    execution."""
    if step in STEPS_READING_SOURCE and not Path(config.source_folder).is_dir():
        raise SourceFolderMissing(config.source_folder)
    if decision is None:
        decision = decide_engine(conn, config, language=language)
    baseline = done_count(conn, step)
    cursor = conn.execute(
        """
        INSERT INTO run (step, engine, model, parallelism, started_at, items, ok)
        VALUES (?, ?, ?, ?, ?, 0, 0)
        """,
        (step, decision.engine, decision.model, config.parallelism, _now()),
    )
    conn.commit()
    return StepRun(step=step, run_id=cursor.lastrowid, baseline=baseline, decision=decision)


def call_step(conn, config: ProjectConfig, run: StepRun, **options):
    """Runs the step function itself, with the decision `begin_step` took.
    Looked up at call time, so a test that swaps an entry of
    `STEP_FUNCTIONS` reaches every caller."""
    return STEP_FUNCTIONS[run.step](conn, config, decision=run.decision, **options)


def finish_step(conn, run: StepRun, *, ok: bool) -> None:
    """Closes the step's `run` row. Never raises: the timing record never
    brings down the step itself."""
    try:
        items = max(0, done_count(conn, run.step) - run.baseline)
        conn.execute(
            "UPDATE run SET finished_at = ?, items = ?, ok = ? WHERE id = ?",
            (_now(), items, int(ok), run.run_id),
        )
        conn.commit()
    except Exception:
        pass


def run_step(
    conn, config: ProjectConfig, step: str, *,
    should_stop: Callable[[], bool] | None = None,
    language: str | None = None,
    decision: EngineDecision | None = None,
    **options,
) -> StepResult:
    """One step on one connection, from `begin_step` to `finish_step`.

    A step that raises leaves its uncommitted writes out (rolled back, as
    closing the connection would) and its `run` row closed with `ok = 0`;
    the exception goes on to the caller."""
    run = begin_step(conn, config, step, language=language, decision=decision)
    ok = False
    try:
        value = call_step(conn, config, run, should_stop=should_stop, language=language, **options)
        ok = True
    finally:
        if not ok:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        finish_step(conn, run, ok=ok)
    return StepResult(run=run, value=value)
