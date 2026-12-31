# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Runs the steps in the background, with a progress bar, an estimated time
of arrival (ETA) and pause/interrupt.

Each step runs in its own thread, with its own sqlite connection (a
connection cannot be shared between threads). Progress is not reported by
the step functions themselves — it is computed on every poll by comparing
the current count in the database against a reference (baseline) count
recorded at the start, which requires no signature change to the step
functions beyond the cooperative `should_stop` (`run_control.py`).
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..config import ProjectConfig
from ..db import READER_TIMEOUT_SECONDS
from ..error_texts import localize_error
from ..file_status import CONVERTED, DISCOVERED, EXTRACTED, SKIPPED, WINDOW_DONE
from ..i18n import DEFAULT_LANGUAGE, translate
from ..run_control import StopSignal
from ..conversion import requeue_ocr_failures
from ..pipeline import (
    DONE_STATUSES, STEP_ORDER, SourceFolderMissing, begin_step, call_step, count_files_in, done_count, finish_step,
)
from ..project import load_project, read_project
from .. import hardware, source_folder
from ..fulltext import coverage as fulltext_coverage
from .eta import ProgressEstimator
from .step_state import classification_pending, conversion_pending

@dataclass
class StepTask:
    step: str
    total: int
    baseline: int
    started_at: float = field(default_factory=time.monotonic)
    running: bool = True
    finished_ok: bool = False
    error: str | None = None
    stop_signal: StopSignal = field(default_factory=StopSignal)
    # Last count read successfully — used when a progress read fails with
    # "database is locked" (the step itself writes directly to its own
    # connection; only this concurrent read can collide with it, more
    # likely in a folder synced by Google Drive). Without this, a
    # transient lock made the bar "disappear"/drop back to 0% for an
    # instant instead of just keeping the last known value.
    last_count: int | None = None
    # The last `(indexed, extracted)` read during the extraction's
    # full-text phase, shown again when a poll meets a busy database.
    last_fulltext: tuple[int, int] | None = None
    # Instant the step finished — freezes the duration so the elapsed time
    # does not keep growing indefinitely during polling (HTMX keeps
    # fetching the bar every 2s even after completion).
    finished_at: float | None = None
    # Work already done when the step started and the work it has to do,
    # in bytes, for the steps measured that way — see `eta.py` for why the
    # estimate is not computed from the file count the bar shows.
    # `weight_total` of 0 means "not measured in bytes"; the estimator then
    # receives the counts instead.
    weight_baseline: float = 0.0
    weight_total: float = 0.0
    estimator: ProgressEstimator = field(default_factory=ProgressEstimator)
    # True while the task is still measuring its work (for the scan: walking
    # the source folder, minutes on a large Google Drive folder), before the
    # step itself starts. `counted` is the running count of files found,
    # shown on screen so a long walk never looks frozen.
    counting: bool = False
    counted: int = 0
    # Scan only: files and bytes the scan itself has gone through, reported
    # by `scanning.scan`. A bar that counted new rows in `file` would sit at
    # "0 / N" for the whole run of a second scan of an unchanged folder,
    # which adds none, and look frozen.
    scanned: int = 0
    scanned_bytes: int = 0
    # Set right after `running` turns False, so a "run all" chain moves on
    # (or ends) at once instead of on its next 0.3 s poll.
    ended: threading.Event = field(default_factory=threading.Event)


def _scan_totals(
    config: ProjectConfig,
    on_found: Callable[[int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[list[source_folder.SourceFile], int]:
    """The files the scan will walk, in order, and their total bytes.

    One walk (`source_folder.walk_source_stats`, the scan's own criteria — system
    files such as `desktop.ini` left out, so the bar's denominator matches
    what the scan records): the list is handed to the scan so the folder is
    not walked again, the count drives the progress bar, and the byte total
    drives the time estimate (`eta.py`) — scanning hashes every file, so its
    cost tracks size, not file count.
    """
    found = source_folder.walk_source_stats(
        Path(config.source_folder).resolve(),
        Path(config.output_folder).resolve(),
        on_found=on_found,
        should_stop=should_stop,
    )
    # The listing's own size and time go to the scan with each path
    #: asking the drive for them again, file by file, was most of
    # the time of a scan that found nothing new.
    return found, sum(item.size for item in found)


def _ignored_count(output_folder, conn=None) -> int:
    """Files the scan left out (`status = 'skipped'`), for the "N ignored"
    next to the scan's progress. A busy or unreadable project answers 0:
    this is only a figure on a progress line. `conn`: the screen's reader,
    already open; without it, a connection of its own."""
    own = conn is None
    if own:
        try:
            _config, conn = read_project(output_folder, timeout=READER_TIMEOUT_SECONDS)
        except Exception:
            return 0
    try:
        return conn.execute("SELECT COUNT(*) FROM file WHERE status = ?", (SKIPPED,)).fetchone()[0]
    except Exception:
        return 0
    finally:
        if own:
            conn.close()


# The `file.status` a file waits in for each step. The conversion also has
# the files whose OCR failed waiting: its pending side is
# `step_state.conversion_pending`, the same count as its card.
_PENDING_STATUS = {
    "conversion": DISCOVERED,
    "extraction": CONVERTED,
}


def _weight_done(conn, step: str) -> float | None:
    """Bytes processed so far by `step`, or `None` when the step is not
    measured in bytes.

    `windows` and `classification` work on windows, which are built to a
    fixed page count and are therefore already comparable to each other —
    counting them is the right unit there, and `None` tells the caller to
    fall back to it.
    """
    statuses = DONE_STATUSES.get(step)
    if statuses is None:
        return None
    try:
        placeholders = ",".join("?" for _ in statuses)
        row = conn.execute(
            f"SELECT COALESCE(SUM(size), 0) FROM file WHERE status IN ({placeholders})", statuses
        ).fetchone()
    except sqlite3.Error:
        return None
    return float(row[0] or 0)


def _weight_pending(conn, step: str) -> float | None:
    """Bytes still waiting for `step`, or `None` when not measured in bytes."""
    pending_status = _PENDING_STATUS.get(step)
    if pending_status is None:
        return None
    try:
        if step == "conversion":
            return float(conversion_pending(conn)[1])
        row = conn.execute(
            "SELECT COALESCE(SUM(size), 0) FROM file WHERE status = ?", (pending_status,)
        ).fetchone()
    except sqlite3.Error:
        return None
    return float(row[0] or 0)


def _weight_total_and_baseline(conn, step: str) -> tuple[float, float]:
    """`(baseline, total)` in bytes for the time estimate, or `(0, 0)` when
    this step is not measured in bytes.

    `(0, 0)` is the deliberate signal for "fall back to counting items":
    the windows and classification steps work on windows built to a fixed
    page count, which are already comparable units. The scan is measured in
    `_measure`, from its walk.
    """
    pending = _weight_pending(conn, step)
    if pending is None:
        return 0.0, 0.0
    return (_weight_done(conn, step) or 0.0), pending


def _total_and_baseline(conn, step: str) -> tuple[int, int]:
    if step in DONE_STATUSES:
        baseline = count_files_in(conn, DONE_STATUSES[step])
        if step == "conversion":
            pending = conversion_pending(conn)[0]
        else:
            pending = count_files_in(conn, (_PENDING_STATUS[step],))
        return pending, baseline
    if step == "windows":
        baseline = conn.execute("SELECT COUNT(DISTINCT group_key) FROM window").fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(DISTINCT group_key) FROM file WHERE group_key IS NOT NULL AND status = ?", (EXTRACTED,)
        ).fetchone()[0]
        return pending, baseline
    if step == "classification":
        baseline = conn.execute("SELECT COUNT(*) FROM window WHERE status = ?", (WINDOW_DONE,)).fetchone()[0]
        return classification_pending(conn), baseline
    return 0, 0


def compute_progress(output_folder: str, task: StepTask | None, conn=None) -> dict:
    """`conn`: the screen's reader, already open (`_progress_context`), read
    instead of opening another connection on every poll."""
    if task is None:
        return {
            "status": "none", "percentual": 0, "concluidos": 0, "total": 0, "eta_segundos": None, "error": None,
            "stop_requested": False,
        }

    if task.counting and task.running and not task.error:
        # Still walking the source folder: no total yet, so no bar — the
        # running count of files found is what shows the work moving.
        return {
            "status": "counting", "step": task.step, "percentual": 0, "concluidos": 0,
            "total": 0, "contados": task.counted, "eta_segundos": None, "error": None,
            "stop_requested": _stop_requested(task),
        }

    if task.step == "scan":
        progress = _progress_dict(task, task.scanned, float(task.scanned_bytes))
        progress["ignorados"] = _ignored_count(output_folder, conn)
        return progress

    weight_done: float | None = None
    own = conn is None
    try:
        if own:
            _config, conn = read_project(output_folder, timeout=READER_TIMEOUT_SECONDS)
        try:
            current = done_count(conn, task.step)
            if task.weight_total > 0:
                weight_done = _weight_done(conn, task.step)
            fulltext = None
            if task.step == "extraction" and task.running and current - task.baseline >= task.total:
                fulltext = fulltext_coverage(conn)
        finally:
            if own:
                conn.close()
        task.last_count = current
        task.last_fulltext = fulltext
        if fulltext is not None:
            return _fulltext_progress_dict(task, *fulltext)
    except sqlite3.OperationalError:
        # "database is locked" — the step is writing at this very instant
        # (more likely while the folder is syncing through Drive). Not a
        # real error: use the last count read successfully and try again on
        # the next poll (2s later), instead of bringing down the screen.
        current = task.last_count if task.last_count is not None else task.baseline
        if task.step == "extraction" and task.running and task.last_fulltext is not None:
            return _fulltext_progress_dict(task, *task.last_fulltext)

    return _progress_dict(task, current - task.baseline, weight_done)


def _stop_requested(task: StepTask) -> bool:
    """The pause was asked for but the step has not reached a
    point where it checks (the classification only looks between windows;
    loading the model can take over a minute). The screen says "stopping"
    for that interval instead of looking as if the click was lost."""
    return task.running and task.stop_signal.should_stop()


def _fulltext_progress_dict(task: StepTask, indexed: int, extracted: int) -> dict:
    """The extraction step's last phase, the full-text search, gets
    its own bar. Otherwise the bar sits at 100% for as long as the indexing
    takes, and the step looks stuck."""
    total = max(extracted, 0)
    done = max(0, min(indexed, total))
    return {
        "status": "running",
        "step": task.step,
        "phase": "fulltext",
        "percentual": 100 if total == 0 else int(done * 100 / total),
        "concluidos": done,
        "total": total,
        "eta_segundos": None,
        "error": task.error,
        "stop_requested": _stop_requested(task),
    }


def _progress_dict(task: StepTask, done: int, weight_done: float | None) -> dict:
    done = max(0, min(done, task.total))
    total = max(task.total, 0)
    percent = 100 if total == 0 else int(done * 100 / total)
    if not task.running and task.finished_ok:
        percent = 100

    eta = None
    if task.running and percent < 100:
        # Bytes when the step is measured that way, items otherwise. The
        # estimator only needs the two numbers to be in the same unit as
        # each other and stable across polls — see `eta.py`.
        if task.weight_total > 0 and weight_done is not None:
            eta = task.estimator.observe(
                max(0.0, weight_done - task.weight_baseline), task.weight_total
            )
        else:
            eta = task.estimator.observe(float(done), float(total), counted_in_items=True)

    if task.error:
        situation = "error"
    elif task.running:
        situation = "running"
    elif task.finished_ok:
        situation = "done"
    else:
        situation = "stopped"

    return {
        "status": situation,
        "step": task.step,
        "percentual": percent,
        "concluidos": done,
        "total": total,
        "eta_segundos": eta,
        "stop_requested": _stop_requested(task),
        "error": task.error,
    }


class TaskManager:
    """One background task per (project, step) — the caller decides whether
    to reuse it (`get`) or create a new one (`start_step`)."""

    def __init__(self):
        self._tasks: dict[tuple[int, str], StepTask] = {}
        self._lock = threading.Lock()
        # The "run all" chains of each project, while they live. A
        # pause that lands in the 0.3 s between two steps finds no running
        # task; it must still reach the chain, or the next step starts. A
        # set, not one signal: a second click starts a second chain (its
        # steps dedupe on the running task anyway), and the pause has to
        # reach both — keying one signal per project let the first chain
        # escape, and refusing the second one tied the manager to a stale
        # entry whenever a project id was reused (seen in the test suite).
        self._chains: dict[int, list[StopSignal]] = {}  # list: StopSignal is a dataclass, not hashable

    def get(self, project_id: int, step: str) -> StepTask | None:
        with self._lock:
            return self._tasks.get((project_id, step))

    def latest_for_project(self, project_id: int) -> StepTask | None:
        """The task worth showing in the bar: the one running, or — when
        none is — the last one that ran, so the box settles on
        "done"/"paused"/"error" instead of vanishing from the screen the
        instant the step ends."""
        with self._lock:
            of_project = [task for (pid, _step), task in self._tasks.items() if pid == project_id]
        if not of_project:
            return None
        running = [task for task in of_project if task.running]
        if running:
            return max(running, key=lambda task: task.started_at)
        return max(of_project, key=lambda task: task.started_at)

    def start_step(
        self, project_id: int, entry_output_folder: str, step: str,
        stop_signal: StopSignal | None = None, language: str | None = None,
    ) -> StepTask:
        # Registered first, measured afterwards, inside the task. Measuring
        # here, on the request, would be for the scan a walk of the whole
        # source folder (minutes on a large Google Drive folder) during
        # which the button hangs, the screen says "nothing running", and
        # every further click starts another walk (the "already running"
        # check below cannot see a task that is not registered yet), each
        # ending in its own scan of the same database. Check and
        # registration happen under one lock.
        with self._lock:
            existing = self._tasks.get((project_id, step))
            if existing is not None and existing.running:
                return existing
            task = StepTask(
                step=step, total=0, baseline=0, stop_signal=stop_signal or StopSignal(), counting=True,
            )
            self._tasks[(project_id, step)] = task

        def body():
            run = None
            # `run.ok` keeps meaning "ended without an error": a paused run
            # still counts in the engine comparison (`quality.compare_runs`),
            # which adds up the time of every stretch of a long collection.
            returned = False
            try:
                files = self._measure(task, entry_output_folder, step, language)
                if task.stop_signal.should_stop():
                    return  # paused while counting: nothing started, nothing to record
                # The configuration comes from the database at each step, not
                # from the one the caller loaded earlier: the scan has just
                # written window, overlap, characters and language
                # (`auto_settings.py`), and the following steps of the chain
                # have to use those values.
                current_config, work_conn = load_project(entry_output_folder)
                # The card is read once per execution: the steps of one
                # chain share the stop signal and its `run_state`.
                readings = task.stop_signal.run_state.setdefault("hardware_readings", {})
                try:
                    with hardware.readings_per_execution(readings):
                        # Source folder check, effective engine (decided once
                        # per step) and the opening of the `run` row: `pipeline`.
                        run = begin_step(work_conn, current_config, step, language=language)

                        def scanned(files_done: int, bytes_done: int) -> None:
                            task.scanned, task.scanned_bytes = files_done, bytes_done

                        call_step(
                            work_conn, current_config, run,
                            should_stop=task.stop_signal.should_stop, language=language,
                            files=files, on_progress=scanned, run_state=task.stop_signal.run_state,
                        )
                    returned = True
                    # The steps answer a pause by leaving their loop
                    # and returning normally, so "returned" is not "done".
                    # Setting `finished_ok` unconditionally would make the
                    # box say "Done, 100%" right after a Pause.
                    task.finished_ok = not task.stop_signal.should_stop()
                finally:
                    work_conn.close()
            except SourceFolderMissing as exc:
                task.error = translate(
                    language or DEFAULT_LANGUAGE, "config_error.source_folder_not_found", path=exc.path,
                )
            except source_folder.SourceFolderStalled as exc:
                task.error = translate(language or DEFAULT_LANGUAGE, "error.folder_stalled", folder=str(exc.folder))
            except Exception as exc:  # never brings down the server
                task.error = localize_error(str(exc)[:500], language or DEFAULT_LANGUAGE)
            finally:
                task.finished_at = time.monotonic()
                # Own connection (the `work_conn` above is already closed,
                # and cannot be reopened/shared between threads): same
                # pattern `compute_progress` already uses to read the
                # database outside the step itself.
                #
                # `task.running` only flips after this commit. If it flipped
                # before, whoever reads the database as soon as the task
                # looks finished (`compare_runs`, the "Comparar motores"
                # table, a test) could still find the `run` row open: a
                # rare failure, seen on the GitHub runner and locally
                # under load.
                try:
                    if run is not None:
                        try:
                            _, end_conn = load_project(entry_output_folder)
                            try:
                                finish_step(end_conn, run, ok=returned)
                            finally:
                                end_conn.close()
                        except Exception:
                            pass  # timing record never brings down the step itself
                finally:
                    task.running = False
                    task.ended.set()

        try:
            threading.Thread(target=body, daemon=True).start()
        except RuntimeError as exc:
            # `body` never ran, so its `finally` will not end the task.
            task.error = str(exc)[:500]
            task.finished_at = time.monotonic()
            task.running = False
            task.ended.set()
        return task

    @staticmethod
    def _measure(
        task: StepTask, entry_output_folder: str, step: str, language: str | None = None
    ) -> list[Path] | None:
        """Fills in the task's totals and baselines. For the scan, also
        returns the walk, which the scan then uses instead of walking the
        folder again."""
        read_config, read_conn = load_project(entry_output_folder)
        try:
            files = None
            if step == "conversion":
                # Files whose OCR failed go back to the queue before
                # counting, so the bar's total includes them. `convert` does
                # the same on its own (a no-op by then).
                requeue_ocr_failures(read_conn, language=language)
            if step == "scan":
                def found(count: int) -> None:
                    task.counted = count

                files, pending_bytes = _scan_totals(
                    read_config, on_found=found, should_stop=task.stop_signal.should_stop
                )
                task.total = len(files)
                # `baseline` stays the row count: the run record stores how
                # many files the scan *added*. The bar does not use it:
                # it follows `scanned`, counted from zero.
                task.baseline = read_conn.execute("SELECT COUNT(*) FROM file").fetchone()[0]
                task.weight_baseline = 0.0
                task.weight_total = float(pending_bytes)
            else:
                task.total, task.baseline = _total_and_baseline(read_conn, step)
                task.weight_baseline, task.weight_total = _weight_total_and_baseline(read_conn, step)
        finally:
            read_conn.close()
        # The time estimate starts with the step itself, not with the count.
        task.estimator = ProgressEstimator()
        task.counting = False
        return files

    def start_all(
        self, project_id: int, entry_output_folder: str, language: str | None = None,
        first_step: str | None = None,
    ) -> StopSignal:
        """Chains the steps from `first_step` (default: the scan) to the
        classification. "Continue" passes the first pending step:
        otherwise the chain would restart at the scan (minutes
        of walking a large Google Drive folder) before reaching the step
        that was paused."""
        stop_signal = StopSignal()
        with self._lock:
            self._chains.setdefault(project_id, []).append(stop_signal)
        steps = STEP_ORDER
        if first_step in STEP_ORDER:
            steps = STEP_ORDER[STEP_ORDER.index(first_step):]

        def body():
            try:
                for step in steps:
                    if stop_signal.should_stop():
                        break
                    task = self.start_step(
                        project_id, entry_output_folder, step, stop_signal=stop_signal, language=language
                    )
                    while task.running:
                        task.ended.wait(0.3)
                    if task.error or stop_signal.should_stop():
                        break
            finally:
                self._forget_chain(project_id, stop_signal)

        try:
            threading.Thread(target=body, daemon=True).start()
        except RuntimeError:
            self._forget_chain(project_id, stop_signal)
            raise
        return stop_signal

    def _forget_chain(self, project_id: int, stop_signal: StopSignal) -> None:
        with self._lock:
            chains = self._chains.get(project_id)
            if chains is not None:
                chains[:] = [chain for chain in chains if chain is not stop_signal]
                if not chains:
                    del self._chains[project_id]

    def has_chain(self, project_id: int) -> bool:
        """A "run all" chain of this project is alive."""
        with self._lock:
            return bool(self._chains.get(project_id))

    def busy(self, project_id: int) -> bool:
        """A step of this project running, or a "run all" chain alive —
        between two of its steps no task runs, but the chain is about to
        start the next one."""
        with self._lock:
            if self._chains.get(project_id):
                return True
            return any(task.running for (pid, _key), task in self._tasks.items() if pid == project_id)

    def pause_and_wait(self, project_id: int, timeout_s: float) -> bool:
        """Asks every step of the project to stop and waits, up to
        `timeout_s`, for them to really stop. `True` when nothing runs any
        more. Deleting or clearing files must not follow `pause` at once,
        with the step still writing."""
        self.pause(project_id)
        deadline = time.monotonic() + timeout_s
        while self.busy(project_id):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
        return True

    def pause_all_and_wait(self, timeout_s: float) -> None:
        """Every project, with one time limit for all."""
        with self._lock:
            projects = {pid for pid, _key in self._tasks} | set(self._chains)
        for project_id in projects:
            self.pause(project_id)
        deadline = time.monotonic() + timeout_s
        for project_id in projects:
            self.pause_and_wait(project_id, max(0.0, deadline - time.monotonic()))

    def pause(self, project_id: int) -> bool:
        """Pauses every step currently running for this project (the single
        pause button on the Execution screen, which stops whatever is in
        progress)."""
        paused_any = False
        with self._lock:
            targets = [
                task for (pid, _key), task in self._tasks.items() if pid == project_id and task.running
            ]
            chains = list(self._chains.get(project_id, ()))
        for task in targets:
            task.stop_signal.request_stop()
            paused_any = True
        for chain in chains:
            # Between two steps of "run all" there is no running task, but
            # there is a chain about to start the next one.
            chain.request_stop()
            paused_any = True
        return paused_any


task_manager = TaskManager()
