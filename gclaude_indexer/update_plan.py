# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Comparing the source folder with the index, without writing anything.

The plan is the read-only half of the update: it answers "what
changed in the folder, and what would that cost", and nothing it does
touches the index — no file, page, window or item row is written, read
or moved. That is what lets it run every time the Execution screen
opens.

One deliberate exception, and only one: when a group's stored window
layout contradicts the layout derived from its pages, the plan records a
warning event. An event is a clearable log, not project state (see the
`removed_file` comment in `db.py` for that distinction), so the
guarantee above still holds for everything the update could damage — but
the write is real, and staying silent about a geometry the plan cannot
trust would be worse.

Callers that must not write *at all* — the two GET routes, which run on
every open of the Execution screen — pass `record_warnings=False`. The
promise "the diagnosis never writes" is then categorical rather than
merely usually true: it does not depend on the mismatch staying rare.
The warning belongs to the caller that is about to act on the geometry
(`apply_update_plan`), not to the one that is only looking at it.

**Detection is cheap on purpose.** Hashing every file of a Drive-synced
collection on each open would force the client to download files the user
never asked for. Size and modification time decide first; the hash is
computed only for the few candidates that differ. The hash still has the
last word, because Drive rewrites the modification time of files whose
bytes never changed — the same lesson already recorded in `staleness.py`.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from pathlib import Path

from .config import ProjectConfig
from .events import record_event
from .file_status import DUPLICATE, OUT_OF_INDEX, SKIPPED, STALE_PAGES_EXEMPT, in_params, is_waiting_component
from .file_types import (
    HEAD_BYTES, MESSAGE_PAGE_CATEGORIES, READ_AS_PDF_CATEGORIES, SIGNED_CATEGORY, category_of_extension,
    index_decision, is_extension_allowed, is_system_file, name_decision, needs_head,
)
from .paths import natural_sort_key
from .run_control import checkpoint
from .source_folder import (
    SourceFolderStalled, _list_folder, compute_hash, derive_group_key, relative_text, walk_source_stats,
)
from .windows_prep import window_base_names, window_key, window_spans
from .worker_pool import CallTimedOut, DaemonThreadExecutor, call_with_deadline, deadline_for_size


class SourceFolderUnavailable(RuntimeError):
    """The source folder cannot be read, so no plan can be trusted.

    Without this the plan would read an unreachable folder as "every
    document was removed" and offer to delete the whole index. A
    disconnected Drive, a moved folder or a changed drive letter must
    never reach the confirmation screen as a removal.
    """


# A removal nobody was shown is applied by the run only while it is small.
# The walk already refuses a folder that is missing, empty or silent, but a
# cloud drive can also list a folder without some of its files (a partial
# sync, an account switched, a subfolder unshared), and that reads exactly
# like "the person deleted them". Past these figures the documents stay in
# the index and the log sends the person to "Update collection", where the
# list is shown and confirmed.
MASS_REMOVAL_COUNT = 50
MASS_REMOVAL_MIN_COUNT = 10
MASS_REMOVAL_SHARE = 0.05


def removal_needs_confirmation(removed: int, total: int) -> bool:
    """Whether `removed` documents out of `total` in the index are too many
    to drop without the person seeing the list: 50 or more, or 10 or more
    when they are over 5% of the collection."""
    if removed >= MASS_REMOVAL_COUNT:
        return True
    return removed >= MASS_REMOVAL_MIN_COUNT and removed > MASS_REMOVAL_SHARE * max(total, 0)


@dataclass(frozen=True)
class FileChange:
    relative_path: str
    kind: str  # "new" | "changed" | "removed" | "generated"
    name: str
    size: int
    # The mtime from the walk, when there was one: with it the read of a new
    # file (the duplicate check) uses the stored results (`_READ_RESULTS`).
    mtime: float | None = None


def _fingerprint(entries: list[tuple[str, int, float]], changed_paths=()) -> str:
    """Cheap identity of the folder as the plan saw it.

    Invariant: the plan expires when, and only when, what would be applied
    differs from what the screen showed because of the source folder: a file
    came in, went out or had its bytes changed, or an unverified one became
    changed. A change only in the index (OCR redone, old pages repaired, a
    component that became ready) does not expire it, and the current plan is
    applied. That is why the paths, sizes and mtimes go in, and the changed
    files that the read of the bytes found (`changed_paths`), not the ones
    the index points to.
    """
    digest = hashlib.sha256()
    for relative_path, size, mtime in sorted(entries):
        digest.update(f"{relative_path}|{size}|{mtime:.6f}\n".encode("utf-8"))
    for relative_path in sorted(changed_paths):
        digest.update(f"~{relative_path}\n".encode("utf-8"))
    return digest.hexdigest()


def stale_page_paths(conn: sqlite3.Connection) -> set[str]:
    """Files still waiting to be read that already have pages.

    No ordinary path leaves that state: extraction writes the pages and
    `status = 'extracted'` in the same operation, and every reset in the
    update, the OCR retry and the renumbering deletes the pages first.
    An index written by an older version can still hold such a file: a
    document changed between two runs of the Execution screen, back at
    'discovered' with its old pages, on which the next extraction stops with
    `UNIQUE constraint failed: page.file_id, page.number`. Such a file is
    "changed" for the update even though its
    hash already matches the folder: what the index holds for it is stale.

    Cheap on a large project: only the few files not yet extracted are
    looked at, each by the `(file_id, number)` index.
    """
    marks, exempt = in_params(STALE_PAGES_EXEMPT)
    return {
        row[0]
        for row in conn.execute(
            "SELECT file.relative_path FROM file"
            f" WHERE file.status NOT IN ({marks})"
            " AND EXISTS (SELECT 1 FROM page WHERE page.file_id = file.id)",
            exempt,
        )
    }


# Deadline of each read in the GET routes (the notice of the Execution screen
# and the update screen). The deadline of the scan (`deadline_for_size`:
# 10 min + 2 min/MB) would leave the screen hanging for minutes or hours on a
# file that Drive does not deliver. With 15 s and the cut on consecutive
# stalls, the worst case stays near 45 s; the abandoned read goes on in its
# thread and the result counts for the next opening (`_READ_RESULTS`), so a
# large file that takes longer than that is checked on the next screen, not
# never. Whoever applies (the run, the Update button) uses the whole deadline.
SCREEN_READ_DEADLINE_SECONDS = 15.0
# Like the scan (`source_folder.MAX_CONSECUTIVE_TIMEOUTS`): several stalls in
# a row are the disk or Drive, not the file.
MAX_CONSECUTIVE_TIMEOUTS = 3
# Wait for a read in slices, so that Stop takes effect in the middle of it.
_STOP_POLL_SECONDS = 0.25

# Reads of this process, shared between plans (each opening of the screen
# makes one): while one runs on a path, abandoned by the deadline of another
# plan, no other is started on it, not even if the size or the mtime changed.
# Whoever comes later waits for it, up to its own deadline (the whole one,
# for whoever applies), and only uses the result if it read the same size and
# mtime. The finished ones count while the size and the mtime are the same,
# the same rule by which the plan decides, without reading, that a file did
# not change.
_READS_LOCK = threading.Lock()
_PENDING_READS: dict[str, tuple[int, float | None, Future]] = {}
_READ_RESULTS: dict[tuple[str, int, float], str] = {}
_MAX_READ_RESULTS = 4096


class _PlanReader:
    """The reads of a plan: the deadline of each one (that of the scan, or
    the ceiling of the screens), the cut on consecutive stalls and Stop
    between files and during the wait. `None`: it could not be read now. A
    cloud-only Drive placeholder, on a machine with no network, never
    answers or raises `OSError`."""

    def __init__(self, should_stop=None, deadline_cap: float | None = None):
        self.should_stop = should_stop
        self.deadline_cap = deadline_cap
        self.consecutive_timeouts = 0

    def hash(self, path: Path, size: int, mtime: float | None = None) -> str | None:
        checkpoint(self.should_stop)
        pending_key = os.path.normcase(str(path))
        result_key = (pending_key, size, mtime) if mtime is not None else None

        def read() -> str:
            try:
                value = compute_hash(path)
                if result_key is not None:
                    with _READS_LOCK:
                        if len(_READ_RESULTS) >= _MAX_READ_RESULTS:
                            _READ_RESULTS.pop(next(iter(_READ_RESULTS)))
                        _READ_RESULTS[result_key] = value
                return value
            finally:
                with _READS_LOCK:
                    _PENDING_READS.pop(pending_key, None)

        with _READS_LOCK:
            if result_key is not None and result_key in _READ_RESULTS:
                return _READ_RESULTS[result_key]
            if self.consecutive_timeouts >= MAX_CONSECUTIVE_TIMEOUTS:
                return None
            pending = _PENDING_READS.get(pending_key)
            if pending is None:
                # Registered while still under the lock: the `finally` of
                # `read`, which removes it from here, only runs afterwards.
                pending = (size, mtime, DaemonThreadExecutor().submit(read))
                _PENDING_READS[pending_key] = pending
        read_size, read_mtime, future = pending

        deadline = deadline_for_size(size)
        if self.deadline_cap is not None:
            deadline = min(deadline, self.deadline_cap)
        try:
            value = self._wait(future, deadline)
        except CallTimedOut:
            self.consecutive_timeouts += 1
            return None
        except OSError:
            return None
        self.consecutive_timeouts = 0
        if (read_size, read_mtime) != (size, mtime):
            return None  # it read other bytes: it decides nothing about these
        return value

    def _wait(self, future: Future, deadline: float) -> str:
        limit = time.monotonic() + deadline
        while True:
            remaining = limit - time.monotonic()
            if remaining <= 0:
                raise CallTimedOut(deadline)
            try:
                return future.result(timeout=min(_STOP_POLL_SECONDS, remaining))
            except FutureTimeoutError:
                checkpoint(self.should_stop)


def detect_changes(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    should_stop=None,
    include_removed: bool = True,
    listed=None,
    unverified: list[str] | None = None,
    reader: "_PlanReader | None" = None,
) -> tuple[list[FileChange], int, str]:
    """New, changed and removed files; how many are unchanged; and the
    folder's fingerprint.

    Raises `SourceFolderUnavailable` when the source folder is missing, or
    empty while the index is not.

    `include_removed=False` reports no removal at all. `listed`: the walk
    the caller already made
    (`source_folder.walk_source_stats`), so the folder is not walked twice.

    `unverified`: receives the path of each file whose size or mtime
    changed but that could not be read in time (`_PlanReader`). It is
    neither changed (a Drive hiccup does not discard windows) nor unchanged:
    it does not enter the count of unchanged files, and nothing is written,
    so the next run checks it again.

    `reader`: the reads of the plan (deadline, cut, Stop); by default, the
    deadline of the scan with `should_stop`.
    """
    if reader is None:
        reader = _PlanReader(should_stop)
    if unverified is None:
        unverified = []
    source_dir = Path(config.source_folder)
    try:
        if not source_dir.is_dir():
            raise SourceFolderUnavailable(str(source_dir))
        root = source_dir.resolve()
    except OSError:
        raise SourceFolderUnavailable(str(source_dir)) from None

    if listed is None:
        output_dir = Path(config.output_folder).resolve()
        try:
            listed = walk_source_stats(root, output_dir, should_stop=should_stop)
        except SourceFolderStalled:
            # A folder that never answered is a folder we cannot see,
            # and an unseen folder must never read as "its files were removed".
            raise SourceFolderUnavailable(str(source_dir)) from None
    # A walk cut short by Stop is a partial folder: it must never be read as
    # "the rest was removed".
    checkpoint(should_stop)
    if getattr(listed, "incomplete", False):
        raise SourceFolderUnavailable(str(source_dir))

    known = {
        row["relative_path"]: row
        for row in conn.execute(
            "SELECT relative_path, size, sha256, mtime, ocr_failed, status, error, extension FROM file"
        )
    }
    stale = stale_page_paths(conn)
    # One answer per extension: the media one looks at three components on disk.
    ready_by_extension: dict[str, bool] = {}

    # Rows from an old index whose path is under a folder that the scan
    # skips (the output of another project, a Set): a generated file, not a
    # document. They leave without confirmation and outside "removed".
    skipped = [folder.casefold() + "/" for folder in getattr(listed, "skipped_folders", ())]
    generated = {
        path for path in known
        if skipped and any(path.casefold().startswith(prefix) for prefix in skipped)
    }

    if not listed and set(known) - generated:
        raise SourceFolderUnavailable(str(source_dir))

    changes: list[FileChange] = []
    read_changed: list[str] = []  # changed according to the read of the bytes (`_fingerprint`)
    unchanged = 0
    entries: list[tuple[str, int, float]] = []
    seen: set[str] = set()

    for path, size, mtime in listed:
        # Size and time come from the folder listing itself. One
        # `stat` per file takes minutes on a Drive collection with over a
        # hundred thousand files, and the update notice would never show up
        # in time to be seen.
        relative_path = relative_text(path, root).replace(os.sep, "/")
        entries.append((relative_path, size, mtime))
        seen.add(relative_path)

        row = known.get(relative_path)
        if row is None:
            changes.append(FileChange(relative_path, "new", path.name, size, mtime))
            continue

        # A file waiting for a component (LibreOffice, ffmpeg/whisper) that
        # is not on this machine yet has no page in the index and nothing to
        # redo, not even if it was edited while it waited: it still has zero
        # pages and the group comes out identical. Reporting it as changed
        # would discard the windows of the group from it on at every run, and
        # the "Update" notice would never go away. Nothing is read: the scan
        # records the new bytes and keeps it waiting
        # (`scanning._record_scanned_file`). With the component present, it
        # falls under the rule below (`ocr_failed`), also without a read, and
        # goes in together with the windows of the group.
        if is_waiting_component(row["status"], row["error"]) and relative_path not in stale:
            extension = row["extension"] or ""
            if extension not in ready_by_extension:
                # Local import: the conversion brings PyMuPDF and the rest of
                # the chain, and only a file in this situation needs it here.
                from .conversion import component_ready

                ready_by_extension[extension] = component_ready(extension)
            if not ready_by_extension[extension]:
                unchanged += 1
                continue

        # A file whose OCR failed is "changed" for the update even
        # with the same bytes — its pages are blank in the index, and the
        # conversion's own retry (`requeue_ocr_failures`) holds such a file
        # back once the project has windows, pointing here. Treating it as
        # changed is what discards its group's windows correctly and sends
        # it back through OCR.
        # The same for a file left with stale pages (see
        # `stale_page_paths`).
        if row["ocr_failed"] or relative_path in stale:
            changes.append(FileChange(relative_path, "changed", path.name, size))
            continue

        # What cannot be indexed now (archive, media without `midia`, secret,
        # Google shortcut...) but is already in the index from an older
        # version leaves as removed, with the usual confirmation; the scan
        # lists it again as skipped. By the name only: nothing is read.
        if row["status"] not in OUT_OF_INDEX and name_decision(
            path.name, config.extensions
        ) is not None:
            if include_removed:
                changes.append(FileChange(relative_path, "removed", path.name, 0))
            continue

        if row["size"] == size and row["mtime"] == mtime:
            unchanged += 1
            continue

        # A skipped file has no hash (it was never read): there is nothing to
        # recompute, and the scan reassesses the file on its own.
        if not row["sha256"]:
            # But, if the edit made it indexable (the private key left a
            # `.txt`), the scan puts it in the group, and its pages would
            # land underneath the following windows, already classified.
            # It enters the plan as new, which is what it becomes.
            if row["status"] == SKIPPED:
                verdict = _now_indexable(path, config)
                if verdict is None:
                    unverified.append(relative_path)
                    continue
                if verdict:
                    changes.append(FileChange(relative_path, "new", path.name, size, mtime))
                    read_changed.append(relative_path)
                    continue
            unchanged += 1
            continue

        # Size or time moved. Only now is reading the bytes worth it.
        # An unreadable file stays out of the changed ones, as in the scan,
        # which leaves the file untouched and looks at it again next time:
        # calling it changed would delete the pages of a document nobody
        # read. But it is not "unchanged" either: it goes out separately, for
        # the notice.
        file_hash = reader.hash(path, size, mtime)
        if file_hash is None:
            unverified.append(relative_path)
            continue
        if file_hash == row["sha256"]:
            unchanged += 1
            continue

        # A copy (`duplicate`) has no group and no pages; with content of
        # its own, it enters the group as a new document. As "changed", no
        # group would contain it and nothing would be discarded.
        kind = "new" if row["status"] == DUPLICATE else "changed"
        changes.append(FileChange(relative_path, kind, path.name, size, mtime if kind == "new" else None))
        read_changed.append(relative_path)

    for relative_path in sorted(generated):
        changes.append(FileChange(relative_path, "generated", Path(relative_path).name, 0))

    if include_removed:
        # A file the walk could not see (its folder did not list,
        # its size could not be read) is not a removed file. It is left as
        # it is and checked again on the next run.
        unread_files = {path.casefold() for path in getattr(listed, "unread_files", ())}
        unread_folders = [
            folder.strip("/").casefold() + "/" if folder.strip("/") else ""
            for folder in getattr(listed, "unread_folders", ())
        ]
        candidates = []
        for relative_path in sorted(set(known) - seen - generated):
            folded = relative_path.casefold()
            if folded in unread_files or any(folded.startswith(prefix) for prefix in unread_folders):
                unverified.append(relative_path)
                continue
            candidates.append(relative_path)
        gone = _confirmed_gone(root, candidates, should_stop)
        for relative_path in candidates:
            if relative_path not in gone:
                unverified.append(relative_path)
                continue
            changes.append(
                FileChange(relative_path, "removed", Path(relative_path).name, 0)
            )

    return changes, unchanged, _fingerprint(entries, read_changed)


def _confirmed_gone(root: Path, candidates: list[str], should_stop=None) -> set[str]:
    """Which of the files the walk did not find are really gone.

    A removal is applied without a confirmation screen, so one
    listing is not taken at its word: a Drive folder that answered a
    listing with fewer files than it has would cost the classification of
    every one of them. Each candidate's folder is listed a second time,
    once per folder. A file is gone when that listing answers and does not
    have it, or when the folder itself is confirmed gone the same way, up
    to the source folder. A folder that does not answer, or a file that is
    there after all, confirms nothing: the caller reports it as unverified
    and the next run looks again.
    """
    listings: dict[str, set[str] | None] = {}

    def names(folder: str) -> set[str] | None:
        if folder not in listings:
            checkpoint(should_stop)
            try:
                found = {entry.name.casefold() for entry in _list_folder(root / folder if folder else root)}
            except FileNotFoundError:
                parent, _slash, name = folder.rpartition("/")
                above = names(parent) if folder else None
                found = set() if above is not None and name.casefold() not in above else None
            except (OSError, SourceFolderStalled):
                found = None
            listings[folder] = found
        return listings[folder]

    gone: set[str] = set()
    for number, relative_path in enumerate(candidates):
        if number % 500 == 0:
            checkpoint(should_stop)
        folder, _slash, name = relative_path.rpartition("/")
        present = names(folder)
        if present is None:
            continue
        # A name the walk leaves out on purpose (a system file) is in the
        # folder and is still a removal from the index.
        if name.casefold() not in present or is_system_file(root / relative_path):
            gone.add(relative_path)
    return gone


def _now_indexable(path: Path, config: ProjectConfig) -> bool | None:
    """Would the scan index this file now? The scan's own rules
    (`scanning._ignore_reason`): by name, then the first bytes of a
    text-like candidate. `None` when those bytes could not be read."""
    name = path.name
    if name_decision(name, config.extensions) is not None:
        return False
    if not is_extension_allowed(path.suffix.lower(), config.extensions):
        return False
    if not needs_head(name, config.extensions):
        return True

    def read() -> bytes:
        with open(path, "rb") as file:
            return file.read(HEAD_BYTES)

    try:
        head = call_with_deadline(read, deadline=_HEAD_DEADLINE_SECONDS)
    except (OSError, CallTimedOut):
        return None
    return index_decision(name, head, config.extensions) is None


# The first bytes of one file: a block, even through Google Drive.
_HEAD_DEADLINE_SECONDS = 60.0


@dataclass(frozen=True)
class GroupInvalidation:
    """What one group loses when the update is applied.

    `first_divergent_page` is 0-based and counted over the group's
    concatenated pages, the same coordinate `window_spans` works in.

    `discard_whole_group` exists because an index cannot say "everything
    the table holds for this group". `first_affected_window` is a
    position in the layout *derived* from the current pages, so deleting
    by `spans[first_affected_window:]` can only ever reach windows that
    layout describes. When the stored layout disagrees with the derived
    one, the rows that need deleting are precisely the ones the derived
    layout does not account for — 36 stored against 2 derived would
    delete at most 2 keys, and possibly none that exist, leaving 34
    stale windows behind. The flag lets the caller delete by
    `group_key` instead of span by span.

    When it is set, `windows_discarded` is the number of rows actually
    stored for the group — what will really be deleted — and
    `windows_kept` is 0. Reporting the derived count there would show
    the user 2 when 36 windows are going back to the model, understating
    exactly the cost this flag exists to make visible.
    """

    group_key: str
    first_divergent_page: int
    first_affected_window: int
    windows_discarded: int
    windows_kept: int
    files_to_renumber: tuple[str, ...]
    discard_whole_group: bool = False
    # The positions (in the derived layout) of the only windows to
    # discard, when the change happened in place and nothing after it
    # moved (see `_in_place_windows`). `None`: every window from
    # `first_affected_window` on, the rule for anything that shifts pages.
    affected_windows: tuple[int, ...] | None = None


@dataclass(frozen=True)
class UpdatePlan:
    new: tuple[FileChange, ...]
    changed: tuple[FileChange, ...]
    removed: tuple[FileChange, ...]
    groups: tuple[GroupInvalidation, ...]
    unchanged_count: int
    fingerprint: str
    # Rows that were already in the index under a generated folder. They ask
    # for no confirmation and do not count for `is_empty`: they leave on the
    # next scan.
    generated: tuple[FileChange, ...] = ()
    # Size or mtime changed, but the file could not be read in time (see
    # `detect_changes`). Neither changed nor unchanged; checked again on the
    # next run.
    unverified: tuple[str, ...] = ()

    @property
    def has_changes(self) -> bool:
        """There is something to apply."""
        return bool(self.new or self.changed or self.removed)

    @property
    def is_empty(self) -> bool:
        """Nothing to show: neither something to apply, nor files that could
        not be checked (these also light the notice of the Execution screen)."""
        return not (self.has_changes or self.unverified)

    @classmethod
    def witness(cls, fingerprint: str) -> "UpdatePlan":
        """Only the fingerprint the person confirmed, which is all
        `apply_update_plan` reads from the plan it receives (the route does
        not walk the folder a third time to rebuild it)."""
        return cls((), (), (), (), 0, fingerprint)

    @property
    def files_needing_ocr(self) -> int:
        """Only these pay OCR again. The files that merely get renumbered
        are re-read from `<output>/converted/`."""
        return len(self.new) + len(self.changed)

    @property
    def windows_to_reclassify(self) -> int:
        """Windows certain to go back to the model.

        Exact, and deliberately not the whole answer: the windows a *new*
        document will add depend on its page count, which nothing knows
        before extraction. The screen says so rather than estimating.
        """
        return sum(group.windows_discarded for group in self.groups)


def first_affected_window(
    old_spans: list[tuple[int, int]],
    first_divergent_page: int,
    window_size: int,
) -> int:
    """Index of the first window that must be discarded.

    Everything from this index on goes back to the model; everything
    before it is preserved. The return value may equal `len(old_spans)`,
    meaning *nothing* is discarded — callers must slice (`spans[index:]`,
    which is empty) rather than index.

    Two conditions, not one. The obvious one is the window that covers the
    first divergent page: the loop below.

    The one that is easy to miss: the **last** window of a group is
    clamped by the total page count (`min(start + window_size,
    page_count)`), so it can change extent even when no page before it
    moved. The fallback covers that, and it is reached only when
    `first_divergent_page >= page_count` — no span satisfies
    `end > first_divergent_page` otherwise, since the last span always
    ends exactly at `page_count`.

    That is the pure-append case in all but one degenerate shape. A
    removed or changed file *can* reach the fallback if its own stored
    page count is zero and it sorts last: the divergence is then its
    start offset, which equals `page_count`. The outcome stays correct —
    a file with no pages contributes nothing, so the surviving layout is
    identical either way — but the branch is better described as "the
    divergence lies at or past the last page" than as "an append".

    In that branch the last window survives exactly when it was
    *full-size*. If `end == start + window_size`, then `start +
    window_size <= old_count <= new_count`, so the new layout re-derives
    the identical `end` at the same `start` — same span, same key, same
    pages, and discarding it would re-run the model over text that
    provably did not change. If instead it was truncated (`end - start <
    window_size`, i.e. it hit the clamp), more pages make `end` grow, the
    key changes, and it must go.

    Worked example, both halves: 500 pages at window 16 / overlap 2 gives
    36 windows whose last is `(490, 500)` — truncated, 10 pages wide — so
    appending 10 pages discards exactly 1 and preserves 35. But 30 pages
    at the same settings gives `[(0, 16), (14, 30)]`, whose last is
    full-size; appending there discards nothing.

    `window_size` comes from the configuration: a one-window group cannot
    be read back from its layout (`(0, page_count)` looks the same whether
    the group is shorter than a window or exactly one window long).
    """
    if not old_spans:
        return 0

    for index, (_start, end) in enumerate(old_spans):
        if end > first_divergent_page:
            return index

    last_start, last_end = old_spans[-1]
    if last_end - last_start < window_size:
        return len(old_spans) - 1
    return len(old_spans)


def _divergence_page(
    stored: list[tuple[str, int]], intended: list[str], changed: set[str]
) -> int:
    """First page position at which the group stops matching the index.

    `stored` is `(relative_path, page_count)` in the group's current page
    order; `intended` the paths the group will have, naturally sorted.
    """
    page_offset = 0
    for index, (relative_path, page_count) in enumerate(stored):
        if index >= len(intended):
            return page_offset
        if intended[index] != relative_path or relative_path in changed:
            return page_offset
        page_offset += page_count or 0

    return page_offset


# Not `PAGED_CATEGORIES`: an image is one page, and a signed file (it may
# hold a PDF) and the message categories may have several.
_MAYBE_SEVERAL_PAGES = (*READ_AS_PDF_CATEGORIES, SIGNED_CATEGORY, *MESSAGE_PAGE_CATEGORIES)


def _always_one_page(relative_path: str) -> bool:
    """Extraction gives exactly one page to every file that is not a PDF
    (`extraction._extract_file_pages`): its text, whatever its length. The
    exceptions are the formats with pages of their own: PDF, the paged ones
    (EPUB, XPS…), a signed file (it may hold a PDF) and the mailbox (a page
    per message)."""
    return category_of_extension(Path(relative_path).suffix) not in _MAYBE_SEVERAL_PAGES


def _in_place_windows(
    stored: list[tuple[str, int]],
    intended: list[str],
    changed_paths: set[str],
    old_spans: list[tuple[int, int]],
) -> tuple[int, ...] | None:
    """The windows holding the changed pages, when nothing else moves.

    A change shifts the pages after it only if the group gains or loses a
    file, or a changed file may come back with a different page count. A
    one-page document changed in place — an HTML act, a text file — keeps
    every later page where it was, so every later sheet number and window
    stays right. Discarding them all anyway is costly: in a legislation
    folder of a hundred thousand acts, a few acts changed by the site would
    send most of the folder back through extraction and every later window
    back to the classification.

    `None` when the change is not in place, and the caller falls back to
    "everything from the divergence on".
    """
    if intended != [path for path, _ in stored]:
        return None
    offsets: list[int] = []
    page_offset = 0
    for relative_path, page_count in stored:
        if relative_path in changed_paths:
            if page_count != 1 or not _always_one_page(relative_path):
                return None
            offsets.append(page_offset)
        page_offset += page_count
    return tuple(
        index
        for index, (start, end) in enumerate(old_spans)
        if any(start <= offset < end for offset in offsets)
    )


def _files_to_renumber(
    stored: list[tuple[str, int]],
    first_divergent_page: int,
    changed_paths: set[str],
    removed_paths: set[str],
) -> tuple[str, ...]:
    """Untouched files whose pages must nonetheless be renumbered.

    Bounded by the divergence on purpose. The invalidation step deletes
    the pages of every file named here so they can be re-inserted with new
    sheet numbers; naming every unchanged file of the group would delete
    the pages of documents nothing touched and force the whole collection
    back through extraction and
    OCR. That is the exact cost the incremental update exists to avoid.

    A file that *starts* before the divergence keeps its pages and its
    numbering, because everything ahead of it is unchanged. A file that
    starts at or after it is shifted by whatever happened at the
    divergence, so its sheet numbers move even though its bytes did not.
    Files that changed or were removed are not listed: their pages are
    handled by re-extraction and deletion respectively. Nor is a file
    with no pages — a failed extraction leaves one behind, and it has
    nothing to renumber and no converted output to be re-read from.
    """
    renumber: list[str] = []
    page_offset = 0
    for relative_path, page_count in stored:
        if (
            page_count > 0
            and page_offset >= first_divergent_page
            and relative_path not in changed_paths
            and relative_path not in removed_paths
        ):
            renumber.append(relative_path)
        page_offset += page_count
    return tuple(renumber)


def _stored_window_keys(conn: sqlite3.Connection, group_key: str) -> set[str]:
    """The keys the `window` table actually holds for the group."""
    return {
        row["key"]
        for row in conn.execute(
            "SELECT key FROM window WHERE group_key = ?", (group_key,)
        )
    }


def _derived_window_keys(base_name: str, spans: list[tuple[int, int]]) -> set[str]:
    """The keys `prepare_windows` would write for `spans`.

    Built by the same two functions that step uses — `window_base_names`
    for `base_name`, then `window_key` — rather than by a second formatting
    of the same numbers here, for the reason this module exists to respect:
    a value derived by one set of rules and consumed by another is the
    defect class this feature keeps producing.
    """
    return {window_key(base_name, start, end) for start, end in spans}


def _layout_disagrees(stored_keys: set[str], derived_keys: set[str]) -> bool:
    """Whether the layout on record contradicts the one derived here.

    Nothing else in this module reads the `window` table: the counts it
    reports are predictions about a layout recomputed from the pages. A
    prediction with nothing confirming it is how a wrong geometry stays
    invisible, so this checks the stored rows against the derived ones.

    Keys, and not counts. A stored *subset* of the derived keys is the
    normal state immediately after a successful apply: the invalidation
    deleted the tail windows and `prepare_windows` has not run yet to
    recreate them, so the group legitimately holds fewer rows than its
    pages imply — and every row it does hold is one the derived layout
    still names, at the same span, over the same pages. Comparing counts
    would read that as corruption and discard the whole group, which on
    the Execution screen is one click away from the previous apply: the
    banner fires before `scan` has run, the plan is not empty yet, and a
    second Update would throw away every preserved window and every
    `raw_items.jsonl` line of the group. That is option A of §5, the one
    the design rejected.

    A disagreement is therefore a stored key the derived layout does not
    know about: a row that no recomputed span accounts for, which is
    exactly the row `spans[first_affected_window:]` could never reach.

    A group with *no* stored windows is not a disagreement either (the
    empty set has nothing the derived layout lacks). It has simply never
    been through `prepare_windows` — normal before the first
    classification — and there is no layout to contradict.
    """
    return bool(stored_keys - derived_keys)


def _stored_geometry(
    conn: sqlite3.Connection,
) -> dict[str, list[tuple[str, int]]]:
    """Each group's `(relative_path, page_count)` in the group's page order.

    The page counts are counted from the `page` table, never read from
    `file.page_count`. The two disagree in ordinary operation, and the
    windows that actually exist were built by
    `windows_prep.pages_for_group`, which counts page rows — so reading
    the column here would give this module a different geometry from the
    one the index was built with, and from the one the invalidation step
    will slice against.

    Two routes to the disagreement, both reachable without anything going
    wrong at the user's end:

    - `conversion.py` writes `page_count = N` on success; if extraction
      then fails, it writes only `status = 'failed'` and leaves that `N`
      behind with zero page rows. One unreadable PDF is enough.
    - `scanning._update_file` sets `page_count = NULL` on a re-scan
      without deleting the file's pages — the same disagreement in the
      opposite direction.

    A file with no pages stays in the list with a count of zero rather
    than being dropped. It contributes nothing to the geometry, but
    `_divergence_page` compares this list positionally against the
    intended membership, and silently omitting a file would shift every
    position after it and place the divergence too early.
    """
    rows = conn.execute(
        """
        SELECT file.relative_path AS relative_path,
               file.group_key     AS group_key,
               COUNT(page.id)     AS page_rows
        FROM file
        LEFT JOIN page ON page.file_id = file.id
        WHERE file.group_key IS NOT NULL AND file.status != ?
        GROUP BY file.id
        """,
        (DUPLICATE,),
    ).fetchall()

    stored_by_group: dict[str, list[tuple[str, int]]] = {}
    for row in rows:
        stored_by_group.setdefault(row["group_key"], []).append(
            (row["relative_path"], row["page_rows"])
        )

    # Natural order, not insertion order: this must be the same sequence
    # `pages_for_group` concatenates, or the page offsets computed here
    # would name positions the windows never had.
    for group_key in stored_by_group:
        stored_by_group[group_key].sort(key=lambda pair: natural_sort_key(pair[0]))

    return stored_by_group


def _intended_membership(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    source_dir: Path,
    new_files: list[FileChange],
    removed_paths: set[str],
    reader: _PlanReader | None = None,
) -> list[tuple[str, str]]:
    """`(relative_path, group_key)` the collection will have after the update.

    A new path joins a group only if `scanning.scan` would put it in one,
    and by the same three rules `scan` applies in the same order:

    - an extension outside `config.extensions` becomes `skipped` with
      `group_key = NULL`, so it belongs to no group;
    - content already indexed under another path becomes `duplicate`,
      also with no group;
    - anything else gets `derive_group_key`.

    Deriving membership by a shorter rule than the pipeline's would be one
    value computed twice: dropping a `leiame.txt` into a PDF-only
    collection, or a second copy of a document already indexed, would make
    the group look changed and invalidate every window in it: 36 windows
    for a README, rebuilt byte-identical to the ones discarded. §11 of the
    design asks for "duplicata continua
    tratada como hoje", so this is the stated behaviour, not a tuning.

    The duplicate rule needs the new file's hash, and hashing is the cost
    this module works hard to avoid. It is affordable here because only
    genuinely new paths reach it — never the unchanged majority — and the
    pipeline is about to read those same bytes anyway. `known_hashes`
    grows as the loop runs, mirroring `scan`, which sees the first copy of
    a brand-new document as the original and every later one as a
    duplicate; both walk the paths in the same sorted order, so both pick
    the same original.
    """
    if reader is None:
        reader = _PlanReader()
    members: list[tuple[str, str]] = []
    # Content of the index after the apply, by size: two files can only be
    # duplicates if they have the same size, so a new file is hashed only
    # when its size is already taken. Hashing every new file would read
    # each one whole through Google Drive just to learn, almost always,
    # that it is not a duplicate. Within one size, the hashes of the
    # files already indexed come from the table, and those of new files
    # are computed only when a later new file of the same size needs them.
    hashes_by_size: dict[int, set[str]] = {}
    unhashed_by_size: dict[int, list[FileChange]] = {}

    # One read of the table for both the groups and the hashes.
    for row in conn.execute(
        "SELECT relative_path, group_key, status, sha256, size FROM file"
    ):
        if row["relative_path"] in removed_paths:
            continue
        if row["group_key"] is not None and row["status"] != DUPLICATE:
            members.append((row["relative_path"], row["group_key"]))
        if row["sha256"]:
            hashes_by_size.setdefault(row["size"], set()).add(row["sha256"])

    # The rows this plan is about to delete are excluded on purpose: the
    # set has to describe the index as `scan` will find it *after* the
    # apply, not as it stands now. A rename reaches the plan as a removal
    # of the old path plus a new file with identical bytes, so seeding
    # from the whole table would make the new path a duplicate of the row
    # that is on its way out. It would then be dropped from the intended
    # membership, while `scan` (running after the old row was deleted)
    # would see a genuinely new document, give it a group, and insert pages
    # no window layout accounts for. Renaming a file to a name that
    # sorts earlier would shift every sheet number after it, silently.

    def _hash(change: FileChange) -> str | None:
        # Unreadable, already gone between the walk and this read, or never
        # answering in time (`_PlanReader`). `None`.
        return reader.hash(source_dir / change.relative_path, change.size, change.mtime)

    for change in new_files:
        # Same name-level decision the scan makes before hashing (archive,
        # Google shortcut, audio/video not selected, key by name…). What only
        # the first bytes reveal (a private key inside a `.txt`, binary
        # content) is not read here, as the plan never reads a new file just
        # to describe it; at worst a group is treated as changed once more.
        if name_decision(Path(change.relative_path).name, config.extensions) is not None:
            continue
        if not is_extension_allowed(
            Path(change.relative_path).suffix.lower(), config.extensions
        ):
            continue

        size = change.size
        if size not in hashes_by_size and size not in unhashed_by_size:
            # No file of this size: cannot be a duplicate. Remember it in
            # case a later new file has the same size.
            unhashed_by_size[size] = [change]
        else:
            known = hashes_by_size.setdefault(size, set())
            for earlier in unhashed_by_size.pop(size, []):
                earlier_hash = _hash(earlier)
                if earlier_hash is not None:
                    known.add(earlier_hash)
            file_hash = _hash(change)
            # Without the hash it is not known whether it is a copy, and it
            # counts as a member of the group. Leaving it out looks like the
            # safe side, but the scan, right after, usually reads it: it
            # enters the group and its pages land underneath the following
            # windows, with nothing having discarded them. Counting it costs,
            # at worst, one extra discard when it really was a copy.
            if file_hash is not None and file_hash in known:
                continue
            if file_hash is not None:
                known.add(file_hash)

        group_key = derive_group_key(change.relative_path, source_dir, config)
        if group_key is not None:
            members.append((change.relative_path, group_key))

    return members


def build_update_plan(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    language: str | None = None,
    record_warnings: bool = True,
    should_stop=None,
    include_removed: bool = True,
    listed=None,
    read_deadline: float | None = None,
) -> UpdatePlan:
    """The whole plan: what changed, and what invalidating it would cost.

    `language` is used only for the layout-mismatch warning described in
    the module docstring; it falls back to `DEFAULT_LANGUAGE` like every
    other `record_event` caller that cannot see the interface's choice.

    `record_warnings=False` makes the call write nothing whatsoever — the
    mode the read-only GET routes use, so that opening a screen can never
    modify the project. The plan returned is identical either way; only
    the log entry is suppressed.

    `include_removed` and `listed`: see `detect_changes`. `read_deadline`:
    ceiling on the deadline of each read, for the GET routes
    (`SCREEN_READ_DEADLINE_SECONDS`).
    """
    reader = _PlanReader(should_stop, read_deadline)
    unverified: list[str] = []
    changes, unchanged, fingerprint = detect_changes(
        conn, config, should_stop=should_stop, include_removed=include_removed, listed=listed,
        unverified=unverified, reader=reader,
    )
    # The notice about the unverified files does not come from here: each
    # opening of the screen, the Update button and the extraction build a
    # plan, and the log would repeat it two or three times per click. The one
    # that records it, once per run, is the automatic update of the scan step
    # (`apply_pending_changes`).
    return plan_from_changes(
        conn, config, changes, unchanged, fingerprint, language=language,
        record_warnings=record_warnings, unverified=tuple(unverified), reader=reader,
    )


def plan_from_changes(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    changes: list[FileChange],
    unchanged: int,
    fingerprint: str,
    language: str | None = None,
    record_warnings: bool = True,
    unverified: tuple[str, ...] = (),
    reader: _PlanReader | None = None,
) -> UpdatePlan:
    """What invalidating `changes` would cost, from the index as it stands.

    The half of `build_update_plan` that neither walks the folder nor reads
    a byte (a new file of a size already indexed is the one exception, see
    `_intended_membership`). The scan uses it alone for one changed file
    whose old data the update did not get to discard
    (`invalidation.discard_changed_file`)."""
    by_kind: dict[str, list[FileChange]] = {"new": [], "changed": [], "removed": [], "generated": []}
    for change in changes:
        by_kind[change.kind].append(change)

    changed_paths = {change.relative_path for change in by_kind["changed"]}
    # For the geometry of the groups, a generated file that leaves weighs
    # like a removed one: it disappears from the group and shifts what comes
    # after it.
    removed_paths = {change.relative_path for change in by_kind["removed"]} | {
        change.relative_path for change in by_kind["generated"]
    }

    source_dir = Path(config.source_folder).resolve()
    stored_by_group = _stored_geometry(conn)

    intended_by_group: dict[str, list[str]] = {}
    for relative_path, group_key in _intended_membership(
        conn, config, source_dir, by_kind["new"], removed_paths, reader
    ):
        intended_by_group.setdefault(group_key, []).append(relative_path)
    for group_key in intended_by_group:
        intended_by_group[group_key].sort(key=natural_sort_key)

    groups: list[GroupInvalidation] = []
    base_name_of = window_base_names(conn)
    for group_key, stored in stored_by_group.items():
        intended = intended_by_group.get(group_key, [])
        touched = any(
            path in changed_paths or path in removed_paths for path, _ in stored
        ) or intended != [path for path, _ in stored]
        if not touched:
            continue

        divergent_page = _divergence_page(stored, intended, changed_paths)
        page_count = sum(count for _, count in stored)
        old_spans = window_spans(page_count, config.pages_per_window, config.overlap)

        stored_keys = _stored_window_keys(conn, group_key)
        derived_keys = _derived_window_keys(base_name_of(group_key), old_spans)
        stored_windows = len(stored_keys)

        if _layout_disagrees(stored_keys, derived_keys):
            # The derived layout is not the one on record, so no claim
            # about which windows survive can be trusted. Discarding the
            # whole group is the conservative-correct answer; the event
            # puts the cost in the log instead of letting it be silent.
            # Refusing the plan outright would block the user in a state
            # that reclassifying fully recovers.
            #
            # The counts below are the stored ones, not the derived
            # ones: the caller will delete by `group_key`, so what goes
            # back to the model is every row the table holds.
            if record_warnings:
                record_event(
                    conn,
                    "update",
                    "warning",
                    "log.update.layout_mismatch",
                    {
                        "group": group_key,
                        "stored": stored_windows,
                        "derived": len(old_spans),
                    },
                    language=language,
                )
            discard_whole_group = True
            affected = 0
            discarded = stored_windows
            kept = 0
        else:
            discard_whole_group = False
            in_place = _in_place_windows(stored, intended, changed_paths, old_spans)
            if in_place is not None:
                groups.append(
                    GroupInvalidation(
                        group_key=group_key,
                        first_divergent_page=divergent_page,
                        first_affected_window=in_place[0] if in_place else len(old_spans),
                        windows_discarded=len(in_place),
                        windows_kept=len(old_spans) - len(in_place),
                        files_to_renumber=(),
                        affected_windows=in_place,
                    )
                )
                continue
            affected = first_affected_window(
                old_spans, divergent_page, config.pages_per_window
            )
            discarded = max(0, len(old_spans) - affected)
            kept = affected

        groups.append(
            GroupInvalidation(
                group_key=group_key,
                first_divergent_page=divergent_page,
                first_affected_window=affected,
                windows_discarded=discarded,
                windows_kept=kept,
                files_to_renumber=_files_to_renumber(
                    stored, divergent_page, changed_paths, removed_paths
                ),
                discard_whole_group=discard_whole_group,
            )
        )

    return UpdatePlan(
        new=tuple(by_kind["new"]),
        changed=tuple(by_kind["changed"]),
        removed=tuple(by_kind["removed"]),
        groups=tuple(groups),
        unchanged_count=unchanged,
        fingerprint=fingerprint,
        generated=tuple(by_kind["generated"]),
        unverified=unverified,
    )
