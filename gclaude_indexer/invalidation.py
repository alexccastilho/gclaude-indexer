# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Applying an `UpdatePlan`. The only thing in the project that deletes.

Everything here runs inside one transaction: either the database ends
consistent in the new state, or it stays consistent in the old one. A
half-applied invalidation — windows discarded but the pages that fed them
still numbered the old way — is worse than no update at all, because
nothing downstream can tell it happened.

Disk deletions are deliberately kept *outside* that transaction, and
strictly after it. A `.txt` unlinked before the commit could be lost to a
rollback that keeps its `window` row, leaving a window whose text file no
longer exists — a state the classification step cannot recover from on its
own. The doomed paths are collected while the transaction runs and
unlinked only once it has committed.

What it does NOT touch: `item`. `import_items` already wipes and rebuilds
that table on every run, so invalidating it here would be work done twice.

What it *does* have to touch, and for the opposite reason: the classified
items in `<output>/raw_items.jsonl`. That file is append-only and is
re-read whole on every import, so nothing else in the pipeline ever
removes anything from it — the rebuild of `item` faithfully rebuilds the
stale lines too. See `_prune_raw_items`.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import ProjectConfig
from .fulltext import remove_file as remove_from_search
from .workdir import converted_artifact_path
from .events import record_event
from .file_status import (
    CONVERTED, DISCOVERED, DUPLICATE, KEEP_SAME_BYTES, OUT_OF_INDEX, RENUMBER_FROM_INTERMEDIATE, in_params,
    reset_to_discovered,
)
from . import raw_items
from .paths import resolve_within
from .run_control import checkpoint
from .update_plan import (
    FileChange, UpdatePlan, build_update_plan, detect_changes, plan_from_changes, removal_needs_confirmation,
)
from .windows_prep import window_base_names, window_key, window_spans


class PlanExpired(RuntimeError):
    """The folder changed between the diagnosis and the confirmation.

    The plan is a photograph, and Drive keeps syncing while the user reads
    the screen. Applying a stale plan would write one thing having shown
    another, so this is a safety property rather than an error path: the
    caller is expected to rebuild the plan and show it again.

    Nothing at all is written on this path — not even an event row. That
    is why the check uses `detect_changes` rather than
    `build_update_plan`, which can commit a layout-mismatch warning.
    """


@dataclass
class InvalidationResult:
    """What the application actually did — counted from the rows the
    database reported affected, not from what the plan predicted. The two
    can legitimately differ (a window the plan expected was never written
    to the table), and the honest number is the one that happened.

    `windows_orphaned` counts the `.txt` files whose row was deleted but
    whose unlink failed — see the loop at the end of `apply_update_plan`
    for why that is survivable and why it must still be visible.

    `items_pruned` counts the `raw_items.jsonl` lines dropped because the
    window that produced them was discarded; `prune_failures` counts the
    prunes that could not be written (0 or 1 today — there is one file).
    A failed prune is the more serious of the two failures here: it
    yields a wrong index, not an orphan file.

    `files_reconverted` counts the files that would only have needed
    renumbering but whose converted artifact is no longer on disk — the
    user cleared the intermediates — and which therefore go back through
    OCR instead. Counted apart from `files_renumbered` because the two
    cost wildly different amounts of time, and apart from `files_reset`
    because nothing about these files actually changed."""

    windows_deleted: int = 0
    windows_orphaned: int = 0
    items_pruned: int = 0
    prune_failures: int = 0
    pages_deleted: int = 0
    files_removed: int = 0
    files_generated: int = 0
    files_reset: int = 0
    files_renumbered: int = 0
    files_reconverted: int = 0
    # Copies released because their original left (see `_apply`).
    copies_released: int = 0


def _window_file_name(key: str) -> str | None:
    """The `.txt` name `windows_prep` wrote for the window with this `key`.

    The key is `{base}::{start + 1:06d}-{end:06d}` and the file is
    `{base}_j{start + 1:04d}-{end:04d}.txt` — two different widths for the
    same pair of numbers, so the name has to be rebuilt rather than
    derived by substitution. Deriving it from the *stored* key instead of
    from a freshly computed span matters in the `discard_whole_group`
    case: there the derived layout is precisely what cannot be trusted.

    Returns `None` for a key that does not follow the pattern (a row
    written by hand, or by a version that predates it). An unrecognized
    key costs an orphan text file; guessing a name for it could cost
    somebody else's.
    """
    base, separator, position = key.rpartition("::")
    if not separator:
        return None
    start_text, dash, end_text = position.partition("-")
    if not dash or not start_text.isdigit() or not end_text.isdigit():
        return None
    return f"{base}_j{int(start_text):04d}-{int(end_text):04d}.txt"


def _doom(windows_dir: Path, file_name: str | None, doomed: list[Path]) -> None:
    """Queues a window's text file for deletion after the commit.

    Containment is checked here, before the path is ever handed to
    `unlink`. A window's name derives from the group key, which under
    `name_pattern` grouping comes from a regular expression matched
    against a filename the collection brought in — that makes it data, not
    a constant. `resolve_within` refuses anything that would land outside
    the windows folder; on refusal the row still goes, the file stays. An
    orphan text file is a trivial cost, a delete outside the windows
    folder is not.
    """
    if file_name is None:
        return
    try:
        doomed.append(resolve_within(windows_dir, file_name))
    except ValueError:
        return


def _group_page_count(conn: sqlite3.Connection, group_key: str) -> int:
    """Pages the group actually has, counted from the `page` table.

    Never `file.page_count`: the column and the rows disagree in ordinary
    operation (a failed extraction leaves the old count behind, a re-scan
    nulls it without deleting pages), so the column would give a
    different geometry from the one the index was actually built with.

    The `duplicate` filter makes this count identical to the one
    `update_plan._stored_geometry` sums — the geometry the plan's
    `first_affected_window` is an index into. Without it the two could
    disagree, and an index computed over one layout and applied to
    another names the wrong window. (`pages_for_group` has no such
    filter; it is not the reference here, the plan's geometry is.)
    """
    return conn.execute(
        "SELECT COUNT(*) FROM page JOIN file ON file.id = page.file_id"
        " WHERE file.group_key = ? AND file.status != ?",
        (group_key, DUPLICATE),
    ).fetchone()[0]


def _delete_whole_group(
    conn: sqlite3.Connection,
    group_key: str,
    windows_dir: Path,
    doomed: list[Path],
) -> int:
    """Discards every window row the table holds for the group.

    Reached when the plan flagged `discard_whole_group`: the stored layout
    contradicts the one derived from the pages, so the derived spans are
    exactly the thing that cannot be used to find the rows. Deleting span
    by span would reach at most as many keys as the derived layout has —
    36 stored against 2 derived would leave 34 stale windows standing,
    inside the safety net meant to prevent that.

    The rows are read before they are deleted because their keys are the
    only record of which files on disk belong to them, and of which
    `raw_items.jsonl` lines were classified from them.
    """
    for row in conn.execute(
        "SELECT key FROM window WHERE group_key = ?", (group_key,)
    ).fetchall():
        _doom(windows_dir, _window_file_name(row["key"]), doomed)

    return conn.execute(
        "DELETE FROM window WHERE group_key = ?", (group_key,)
    ).rowcount


def _prune_raw_items(
    output_dir: Path, discarded_keys: set[str], discarded_groups: set[str]
) -> int:
    """Drops from `raw_items.jsonl` every item classified from a discarded
    window. Returns how many lines were dropped.

    `classify_pending` appends to this file and `import_and_consolidate`
    re-reads it whole on every run, so an item left behind by a discarded
    window keeps being imported — with sheet references that now point at
    different pages. `_validate_range_within_group` does not catch it,
    because the range still fits inside the group; `_consolidate` then
    merges the stale line into the live items, unions the `files` lists,
    and can impose its own type, date, author or summary through the
    confidence tie-break. A stale item touching no live item simply enters
    the index as a document that is not in the collection any more.

    Filtering at read time instead would not work. Window keys are
    positional and get reused: once invalidation deletes window `X` and
    `prepare_windows` recreates it, classification appends new lines under
    that same key while the old ones are still in the file, and nothing
    distinguishes the two. The file has to be pruned.

    Two criteria, because the two discard branches know different things.

    `discarded_keys` is the span-by-span branch: those windows are named
    individually, and only their own lines are stale.

    `discarded_groups` is the `discard_whole_group` branch, and it matches
    on the line's `group` field (`item_to_dict` writes
    `"group": window["group_key"]` on every line). Every line of that
    group is stale by definition — the whole group is going back to the
    model — so there is no need to name its windows one by one. That also
    makes the branch self-healing: if an earlier prune failed and left
    lines behind, their window rows are gone by now and their keys could
    never be reconstructed, but their `group` still identifies them.

    Only a line that positively parses as an object matching one of those
    two criteria is dropped. Unparseable lines and blank lines are kept:
    `import_and_consolidate` already reports those as errors, and
    quietly deleting what cannot be read is not this function's call.

    The file is streamed rather than read whole. Holding a multi-gigabyte
    `raw_items.jsonl` in memory to rewrite it is the one way this
    function could plausibly raise `MemoryError`, and it runs after the
    commit, where raising at all is the thing to avoid.
    """
    if not (discarded_keys or discarded_groups):
        return 0

    def _is_stale(item: dict) -> bool:
        return (
            item.get(raw_items.WINDOW) in discarded_keys
            or item.get(raw_items.GROUP) in discarded_groups
        )

    # A project that has never been classified has no file here. That is
    # the normal state before the first run, not an error: `prune` returns
    # 0. A failure (`OSError`, or `ValueError` from a corrupted file)
    # reaches the caller's counted-and-warned channel rather than escape
    # past a commit that already succeeded.
    path = raw_items.path_in(output_dir)
    try:
        return raw_items.prune(path, _is_stale)
    except (OSError, ValueError):
        # The window rows are gone: without this note nothing could name
        # these lines again. The import finishes it.
        raw_items.remember_failed_prune(path, discarded_keys, discarded_groups)
        raise


def _record_removals(conn: sqlite3.Connection, plan: UpdatePlan) -> int:
    """Keeps a trace of what left the collection.

    `removed_file` is project state, not a clearable log: the report needs
    to be able to say a document used to be there and no longer is, which
    no other table can answer once the `file` row is gone.
    """
    moment = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for change in plan.removed:
        # One row per path: a path removed, returned and removed again is
        # one document that left, not two.
        conn.execute(
            "DELETE FROM removed_file WHERE relative_path = ?", (change.relative_path,)
        )
        conn.execute(
            "INSERT INTO removed_file (relative_path, name, removed_at)"
            " VALUES (?, ?, ?)",
            (change.relative_path, change.name, moment),
        )
    return len(plan.removed)


def _content_still_held(conn: sqlite3.Connection, sha256: str) -> bool:
    """Whether a document of the index (not a copy, not ignored) still has
    these bytes, so its copies have something to lean on."""
    marks, values = in_params(OUT_OF_INDEX)
    return conn.execute(
        f"SELECT 1 FROM file WHERE sha256 = ? AND status NOT IN ({marks}) LIMIT 1", (sha256, *values)
    ).fetchone() is not None


def _file_row(conn: sqlite3.Connection, relative_path: str) -> sqlite3.Row | None:
    """The columns every branch below needs: the id to write by, and the
    two that say where this file's converted artifact would be."""
    return conn.execute(
        "SELECT id, extension, needs_ocr, sha256, status FROM file WHERE relative_path = ?",
        (relative_path,),
    ).fetchone()


def _renumber_status(
    config: ProjectConfig, relative_path: str, row: sqlite3.Row
) -> str:
    """`'converted'` if the file can really be re-read, `'discovered'` if
    it has to pay OCR again.

    The whole economy of the update is the first answer: a file whose
    bytes did not change only needs new sheet numbers, and extraction can
    get them from the intermediate already in `<output>/converted/`
    without OCR. But that folder is not permanent. `cleanup.py` deletes it
    on purpose, and the Result screen offers the deletion as a
    first-class button ("free space after the artifacts are ready").

    Demoting to `'converted'` with the artifact gone is not a slow
    update, it is a destroyed document: extraction raises on the missing
    file and marks it `'failed'`, it disappears from `index.md` and
    `timeline.md`, and nothing brings it back — `convert()` only picks up
    `'discovered'`, and a re-scan skips a file whose hash still matches.
    So the artifact is checked, and when it is missing the file goes to
    `'discovered'` instead: slower, and recoverable.
    """
    artifact = converted_artifact_path(
        config.output_folder, relative_path, row["extension"], bool(row["needs_ocr"])
    )
    if artifact is None or artifact.exists():
        return CONVERTED
    return DISCOVERED


def apply_update_plan(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    plan: UpdatePlan,
    language: str | None = None,
    should_stop=None,
) -> InvalidationResult:
    """Invalidates exactly what the plan describes, in one transaction.

    Raises `PlanExpired` — writing nothing — when the source folder no
    longer matches the one the plan was built from.

    `plan` is used for one thing only: its fingerprint, as the witness
    that the user confirmed this folder. Everything actually applied is
    read from a plan derived here, for the reason spelled out below.

    The fingerprint is therefore checked twice, against two different
    guarantees. Neither check subsumes the other.
    """
    # First check, before anything can write. `detect_changes`, not
    # `build_update_plan`: the latter can commit a layout-mismatch
    # warning event, and an expired plan must leave the project
    # byte-for-byte untouched. This is also the cheap half of the work —
    # no group geometry, no window counting.
    _changes, _unchanged, fingerprint = detect_changes(conn, config, should_stop=should_stop)
    if fingerprint != plan.fingerprint:
        raise PlanExpired(plan.fingerprint)

    # Only now, and never the caller's plan from here on.
    # `first_affected_window` is an index into the layout that existed
    # when the plan was photographed, while the spans sliced below are
    # derived from the database as it stands at this instant. The
    # fingerprint covers the *source folder*, not the index — another
    # connection, or a step run from the progress screen, can move the
    # index underneath a plan whose fingerprint still matches. Slicing
    # fresh spans with stale indices would delete the wrong windows.
    # Walking the folder twice is the price; applying is a rare action
    # the user explicitly confirmed.
    current = build_update_plan(conn, config, language=language, should_stop=should_stop)
    # Last chance to stop: from here on everything is written in one
    # transaction, and a stop would have to be a rollback of the whole thing.
    checkpoint(should_stop)

    # Second check, and a different guarantee: `current` came from its
    # own walk of the folder, so it is not the object the first check
    # validated. A Drive-synced file that blinks out of existence between
    # the two walks puts an entry in `current.removed` that the user
    # never saw and never confirmed — and this function would then delete
    # its pages, its `file` row, and log it as gone. The first check
    # protects "an expired plan writes nothing"; this one protects
    # "nothing is applied from a snapshot the user did not confirm".
    if current.fingerprint != plan.fingerprint:
        raise PlanExpired(plan.fingerprint)

    result = _apply(conn, config, current, language)
    # After the update is committed, like `_apply`'s own log lines: a busy
    # database on the notice neither undoes nor brings down what has
    # already been written, and an update that failed leaves no notice.
    try:
        _warn_unverified(conn, current, language)
    except (sqlite3.Error, OSError):
        pass
    return result


def _warn_unverified(conn: sqlite3.Connection, plan: UpdatePlan, language: str | None) -> None:
    """The notice about the unverified files, once per application of a
    plan: here, and not in `build_update_plan`, which every opening of the
    screen also calls."""
    if plan.unverified:
        record_event(
            conn, "update", "warning", "log.update.unverified",
            {"count": len(plan.unverified), "names": ", ".join(plan.unverified[:20])},
            language=language,
        )


_MASS_REMOVAL_TOLD: dict[str, tuple[int, int, float]] = {}
_MASS_REMOVAL_REPEAT_SECONDS = 15 * 60


def _hold_mass_removal(conn: sqlite3.Connection, removed: int, language: str | None) -> bool:
    """`True` when `removed` documents are too many to drop without the
    person seeing the list (`update_plan.removal_needs_confirmation`). The
    log then says how many were kept and where to confirm."""
    if not removed:
        return False
    total = conn.execute("SELECT COUNT(*) FROM file").fetchone()[0]
    if not removal_needs_confirmation(removed, total):
        return False
    # Several steps of one run ask the same question: the notice goes to
    # the log once for the same numbers, not once per step.
    try:
        database = str(conn.execute("PRAGMA database_list").fetchone()[2])
    except (sqlite3.Error, TypeError, IndexError):
        database = ""
    now = time.monotonic()
    told = _MASS_REMOVAL_TOLD.get(database)
    if told is not None and told[:2] == (removed, total) and now - told[2] < _MASS_REMOVAL_REPEAT_SECONDS:
        return True
    try:
        record_event(
            conn, "update", "warning", "log.update.mass_removal_held",
            {"count": removed, "total": total}, language=language,
        )
        _MASS_REMOVAL_TOLD[database] = (removed, total, now)
    except (sqlite3.Error, OSError):
        pass  # a busy database on a notice does not change the decision
    return True


def apply_pending_changes(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    *,
    language: str | None = None,
    should_stop=None,
    listed=None,
    warn_unverified: bool = True,
) -> InvalidationResult | None:
    """The update the Execution screen's run applies by itself.

    The scan alone sends a changed document back to 'discovered' and
    nothing more. Run from the Execution screen without "Update" first,
    that would leave the document's old pages, search passages and windows
    in place, and the next extraction would stop on `UNIQUE constraint
    failed: page.file_id, page.number`. So the run applies the same
    invalidation the "Update" button applies, just before the scan, to what
    is new or changed. What this misses (a file the plan could not read in
    time) the scan discards itself (`discard_changed_file`).

    Also to what was removed: otherwise a document that left the folder
    would stay in the index, and in every report, until the person
    confirmed it on the update screen. What protects the index from a
    Drive that blinked or a disconnected disk is the walk itself: a source
    folder that is missing, empty or never answers raises
    `SourceFolderUnavailable`, and a file under a folder that failed to
    list is "unverified", never removed (`detect_changes`). There is no
    fingerprint to check: nobody was shown a plan.

    Also repairs a database an older version left in that state: a file
    waiting to be read with pages of its own is "changed" for the plan
    (`update_plan.stale_page_paths`).

    Returns `None` when there is nothing to invalidate. A project that has
    never run is left alone — everything in it is new, and no group has
    pages yet.
    """
    if conn.execute("SELECT 1 FROM file LIMIT 1").fetchone() is None:
        return None
    current = build_update_plan(
        conn, config, language=language, should_stop=should_stop, listed=listed,
    )
    # Too many removals to apply unseen: this run leaves them in the index.
    include_removed = not _hold_mass_removal(conn, len(current.removed), language)
    if not include_removed:
        current = build_update_plan(
            conn, config, language=language, should_stop=should_stop, listed=listed, include_removed=False,
        )
    # Only a changed or removed file or a touched group has anything to
    # discard. A document new to a group of its own needs no invalidation,
    # and an "update applied" line on every run that found one would only
    # be noise.
    result = None
    if current.changed or current.removed or current.groups or current.generated:
        checkpoint(should_stop)
        result = _apply(conn, config, current, language)
        if result.copies_released:
            # A removed original releases its copies (`_apply`), and each
            # copy is now a new document of its own group. The scan that
            # follows records it, so the windows of that group have to be
            # discarded here, before it: a second plan sees the copy as new.
            again = build_update_plan(
                conn, config, language=language, should_stop=should_stop, listed=listed,
                include_removed=include_removed,
            )
            if again.changed or again.removed or again.groups or again.generated:
                checkpoint(should_stop)
                second = _apply(conn, config, again, language)
                for name in ("windows_deleted", "windows_orphaned", "items_pruned", "prune_failures",
                             "pages_deleted", "files_reset", "files_renumbered", "files_reconverted"):
                    setattr(result, name, getattr(result, name) + getattr(second, name))
    # Once per run: only the scan step's call warns; the extraction's
    # passes `warn_unverified=False`. After `_apply` and guarded, as in
    # `apply_update_plan`.
    if warn_unverified:
        try:
            _warn_unverified(conn, current, language)
        except (sqlite3.Error, OSError):
            pass
    return result


def apply_removed_files(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    *,
    language: str | None = None,
    should_stop=None,
) -> tuple[InvalidationResult | None, int]:
    """What "Import and generate reports" applies before it generates:
    the documents that left the source folder leave the index,
    so that no report lists a file that no longer exists.

    Only removals: a new or changed document has to be read by the steps
    of the Execution screen, and discarding its pages here would take it
    out of the reports until then. Returns the result (`None` when nothing
    was removed) and how many new or changed documents wait for that run.

    Raises `SourceFolderUnavailable` like every plan.
    """
    if conn.execute("SELECT 1 FROM file LIMIT 1").fetchone() is None:
        return None, 0
    unverified: list[str] = []
    changes, unchanged, fingerprint = detect_changes(
        conn, config, should_stop=should_stop, unverified=unverified,
    )
    waiting = sum(1 for change in changes if change.kind in ("new", "changed"))
    leaving = [change for change in changes if change.kind in ("removed", "generated")]
    if _hold_mass_removal(conn, sum(1 for change in leaving if change.kind == "removed"), language):
        leaving = [change for change in leaving if change.kind != "removed"]
    result = None
    if leaving:
        current = plan_from_changes(
            conn, config, leaving, unchanged, fingerprint, language=language,
            unverified=tuple(unverified),
        )
        checkpoint(should_stop)
        result = _apply(conn, config, current, language)
    try:
        _warn_unverified(conn, UpdatePlan((), (), (), (), unchanged, fingerprint, unverified=tuple(unverified)), language)
    except (sqlite3.Error, OSError):
        pass
    return result, waiting


def discard_changed_file(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    relative_path: str,
    name: str,
    size: int,
    language: str | None = None,
) -> InvalidationResult:
    """The scan's net: a
    document the scan found changed while the index still holds its old
    data — the automatic update before the scan did not discard it (the
    plan could not read the file in time, the folder blinked, Stop). The
    same invalidation the update applies, for this one file: its pages and
    search rows, and the group's windows from it on. No folder walk and no
    read: the plan is built from the index alone (`plan_from_changes`).

    The caller must have committed its own pending writes: `_apply` runs in
    a transaction of its own."""
    plan = plan_from_changes(
        conn, config, [FileChange(relative_path, "changed", name, size)], 0, "", language=language,
    )
    result = _apply(conn, config, plan, language)
    try:
        record_event(
            conn, "scan", "warning", "log.scan.discarded_without_update",
            {"name": name, "windows": result.windows_deleted}, language=language,
        )
    except (sqlite3.Error, OSError):
        pass
    return result


def discard_entering_file(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    relative_path: str,
    name: str,
    size: int,
    mtime: float | None,
    language: str | None = None,
) -> InvalidationResult:
    """The scan's net for a file that joins a group it was not in — an
    ignored file edited into an indexable one, or a copy edited into
    content of its own. Its pages will land in the middle of the
    group, so the group's windows from it on go, and the files after it are
    renumbered: the plan of a new file, built from the index alone. When
    the update before the scan already did this, nothing is left to
    discard and nothing is logged.

    The caller must have committed its own pending writes: `_apply` runs in
    a transaction of its own."""
    plan = plan_from_changes(
        conn, config, [FileChange(relative_path, "new", name, size, mtime)], 0, "", language=language,
        record_warnings=False,
    )
    result = _apply(conn, config, plan, language)
    if result.windows_deleted:
        try:
            record_event(
                conn, "scan", "warning", "log.scan.discarded_without_update",
                {"name": name, "windows": result.windows_deleted}, language=language,
            )
        except (sqlite3.Error, OSError):
            pass
    return result


def _apply(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    current: UpdatePlan,
    language: str | None,
) -> InvalidationResult:
    """Invalidates what `current` describes, in one transaction; the files
    and log lines after the commit. `current` must have been built from the
    database as it stands now (see `apply_update_plan`)."""
    result = InvalidationResult()
    output_dir = Path(config.output_folder)
    windows_dir = output_dir / "windows"
    doomed_files: list[Path] = []
    discarded_keys: set[str] = set()
    discarded_groups: set[str] = set()
    reconverted: list[str] = []
    renumbered: list[str] = []
    doomed_intermediates: list[Path] = []
    released_copies: list[str] = []

    try:
        conn.execute("BEGIN")

        # Windows first, and before any page is deleted: the plan's
        # `first_affected_window` indexes the layout derived from the
        # pages as they are *now*. Deleting pages first would shift that
        # layout and make the index name a different window.
        base_name_of = window_base_names(conn)
        for group in current.groups:
            if group.discard_whole_group:
                result.windows_deleted += _delete_whole_group(
                    conn, group.group_key, windows_dir, doomed_files
                )
                # By group, not by key: every line of this group is
                # stale, and naming its windows one by one would lose
                # the lines an earlier failed prune left behind, whose
                # rows are gone and whose keys nothing can reconstruct.
                discarded_groups.add(group.group_key)
                continue

            page_count = _group_page_count(conn, group.group_key)
            base_name = base_name_of(group.group_key)
            spans = window_spans(
                page_count, config.pages_per_window, config.overlap
            )

            # Always a slice, never an index: `first_affected_window` may
            # equal `len(spans)`, which means nothing is discarded — the
            # commonest happy path, an append whose last window was full.
            # An in-place change names its windows one by one.
            if group.affected_windows is not None:
                selected = [spans[i] for i in group.affected_windows if i < len(spans)]
            else:
                selected = spans[group.first_affected_window:]
            for start, end in selected:
                key = window_key(base_name, start, end)
                result.windows_deleted += conn.execute(
                    "DELETE FROM window WHERE key = ? AND group_key = ?", (key, group.group_key)
                ).rowcount
                _doom(
                    windows_dir,
                    f"{base_name}_j{start + 1:04d}-{end:04d}.txt",
                    doomed_files,
                )
                # Queued whether or not a row was actually deleted: a
                # `raw_items.jsonl` line under this key is stale either
                # way, and the row may have gone in an earlier apply.
                discarded_keys.add(key)

        # `generated` follows the same cascade as removal, only without
        # `removed_file`: it was not a document that left, it was generated
        # output that should never have come in.
        for change in (*current.removed, *current.generated):
            row = _file_row(conn, change.relative_path)
            if row is None:
                continue
            file_id = row["id"]
            remove_from_search(conn, file_id)
            result.pages_deleted += conn.execute(
                "DELETE FROM page WHERE file_id = ?", (file_id,)
            ).rowcount
            conn.execute("DELETE FROM file WHERE id = ?", (file_id,))
            intermediate = converted_artifact_path(
                config.output_folder, change.relative_path,
                row["extension"], bool(row["needs_ocr"]),
            )
            if intermediate is not None:
                doomed_intermediates.append(intermediate)
            # A copy of this document that entered as 'duplicate' was never
            # indexed — it leaned on the original that just left. Dropping
            # its row lets the next update see it as the new document it now
            # is; keeping it would silently take the content out of the index
            # while the bytes are still in the folder.
            # Only when what left was the document the copies leaned on.
            # Removing one copy must not release every other copy of the
            # same content while the original is still indexed: the next
            # scan would put them back as copies, but the log would say
            # they had been released. Nor while another indexed row still
            # holds the bytes.
            if row["status"] == DUPLICATE or not row["sha256"] or _content_still_held(conn, row["sha256"]):
                continue
            for copy in conn.execute(
                "SELECT id, relative_path FROM file"
                " WHERE status = ? AND sha256 = ?",
                (DUPLICATE, row["sha256"]),
            ).fetchall():
                conn.execute("DELETE FROM file WHERE id = ?", (copy["id"],))
                released_copies.append(copy["relative_path"])
                result.copies_released += 1
        result.files_removed = _record_removals(conn, current)
        result.files_generated = len(current.generated)

        for change in current.changed:
            row = _file_row(conn, change.relative_path)
            if row is None:
                continue
            file_id = row["id"]
            remove_from_search(conn, file_id)
            result.pages_deleted += conn.execute(
                "DELETE FROM page WHERE file_id = ?", (file_id,)
            ).rowcount
            # Back to 'discovered': the bytes changed, so the converted
            # output on disk is stale and OCR has to run again. This is
            # the expensive half of the update, and the only half that
            # should be expensive.
            # The language is the content's, so it goes with the old bytes.
            reset_to_discovered(conn, file_id)
            result.files_reset += 1

        changed_paths = {change.relative_path for change in current.changed}
        for group in current.groups:
            for relative_path in group.files_to_renumber:
                if relative_path in changed_paths:
                    continue
                row = _file_row(conn, relative_path)
                if row is None:
                    continue
                file_id = row["id"]
                remove_from_search(conn, file_id)
                deleted = conn.execute(
                    "DELETE FROM page WHERE file_id = ?", (file_id,)
                ).rowcount
                if not deleted:
                    continue
                result.pages_deleted += deleted
                # Normally 'converted', not 'discovered': this file's
                # bytes did not change, only its position in the group
                # did. The OCR output is still in <output>/converted/, so
                # extraction re-reads it and renumbers without paying OCR
                # again. Sending it to 'discovered' instead would silently
                # make every update as expensive as a full reindex — so
                # the fallback is taken only when the artifact is really
                # gone (see `_renumber_status`).
                #
                # `page_count = NULL` either way: the rows the column
                # counted were just deleted, and a count outliving its
                # rows is the very disagreement
                # `update_plan._stored_geometry` documents at length.
                status = _renumber_status(config, relative_path, row)
                if status == CONVERTED:
                    conn.execute(RENUMBER_FROM_INTERMEDIATE, (file_id,))
                else:
                    # Same bytes: the OCR plan and the language stay.
                    reset_to_discovered(conn, file_id, keep=KEEP_SAME_BYTES)
                renumbered.append(relative_path)
                if status == CONVERTED:
                    result.files_renumbered += 1
                else:
                    result.files_reconverted += 1
                    reconverted.append(relative_path)

        conn.commit()
    except Exception:
        conn.rollback()
        raise

    # Only now, with the database committed. Raising here would tell the
    # caller an update failed that in fact succeeded — the rows are
    # already gone — so the failure is swallowed. It is not swallowed
    # silently: `prepare_windows` skips writing a `.txt` that already
    # exists (`if not file_path.exists()`), so a survivor left by a Drive
    # lock can be reused as the text of a freshly created window with the
    # same span. The warning below is what makes that visible until the
    # regeneration step stops skipping.
    #
    # The reading parts of what left or changed. The next generation would
    # redo them, but until then the connector would read text that no
    # longer holds.
    try:
        from .reading_parts import remove_parts_of

        remove_parts_of(output_dir, [
            change.relative_path for change in (*current.removed, *current.changed, *current.generated)
        ])
    except OSError:
        pass

    orphans: list[str] = []
    for path in doomed_files:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            orphans.append(path.name)
    result.windows_orphaned = len(orphans)

    # The OCR output of a document that left the collection is only disk
    # space now — nothing will ever read it again. Best effort, same reason
    # as the window files above.
    for path in doomed_intermediates:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    # Same side of the commit as the unlinks, and for a sharper version
    # of the same reason. Pruning before the commit would, on a
    # rollback, delete the items of windows that still exist and are
    # still marked `done` — nothing would ever reclassify them, so those
    # items would be gone for good.
    prune_error: str | None = None
    try:
        result.items_pruned = _prune_raw_items(
            output_dir, discarded_keys, discarded_groups
        )
    except (OSError, ValueError) as error:
        # Worse than a surviving `.txt`: this one produces a wrong index
        # rather than an orphan file, so it is reported in those terms.
        result.prune_failures = 1
        prune_error = str(error)

    # The log must never be able to invalidate a committed update, so
    # even recording it is guarded — `record_event` writes to the
    # database and to the on-disk log.
    try:
        if prune_error is not None:
            record_event(
                conn,
                "update",
                "warning",
                "log.update.raw_items_prune_failed",
                {"error": prune_error},
                language=language,
            )

        if reconverted:
            # Not a failure, but news the user is owed: the update just
            # became far more expensive than the screen predicted, and
            # the reason (the intermediates were cleared) is something
            # only they can recognise.
            record_event(
                conn,
                "update",
                "warning",
                "log.update.reconversion_needed",
                {
                    "count": len(reconverted),
                    "files": ", ".join(sorted(reconverted)),
                },
                language=language,
            )

        if renumbered:
            # The sheet numbers ("f. N") of these documents moved. A Claude
            # conversation that cited the old numbers is now pointing at the
            # wrong page, and only the user can go back and fix that.
            record_event(
                conn,
                "update",
                "warning",
                "log.update.renumbered",
                {"count": len(renumbered), "files": ", ".join(sorted(renumbered))},
                language=language,
            )

        if current.generated:
            record_event(
                conn,
                "update",
                "info",
                "log.update.generated_removed",
                {"count": len(current.generated)},
                language=language,
            )

        if released_copies:
            record_event(
                conn,
                "update",
                "info",
                "log.update.duplicate_released",
                {
                    "count": len(released_copies), "files": ", ".join(sorted(released_copies)),
                    "files_list": sorted(released_copies),
                },
                language=language,
            )

        if orphans:
            record_event(
                conn,
                "update",
                "warning",
                "log.update.orphan_window_file",
                {"count": len(orphans), "files": ", ".join(sorted(orphans))},
                language=language,
            )

        record_event(
            conn,
            "update",
            "info",
            "log.update.applied",
            {
                "windows": result.windows_deleted,
                "removed": result.files_removed,
                "reset": result.files_reset,
                "renumbered": result.files_renumbered,
            },
            language=language,
        )
    except (sqlite3.Error, OSError):
        pass

    return result
