# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Scan of the source folder (section 5, step 1 of the specification).

Walks the source folder recursively, computes each file's hash, derives the
group key according to the configuration, and writes the inventory to the
`file` table. A file with no content change under the same path is only
recounted (idempotency — acceptance criteria 1 and 2); when its size and
modification time match the inventory, its bytes are not even read. A file whose content
already exists under another path is written with `status = 'duplicate'`
(not reprocessed, but present in the inventory: without this row, the
progress bar never reaches 100%). An extension outside the configured list
is marked `skipped`, with an event.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .config import ProjectConfig
from .db import BatchWriter
from .events import record_event
from .file_status import (
    DISCOVERED, DUPLICATE, OUT_OF_INDEX, SKIPPED, in_params, is_waiting_component, reset_to_discovered,
)
from .file_types import (
    HEAD_BYTES,
    REASON_NOT_SELECTED,
    index_decision,
    is_extension_allowed,
    name_decision,
    needs_head,
)
from .i18n import DEFAULT_LANGUAGE, nested, translate
from .invalidation import discard_changed_file, discard_entering_file
from . import source_folder
from .source_folder import (
    MAX_CONSECUTIVE_TIMEOUTS,
    STAT_DEADLINE_SECONDS,
    SourceFile,
    compute_hash,
    derive_group_key,
)
from .workdir import converted_artifact_path
from .worker_pool import CallTimedOut, StepStalledError, call_with_deadline, deadline_for_size


@dataclass
class ScanResult:
    total_found: int = 0
    discovered: int = 0
    updated: int = 0
    ignored: int = 0
    skipped: int = 0
    # Waiting for a component and edited: new bytes recorded, without going
    # back to the queue (they do not count in `updated`).
    waiting_updated: int = 0
    # Files ignored in this run, by reason (`file_types.REASON_*`).
    ignored_by_reason: dict[str, int] = field(default_factory=dict)
    # Every ignored file this run came across, as `(reason, relative path)`:
    # the new ones and those an earlier scan had already left out.
    ignored_files: list[tuple[str, str]] = field(default_factory=list)
    # Copies (`duplicate`) released because the original changed content
    # (`_release_copies_of_old_content`). A set, filled inside the batch
    # operation: a batch redone after "database is locked" does not count
    # the same copy twice. `pipeline._scan_step` looks at it to put the
    # copies in the index in the same run.
    released_copies: set[str] = field(default_factory=set)


def read_head(path: Path) -> bytes:
    """Only the start of the file: enough for `index_decision` to decide
    without downloading a large file from Drive."""
    with open(path, "rb") as file:
        return file.read(HEAD_BYTES)


def _list_known_files(conn: sqlite3.Connection) -> tuple[set[str], dict[str, sqlite3.Row]]:
    rows = conn.execute("SELECT relative_path, size, sha256, mtime, status, error FROM file").fetchall()
    # "" is the hash of a file ignored without being read: it identifies no
    # content.
    known_hashes = {row["sha256"] for row in rows if row["sha256"]}
    by_path = {row["relative_path"]: row for row in rows}
    return known_hashes, by_path


def _insert_file(
    conn: sqlite3.Connection,
    relative_path: str,
    name: str,
    extension: str,
    size: int,
    file_hash: str,
    mtime: float,
    group_key: str | None,
    status: str,
    error: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO file
            (relative_path, name, extension, size, sha256, mtime, group_key, status, error)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (relative_path, name, extension, size, file_hash, mtime, group_key, status, error),
    )
    # Back in the folder, so no longer "removed" — otherwise `review.md`
    # would go on listing a document that is right there in the index.
    conn.execute("DELETE FROM removed_file WHERE relative_path = ?", (relative_path,))


def _update_file(
    conn: sqlite3.Connection,
    relative_path: str,
    name: str,
    extension: str,
    size: int,
    file_hash: str,
    mtime: float,
    group_key: str | None,
    status: str,
    error: str | None = None,
) -> None:
    """New bytes for a known row, with `status` `discovered` or `skipped`."""
    conn.execute(
        "UPDATE file SET name = ?, extension = ?, size = ?, sha256 = ?, mtime = ?, group_key = ?"
        " WHERE relative_path = ?",
        (name, extension, size, file_hash, mtime, group_key, relative_path),
    )
    if status == DISCOVERED:
        # The same reset as everywhere else (the language was the old bytes').
        reset_to_discovered(conn, relative_path=relative_path)
        return
    # Ignored by the scan: its intermediate was already deleted
    # (`_drop_derived_data`), so `needs_ocr` goes too.
    conn.execute(
        "UPDATE file SET status = ?, error = ?, page_count = NULL, needs_ocr = 0, ocr_lang = NULL,"
        " language = NULL, ocr_failed = 0 WHERE relative_path = ?",
        (status, error, relative_path),
    )


def scan(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    *,
    should_stop: Callable[[], bool] | None = None,
    language: str | None = None,
    files: list[Path] | list[SourceFile] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> ScanResult:
    """`should_stop`: a no-argument function returning True to cooperatively
    interrupt between one file and the next (see `run_control.py`) —
    the step is resumable, so stopping here loses nothing.

    `language`: interface language for the events recorded here. Falls back
    to `DEFAULT_LANGUAGE` in `record_event` itself when not given.

    `files`: the walk already made by the caller (`walk_source_stats`, in
    order; bare paths are accepted too), so a large folder is not walked a second time before the
    first file is hashed. `None` walks it here.

    `on_progress(files_done, bytes_done)`: called before each file and once
    at the end, so the progress bar can follow a scan that adds no rows:
    a second scan of an unchanged folder, which the row count sees as
    "0 / N" from start to finish."""
    source_dir = Path(config.source_folder).resolve()
    output_dir = Path(config.output_folder).resolve()

    known_hashes, known_paths = _list_known_files(conn)

    result = ScanResult()

    if files is None:
        files = source_folder.walk_source_stats(source_dir, output_dir)

    writer = BatchWriter(conn)
    try:
        _scan_files(
            writer, conn, config, source_dir, files, known_hashes, known_paths, result,
            should_stop, language, on_progress,
        )
        writer.flush()
    except BaseException as exc:
        if isinstance(exc, sqlite3.Error):
            writer.discard()
        else:
            try:
                writer.flush()  # what was already checked stays checked
            except Exception:
                writer.discard()
        raise

    _record_ignored_files(conn, result, source_dir, language)
    # `skipped` counts every file left as it was, the ignored ones of earlier
    # scans included; here those belong with the ignored.
    already_ignored = len(result.ignored_files) - result.ignored
    summary = {
        "new": result.discovered, "updated": result.updated,
        "ignored": len(result.ignored_files), "unchanged": result.skipped - already_ignored,
    }
    # The edited waiting files only go in when there is one: a key of its
    # own, and not one more parameter in the usual key, so that the old
    # events (without it) go on being translated.
    if result.waiting_updated:
        record_event(
            conn, "scan", "info", "log.scan.summary_waiting",
            {**summary, "waiting": result.waiting_updated}, language=language,
        )
    else:
        record_event(conn, "scan", "info", "log.scan.summary", summary, language=language)

    return result


# How many paths of one reason the log lists in each scan. A folder of
# program files can hold tens of thousands of them.
IGNORED_FILES_LISTED = 500


def _record_ignored_files(
    conn: sqlite3.Connection, result: ScanResult, source_dir: Path, language: str | None,
) -> None:
    """What the scan left out, in every run, new or not: one event with the
    count by reason and one per reason with the full paths (one per file
    would bury the log of a large folder). Google shortcuts get their own,
    because the fix is something the person has to do."""
    if not result.ignored_files:
        return
    by_reason: dict[str, list[str]] = {}
    for reason, relative_path in result.ignored_files:
        by_reason.setdefault(reason, []).append(relative_path)
    groups = sorted(by_reason.items(), key=lambda item: (-len(item[1]), item[0]))
    lang = language or DEFAULT_LANGUAGE
    detail = "; ".join(f"{translate(lang, 'ignored.reason.' + reason)}: {len(paths)}" for reason, paths in groups)
    record_event(
        conn, "scan", "warning", "log.scan.ignored_summary",
        {"total": len(result.ignored_files), "detail": detail}, language=language,
    )
    for reason, paths in groups:
        listed = sorted(paths)[:IGNORED_FILES_LISTED]
        record_event(
            conn, "scan", "info",
            "log.scan.ignored_files" if len(listed) == len(paths) else "log.scan.ignored_files_cut",
            {
                "reason": nested(f"ignored.reason.{reason}"), "count": len(paths), "shown": len(listed),
                "files": "\n".join(str(source_dir / path) for path in listed),
            },
            language=language,
        )
    google = result.ignored_by_reason.get("google_doc", 0)
    if google:
        record_event(conn, "scan", "warning", "log.scan.google_docs", {"count": google}, language=language)


def _scan_files(
    writer: BatchWriter, conn, config: ProjectConfig, source_dir: Path, files, known_hashes, known_paths,
    result: ScanResult, should_stop, language, on_progress,
) -> None:
    """The scan's loop. Every call that touches a file (`stat`, the
    hash) has a deadline, so a file Google Drive never answers costs that
    file, not the scan; writes go through `BatchWriter` (see `db.py`)."""
    bytes_done = 0
    consecutive_timeouts = 0

    for item in files:
        if should_stop is not None and should_stop():
            break
        # The walk's own size and time when the caller has them (see
        # `walk_source_stats`); a bare path is still asked for its `stat`.
        listed = item if isinstance(item, SourceFile) else None
        path = item.path if listed is not None else item

        if on_progress is not None:
            on_progress(result.total_found, bytes_done)

        result.total_found += 1

        relative_path = path.relative_to(source_dir).as_posix()
        name = path.name
        extension = path.suffix.lower()
        try:
            if listed is not None:
                size, mtime = listed.size, listed.mtime
            else:
                file_stat = call_with_deadline(path.stat, deadline=STAT_DEADLINE_SECONDS)
                size = file_stat.st_size
                mtime = file_stat.st_mtime
            existing_row = known_paths.get(relative_path)
            unchanged = (
                existing_row is not None
                and existing_row["size"] == size
                and existing_row["mtime"] == mtime
            )
            file_hash = None
            reason = None
            if not unchanged:
                # The decision comes before the hash: what cannot be indexed
                # is not read (nor downloaded from Drive, in the case of a
                # video).
                reason = _ignore_reason(path, name, config)
                if reason is None:
                    file_hash = call_with_deadline(
                        compute_hash, path, deadline=deadline_for_size(size),
                    )
        except CallTimedOut as timeout:
            # Left out of this scan, untouched in the inventory: the next
            # scan looks at it again. Several in a row with nothing in
            # between is the drive, not the file — stop instead of walking
            # the whole collection one deadline at a time.
            consecutive_timeouts += 1
            minutes = max(1, round(timeout.args[0] / 60))
            writer.add(lambda c, name=name, minutes=minutes: record_event(
                c, "scan", "warning", "log.scan.file_timed_out", {"name": name, "minutes": minutes},
                language=language, commit=False,
            ))
            if consecutive_timeouts >= MAX_CONSECUTIVE_TIMEOUTS:
                raise StepStalledError(
                    translate(language or DEFAULT_LANGUAGE, "log.pool_stalled", name=name)
                ) from None
            continue
        except OSError as error:
            # Read and refused (a cloud-only Drive placeholder with no
            # network, a file held by another program, one deleted midway):
            # the same handling as the file that did not answer. Nothing is
            # recorded about it, so the next scan checks it again; the
            # update plan does the same (`update_plan._PlanReader`).
            writer.add(lambda c, name=name, error=error: record_event(
                c, "scan", "warning", "log.scan.file_unreadable",
                {"name": name, "error": error.strerror or str(error)},
                language=language, commit=False,
            ))
            continue
        consecutive_timeouts = 0
        bytes_done += size

        if unchanged:
            result.skipped += 1
            if existing_row["status"] == SKIPPED:
                # A row written without a reason: its type was not on the
                # project's list.
                result.ignored_files.append((existing_row["error"] or "extension_not_selected", relative_path))
            writer.flush_if_due()
            continue

        if reason is not None and _is_indexed_row(existing_row) and name_decision(
            name, config.extensions
        ) is not None:
            # Already indexed by an earlier version and now refused by its
            # name alone: turning it into `skipped` here would leave orphan
            # pages and items. The update plan is what takes the file out of
            # the index: it asks for confirmation and invalidates; the scan
            # leaves it as it is.
            result.skipped += 1
            continue

        if reason is not None:
            _record_ignored_file(
                writer, relative_path, name, extension, size, mtime, reason,
                existing_row, known_paths, result, config, language,
            )
            continue

        _record_scanned_file(
            writer, config, source_dir, relative_path, name, extension, size, mtime, file_hash,
            existing_row, known_hashes, known_paths, result, language,
        )

    if on_progress is not None:
        on_progress(result.total_found, bytes_done)


def _is_indexed_row(row) -> bool:
    """The stored row is a document in the index (not ignored, not a copy).
    Rows the scan itself added to `known_paths` carry no status: they are
    ignored files or fresh inserts of this run."""
    try:
        return row is not None and row["status"] not in OUT_OF_INDEX
    except (KeyError, IndexError):
        return False


def _is_waiting_component(row) -> bool:
    """The stored row waits for a component (`file_status.is_waiting_component`).
    Rows the scan itself added to `known_paths` may carry no status."""
    try:
        return row is not None and is_waiting_component(row["status"], row["error"])
    except (KeyError, IndexError):
        return False


def _group_has_windows(conn: sqlite3.Connection, group_key: str) -> bool:
    return conn.execute("SELECT 1 FROM window WHERE group_key = ? LIMIT 1", (group_key,)).fetchone() is not None


def _holds_old_data(conn: sqlite3.Connection, relative_path: str) -> bool:
    """The index still holds what the file was: the update did not send it
    back to the queue (`discovered`), or it did but the file kept its pages
    (an interrupted update, `update_plan.stale_page_paths`). Read
    from the database now, not from the row read at the start: an earlier
    discard in this same scan may already have touched it. A document that
    failed (no pages) counts too: when the read succeeds, its pages shift
    the windows that come after."""
    row = conn.execute(
        "SELECT status, EXISTS (SELECT 1 FROM page WHERE page.file_id = file.id) AS has_pages"
        " FROM file WHERE relative_path = ?",
        (relative_path,),
    ).fetchone()
    if row is None or row["status"] in OUT_OF_INDEX:
        return False
    return row["status"] != DISCOVERED or bool(row["has_pages"])


def _release_copies_of_old_content(
    conn: sqlite3.Connection, old_hash: str | None, name: str, language,
) -> list[str]:
    """The copies (`duplicate`) of the content `name` had before it changed.

    The copy was never indexed: it leaned on the original. With the new
    content recorded, no document in the index holds the old one any more,
    and the copy would stay `duplicate` of something that left the index
    (the scan and the plan do not look again at an unchanged copy) while its
    bytes are still in the folder. Its row goes, as when the original is
    removed (`invalidation._apply`), and the next update sees it as a new
    document, with the usual invalidation of the group. Called after the
    new content is recorded, inside the same batch operation.

    Returns the released paths. The "next update" is the same run
    (`pipeline._scan_step`), which plans and scans again when the list is
    not empty."""
    if not old_hash:
        return []
    marks, values = in_params(OUT_OF_INDEX)
    still_held = conn.execute(
        f"SELECT 1 FROM file WHERE sha256 = ? AND status NOT IN ({marks}) LIMIT 1", (old_hash, *values)
    ).fetchone()
    if still_held is not None:
        return []
    copies = [
        row[0] for row in conn.execute(
            "SELECT relative_path FROM file WHERE status = ? AND sha256 = ? ORDER BY relative_path",
            (DUPLICATE, old_hash),
        )
    ]
    if not copies:
        return []
    conn.execute("DELETE FROM file WHERE status = ? AND sha256 = ?", (DUPLICATE, old_hash))
    record_event(
        conn, "scan", "info", "log.scan.duplicate_released",
        {"name": name, "count": len(copies), "files": ", ".join(copies), "files_list": copies},
        language=language, commit=False,
    )
    return copies


def _drop_derived_data(
    writer: BatchWriter, config: ProjectConfig, relative_path: str, name: str, size: int, language,
) -> None:
    """What the index holds of a document that just stopped being one (its
    content turned into a key, or into binary): the same discard as a
    changed document (`invalidation.discard_changed_file`: pages, search
    rows, the group's windows from it on and their `raw_items.jsonl` lines),
    then the converted intermediate.

    Run before the flip to `skipped` is queued, never inside a batch op: the
    discard commits in a transaction of its own, and the intermediate is
    unlinked only after that commit, as `invalidation.py` requires. Inside
    an op, the unlink would run before a commit that could still fail or be
    replayed, and the windows and their lines would stay behind, pointing
    at pages that are gone."""
    row = writer.conn.execute(
        "SELECT extension, needs_ocr FROM file WHERE relative_path = ?", (relative_path,)
    ).fetchone()
    if row is None:
        return
    if _holds_old_data(writer.conn, relative_path):
        writer.run_own_transaction(
            lambda c: discard_changed_file(c, config, relative_path, name, size, language)
        )
    artifact = converted_artifact_path(config.output_folder, relative_path, row["extension"], bool(row["needs_ocr"]))
    if artifact is not None:
        try:
            artifact.unlink(missing_ok=True)
        except OSError:
            pass


def _ignore_reason(path: Path, name: str, config: ProjectConfig) -> str | None:
    """Why the file must not enter the index, or `None`. By name first (no
    read at all); only a text-like candidate has its first bytes read, to
    look for a private key or for binary content in an unknown extension."""
    reason = name_decision(name, config.extensions)
    if reason is not None:
        return reason
    extension = path.suffix.lower()
    if not is_extension_allowed(extension, config.extensions):
        return REASON_NOT_SELECTED
    if not needs_head(name, config.extensions):
        return None
    try:
        head = call_with_deadline(read_head, path, deadline=STAT_DEADLINE_SECONDS)
    except OSError:
        return None  # the hash, right after, reports the read error as usual
    return index_decision(name, head, config.extensions)


def _record_ignored_file(
    writer: BatchWriter, relative_path: str, name: str, extension: str, size: int, mtime: float,
    reason: str, existing_row, known_paths, result: ScanResult, config: ProjectConfig, language=None,
) -> None:
    """The file stays in the inventory as `skipped`, the reason in
    `file.error`, with an empty hash: it was never read, so it has no
    content identity (and cannot be "a copy" of anything)."""
    extension_no_dot = extension.lstrip(".")
    if existing_row is None:
        writer.add(lambda c: _insert_file(
            c, relative_path, name, extension_no_dot, size, "", mtime, None, SKIPPED, reason,
        ))
    else:
        # A row that held a document (its content changed into a key, or
        # into binary) must not leave the old text behind: pages, full-text
        # rows, the group's windows and the intermediate on disk go before
        # the flip. In the normal flow the update plan already did this
        # before the scan; this is the net under a direct scan.
        if _is_indexed_row(existing_row):
            _drop_derived_data(writer, config, relative_path, name, size, language)

        def op(c) -> None:
            _update_file(
                c, relative_path, name, extension_no_dot, size, "", mtime, None, SKIPPED, reason,
            )

        writer.add(op)
    result.ignored += 1
    result.ignored_by_reason[reason] = result.ignored_by_reason.get(reason, 0) + 1
    result.ignored_files.append((reason, relative_path))
    known_paths[relative_path] = {
        "relative_path": relative_path, "size": size, "sha256": "", "mtime": mtime,
    }


def _record_scanned_file(
    writer: BatchWriter, config: ProjectConfig, source_dir: Path, relative_path: str, name: str,
    extension: str, size: int, mtime: float, file_hash: str, existing_row, known_hashes, known_paths,
    result: ScanResult, language,
) -> None:
    """Records one hashed file. (Same size and time under the same path
    never gets here: unchanged without reading the bytes — the rule
    `update_plan.detect_changes` already follows. Hashing every file on
    every scan would make a second scan of a large Google Drive folder
    reopen each file one by one, for hours, only to learn nothing had
    changed.)

    Every write is a `writer.add` op; `known_hashes`/`known_paths` are
    updated here, in memory, once, so a replayed batch cannot double them."""
    if existing_row is not None and existing_row["sha256"] == file_hash:
        result.skipped += 1
        # The one write on the unchanged path, and it is not about
        # correctness: `file.mtime` is what lets `update_plan` decide
        # a file is unchanged without reading its bytes. Without this
        # write only the insert and update branches below record it,
        # and a project created by 1.0.1 keeps `mtime` NULL forever
        # (the scan skips unchanged files and the plan is read-only):
        # every open of the Execution screen would hash the whole
        # collection again, pulling a Drive-synced collection down
        # byte by byte. The same applies to any single file whose
        # mtime Drive rewrote without changing the content: the
        # mismatch would be permanent. §8.1 promises that detection is
        # fast from the second time on; this is what delivers it.
        # `size` too: Google Drive can answer `st_size = 16384` right
        # after a file is written. A wrong size stored once would send
        # the file down this hashing path on every scan.
        if existing_row["mtime"] != mtime or existing_row["size"] != size:
            writer.add(lambda c: c.execute(
                "UPDATE file SET mtime = ?, size = ? WHERE relative_path = ?",
                (mtime, size, relative_path),
            ))
        return

    if existing_row is None and file_hash in known_hashes:
        # Same content already indexed under another path (copy/duplicate).
        # It enters the table with status = 'duplicate' instead of vanishing:
        # without this row, the progress bar's numerator (COUNT(*) FROM
        # file) never reaches the denominator (count of files in the
        # folder), and the bar stalls below 100%. `conversion.py` only
        # selects 'discovered' and `extraction.py` only selects
        # 'converted'/'extracted': neither picks up 'duplicate', which
        # stays out of processing, only visible in the inventory.
        extension_no_dot = extension.lstrip(".")
        writer.add(lambda c: _insert_file(
            c, relative_path, name, extension_no_dot, size, file_hash,
            mtime, None, DUPLICATE
        ))
        result.skipped += 1
        known_hashes.add(file_hash)
        known_paths[relative_path] = {
            "relative_path": relative_path, "size": size, "sha256": file_hash, "mtime": mtime,
        }
        return

    if _is_waiting_component(existing_row):
        # Edited while it waited for the component: only the bytes change
        # here; the file goes on waiting (`status`, `error`, `ocr_failed`).
        # If it became `discovered`, the conversion that obtains the
        # component in the same run would put its pages in the group
        # without the windows already made being discarded. That happens
        # when the automatic update before the scan did not run (folder
        # unreachable for an instant, Stop). The conversion sends it back
        # to the queue, if the group has no windows
        # (`requeue_ocr_failures`), or the update plan does, with the
        # component present, together with the windows.
        def waiting_op(c) -> None:
            c.execute(
                "UPDATE file SET size = ?, sha256 = ?, mtime = ? WHERE relative_path = ?",
                (size, file_hash, mtime, relative_path),
            )
            record_event(
                c, "scan", "warning", "log.scan.content_changed_waiting", {"name": name},
                language=language, commit=False,
            )

        writer.add(waiting_op)
        result.waiting_updated += 1
        known_hashes.add(file_hash)
        known_paths[relative_path] = {
            "relative_path": relative_path, "size": size, "sha256": file_hash, "mtime": mtime,
            "status": existing_row["status"], "error": existing_row["error"],
        }
        return

    status = DISCOVERED
    group_key = derive_group_key(relative_path, source_dir, config)
    extension_no_dot = extension.lstrip(".")

    if existing_row is None:
        def op(c) -> None:
            _insert_file(
                c, relative_path, name, extension_no_dot, size, file_hash,
                mtime, group_key, status
            )

        result.discovered += 1
    else:
        # A cheap first filter by the row read at the start of the scan:
        # only a document in the index (not ignored, not a copy) can have
        # old data.
        if _is_indexed_row(existing_row):
            # The net under the update: the document changed and the index
            # still has what it was (pages, search, the group's windows).
            # Normally the automatic update before the scan has already
            # discarded that; when it did not run or could not read the
            # file, the scan discards it here, by the same routine, before
            # sending it back to the queue. Without this the extraction
            # stops at UNIQUE(page.file_id, page.number), or the new pages
            # land under windows already classified. The query sees this
            # connection's writes not yet committed; the commit is only
            # paid for when there is something to discard (`_apply` opens
            # its own transaction). In the normal flow the document gets
            # here already `discovered` and with no pages, and nothing is
            # committed before.
            if _holds_old_data(writer.conn, relative_path):
                writer.run_own_transaction(
                    lambda c: discard_changed_file(c, config, relative_path, name, size, language)
                )
        elif group_key is not None and _group_has_windows(writer.conn, group_key):
            # An ignored file, or a copy, that now enters the group as a
            # document of its own. Its pages land in the middle of the
            # group; without this discard the windows after them, already
            # classified, would stay `done` over sheets that now belong to
            # other files.
            writer.run_own_transaction(
                lambda c: discard_entering_file(c, config, relative_path, name, size, mtime, language)
            )

        old_hash = existing_row["sha256"]

        def op(c) -> None:
            _update_file(
                c, relative_path, name, extension_no_dot, size, file_hash,
                mtime, group_key, status
            )
            record_event(
                c, "scan", "warning", "log.scan.content_changed", {"name": name},
                language=language, commit=False,
            )
            result.released_copies.update(_release_copies_of_old_content(c, old_hash, name, language))

        result.updated += 1

    # Committed within a second (`BatchWriter`), not only at the end:
    # the Execution screen's progress bar reads from a separate
    # connection and must see the new rows while the scan runs.
    writer.add(op)

    known_hashes.add(file_hash)
    known_paths[relative_path] = {
        "relative_path": relative_path, "size": size, "sha256": file_hash, "mtime": mtime,
    }
