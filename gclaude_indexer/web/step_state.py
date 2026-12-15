# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Step state with no language text at all.

This module returns *stable keys* (`"done"`, `"scan"`), never screen
text. The text comes from `i18n.py`, chosen in the template by the user's
language. This separation exists because the key has three consumers with
different requirements: the displayed text (translatable), the CSS class
(must be ASCII) and the comparison in `next_pending_step` (must not depend
on the language: with that coupling the "Run next step" button would
reprocess the first step whenever the text changed).

The step keys (`"scan"`, `"conversion"`, ...) are in English:
they are written to `run.step` by the pipeline modules
(`scanning.py`, `conversion.py`, ...), compared here, and displayed via the
i18n keys `step.<key>.title`/`step.<key>.count`. All three have to change
together, or the log and the step table stop matching.

The step *status* codes (`"done"`, `"pending"`, ...) could be seen as
enum-like tokens with zero user-visible effect, the reasoning
`parallelism.py` uses for its mode values, and kept in Portuguese. But
the status is not an isolated token, it is one link in a
chain built by string concatenation (`t('status.' + etapa.status)` in
`_steps.html`, `t('project.status.' + p.status_key)` in `projects.html`,
`.status-{{ etapa.status }}` for the CSS class) and compared by equality in
`_progress.html` and in `next_pending_step`. Translating only the i18n *keys* while
leaving these *values* in Portuguese silently breaks every `{% elif %}`
that compares against them — no error, just a badge or bar that never
matches. So the status codes are in English along with the
keys. `chave` (the step key, e.g. `"scan"`) is left
alone: it is a different pair.
"""

from __future__ import annotations

import sqlite3
import os
import threading
from collections import Counter
from typing import Callable

from ..conversion import ocr_retry_files
from ..file_status import (
    CONVERSION_SUCCEEDED, DISCOVERED, EXTRACTED, FAILED, SKIPPED, WINDOW_DONE, WINDOW_PENDING,
)
from ..paths import PROJECT_DB_NAME
from ..project import read_project

STATUSES: tuple[str, ...] = ("not_started", "pending", "running", "done")


# What a step still has to do, counted once for the step cards (`step_status`)
# and for the progress bar and time estimate (`background_runs._measure`), so
# the two never disagree.

def conversion_pending(conn, discovered: int | None = None) -> tuple[int, int]:
    """`(files, bytes)` the conversion still has to read: the files in
    `discovered` plus those whose OCR failed, which the next conversion sends
    back to the queue (`conversion.ocr_retry_files`). `discovered`: the count
    when the caller already has it (one pass over `file` in `step_status`);
    the bytes are then not read and come back as 0."""
    retry = ocr_retry_files(conn)
    if discovered is not None:
        return discovered + len(retry), 0
    files, size = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM file WHERE status = ?", (DISCOVERED,)
    ).fetchone()
    return files + len(retry), int(size) + sum(int(row["size"] or 0) for row in retry)


def window_counts(conn) -> tuple[int, int]:
    """`(windows, classified)`."""
    total = conn.execute("SELECT COUNT(*) FROM window").fetchone()[0]
    done = conn.execute("SELECT COUNT(*) FROM window WHERE status = ?", (WINDOW_DONE,)).fetchone()[0]
    return total, done


def groups_without_windows(conn) -> int:
    """Groups with an extracted file and pages that have no window yet —
    what "Create windows" still has to do. `total_windows > 0` alone would say
    "done" after an update brings a new group. Groups with no page
    are skipped, as `prepare_windows` skips them. The first query is cheap
    (two indexes) and almost always empty; pages are only looked at for
    the groups it returns."""
    candidates = [
        row[0] for row in conn.execute(
            "SELECT DISTINCT file.group_key FROM file"
            " WHERE file.group_key IS NOT NULL AND file.status = ?"
            " AND NOT EXISTS (SELECT 1 FROM window WHERE window.group_key = file.group_key)",
            (EXTRACTED,),
        )
    ]
    return sum(
        1 for group in candidates
        if conn.execute(
            "SELECT 1 FROM page JOIN file ON file.id = page.file_id WHERE file.group_key = ? LIMIT 1", (group,),
        ).fetchone()
    )


def classification_pending(conn) -> int:
    """Windows not classified yet: every window that is not `done`."""
    total, done = window_counts(conn)
    return total - done


def step_status(conn, is_running: Callable[[str], bool]) -> list[dict]:
    """Status of each step from the counts in the database.

    `is_running(key)` answers whether there is an active background task for
    the step — passed in from outside so this module does not depend on
    `background_runs`.
    """
    # `total_files` counts every row of the table, `status = 'duplicate'`
    # included — a deliberate decision: this count feeds
    # "N file(s)" of the "scan" step and has to match the denominator of the
    # progress bar (`_scan_totals` in `background_runs.py`, which
    # counts every file found in the source folder, copy or not). Later
    # steps don't inherit this "problem": `conversion` and `extraction`
    # filter by their own status ('discovered' and 'converted'/'extracted'),
    # which a duplicate never has — so a duplicate shows up in the scan
    # total but never inflates any count afterward.
    # One pass over `file` instead of five COUNTs: on a large
    # project on Google Drive each pass re-reads the table through the
    # drive (about 700 ms for the five, 94 ms for this one).
    by_status = dict(conn.execute("SELECT status, COUNT(*) FROM file GROUP BY status").fetchall())
    # The reasons of the ignored files, for the scan's card. A query of its
    # own: with `error` in the one above, the status index no longer covers
    # it and every poll reads the whole table (120 ms against 2).
    ignored_reasons: Counter[str] = Counter()
    if by_status.get(SKIPPED):
        for reason, count in conn.execute(
            "SELECT error, COUNT(*) FROM file WHERE status = ? GROUP BY error", (SKIPPED,)
        ):
            ignored_reasons[reason or "extension_not_selected"] += count
    total_files = sum(by_status.values())
    # Plus the files whose OCR failed: the next conversion sends
    # them back to the queue, so the step is not done while they wait.
    discovered, _bytes = conversion_pending(conn, by_status.get(DISCOVERED, 0))
    converted = sum(by_status.get(status, 0) for status in CONVERSION_SUCCEEDED)
    failed = by_status.get(FAILED, 0)
    extracted = by_status.get(EXTRACTED, 0)
    total_pages = conn.execute("SELECT COUNT(*) FROM page").fetchone()[0]
    # The full-text search is indexed at the end of the extraction
    # step; the step is not done while files wait for it. Otherwise a pause
    # during the indexing would leave the step "done" and "Run next step"
    # would move on, with the search never finished.
    fulltext_pending = max(0, extracted - conn.execute(
        "SELECT COUNT(*) FROM fulltext_file JOIN file ON file.id = fulltext_file.file_id"
        " WHERE file.status = ?", (EXTRACTED,),
    ).fetchone()[0])
    total_windows, windows_done = window_counts(conn)
    # Total minus done, as `classification_pending` (the progress bar).
    windows_pending = total_windows - windows_done

    def done_or(ready: bool, started: bool) -> str:
        if ready:
            return "done"
        return "pending" if started else "not_started"

    raw = [
        # `ignored` (files left out for being unindexable) only appears when
        # there are any, and picks the card's other text.
        ("scan", done_or(total_files > 0, total_files > 0),
         {"total": total_files, **({"ignored": by_status[SKIPPED]} if by_status.get(SKIPPED) else {})}),
        ("conversion", done_or(total_files > 0 and discovered == 0, total_files > 0),
         {"converted": converted, "failed": failed, "pending": discovered}),
        ("extraction",
         done_or(converted > 0 and converted == extracted and fulltext_pending == 0, converted > 0),
         {"pages": total_pages}),
        ("windows", done_or(total_windows > 0 and extracted > 0 and groups_without_windows(conn) == 0, total_windows > 0),
         {"windows": total_windows}),
        ("classification", done_or(total_windows > 0 and windows_pending == 0, total_windows > 0),
         {"done": windows_done, "pending": windows_pending}),
    ]

    # `chave`/`status`/`vars` are the wire-format dict keys read directly by
    # `_steps.html`/`_progress.html`/`next_pending_step` (`etapa.chave`, `etapa.status`).
    # `chave` stays in Portuguese (see the module
    # docstring); `status` is in English together with its values.
    steps = [
        {"chave": key, "status": "running" if is_running(key) else status, "vars": variables}
        for key, status, variables in raw
    ]
    steps[0]["ignored_reasons"] = sorted(ignored_reasons.items(), key=lambda item: (-item[1], item[0]))
    return steps


def next_pending_step(steps: list[dict]) -> str | None:
    """First step that has neither finished nor is in progress."""
    for step in steps:
        if step["status"] not in ("done", "running"):
            return step["chave"]
    return None


_status_cache: dict[str, tuple[tuple[int, int], tuple[str, dict[str, int]]]] = {}
_status_cache_lock = threading.Lock()


def _db_signature(output_folder: str) -> tuple[int, int] | None:
    try:
        info = os.stat(os.path.join(str(output_folder), PROJECT_DB_NAME))
    except OSError:
        return None
    return (info.st_size, info.st_mtime_ns)


def project_status(output_folder: str) -> tuple[str, dict[str, int]]:
    """Summary of one row for the Projects screen: key and variables.

    Kept per project while `project.db` is the same file (size and
    modification time). Opening every project's database
    on each visit is, on Google Drive, the whole wait; a project
    nobody touched since the last visit costs one `stat`."""
    signature = _db_signature(output_folder)
    key = str(output_folder)
    if signature is not None:
        with _status_cache_lock:
            cached = _status_cache.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1][0], dict(cached[1][1])
    result = _project_status(output_folder)
    # Taken again after the read: opening may upgrade the schema.
    signature = _db_signature(output_folder)
    if signature is not None and result[0] != "unavailable":
        with _status_cache_lock:
            _status_cache[key] = (signature, (result[0], dict(result[1])))
    return result


def last_known_status(output_folder: str) -> str | None:
    """The status the Projects screen last computed for this project, or
    `None`. For the side bar, which shows it on every screen: it
    never opens a database nor touches the disk; a project not seen yet on
    the Projects screen simply has no dot."""
    with _status_cache_lock:
        cached = _status_cache.get(str(output_folder))
    return cached[1][0] if cached else None


def _project_status(output_folder: str) -> tuple[str, dict[str, int]]:
    # Read-only: the Projects screen lists projects this machine may not
    # hold the lock of, and showing a status must never write to them.
    try:
        _config, conn = read_project(output_folder)
    except Exception:
        return "unavailable", {}

    def count(sql: str, params: tuple = ()) -> int:
        # A table a newer version added is missing from a database nobody
        # has opened for writing since: nothing there yet.
        try:
            return int(conn.execute(sql, params).fetchone()[0])
        except sqlite3.OperationalError:
            return 0

    try:
        total_items = count("SELECT COUNT(*) FROM item")
        windows_pending = count("SELECT COUNT(*) FROM window WHERE status = ?", (WINDOW_PENDING,))
        total_files = count("SELECT COUNT(*) FROM file")
    except sqlite3.Error:
        return "unavailable", {}
    finally:
        conn.close()

    if total_files == 0:
        return "not_started", {}
    if total_items > 0:
        return "imported", {"items": total_items}
    if windows_pending > 0:
        return "classification_pending", {"windows": windows_pending}
    return "in_progress", {}
