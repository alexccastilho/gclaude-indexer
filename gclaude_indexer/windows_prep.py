# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Preparation of classification windows (section 5, step 5).

Each group has its pages (already extracted by the extraction step) sliced into
overlapping windows, one row per window in the `window` table. A window
that already exists (same `key`, computed from the group and the position)
is not created again — resumable without duplicating work.

Older versions also wrote the windows as `windows/*.txt` for a manual
Claude Code engine that no longer exists: nothing writes those files now,
and `cleanup_legacy_window_files` removes the ones an older version left
behind.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import ProjectConfig
from .events import record_event
from .file_status import EXTRACTED, WINDOW_DONE, WINDOW_PENDING
from . import raw_items
from .paths import natural_sort_key, resolve_within


@dataclass
class WindowsResult:
    created: int = 0
    existing: int = 0


def sanitize_group_name(name: str) -> str:
    """Normalize a group key into a safe filename prefix.

    Replaces sequences of non-word, non-hyphen characters with underscores,
    strips underscores from the ends, and falls back to "grupo" if the result
    is empty. Used to generate window file names and keys.
    """
    return re.sub(r"[^\w\-]+", "_", name).strip("_") or "grupo"


def window_base_names(conn) -> Callable[[str], str]:
    """The function that gives each group the base name of its window keys.

    Two different groups may sanitize to the same name ("A B" and "A.B"
    both give "A_B"), and the key of a window is unique in the project. So:

    - a group that already has windows keeps the base name they carry: the
      keys on record never change, in the table or in `raw_items.jsonl`;
    - a group with no windows whose name collides with another group's
      takes the name plus a short hash of its own group key;
    - any other group takes the plain name, as always.

    When neither of two colliding groups has windows yet, both take the
    hash: the answer does not depend on which one is prepared first.
    """
    groups_by_name: dict[str, set[str]] = {}
    for (group_key,) in conn.execute(
        "SELECT DISTINCT group_key FROM file WHERE group_key IS NOT NULL"
        " UNION SELECT DISTINCT group_key FROM window"
    ):
        groups_by_name.setdefault(sanitize_group_name(group_key), set()).add(group_key)

    def base_name(group_key: str) -> str:
        stored = conn.execute(
            "SELECT key FROM window WHERE group_key = ? ORDER BY id LIMIT 1", (group_key,)
        ).fetchone()
        if stored is not None and "::" in stored[0]:
            return stored[0].rpartition("::")[0]
        plain = sanitize_group_name(group_key)
        if groups_by_name.get(plain, set()) - {group_key}:
            digest = hashlib.sha256(group_key.encode("utf-8")).hexdigest()[:10]
            return f"{plain}-{digest}"
        return plain

    return base_name


def window_spans(page_count: int, window_size: int, overlap: int) -> list[tuple[int, int]]:
    """`(start, end)` of each window over a group of `page_count` pages.

    `start` is 0-based and `end` exclusive, so the block is `pages[start:end]`.
    Kept apart from `prepare_windows` so `update_plan.py` can
    predict the layout without duplicating the arithmetic: a plan that
    counts windows differently from the step that creates them is a plan
    that lies.

    The step has a floor of 1. An overlap greater than or equal to the
    window size would otherwise give a step of zero and loop forever;
    configuration validation should prevent it, but a pure function is
    where the guard costs nothing.
    """
    if page_count <= 0:
        return []

    step = max(1, window_size - overlap)
    spans: list[tuple[int, int]] = []
    start = 0
    while start < page_count:
        end = min(start + window_size, page_count)
        spans.append((start, end))
        if end == page_count:
            break
        start += step
    return spans


def window_key(base_name: str, start: int, end: int) -> str:
    """The window's identity in the `window` table: group plus position."""
    return f"{base_name}::{start + 1:06d}-{end:06d}"


def pages_for_group(conn, group_key: str, with_text: bool = True):
    """Pages of the group, in the order the windows and `RulesEngine` cite.

    Ordered by natural path and page number, not by `page.id`.
    The two coincide in a project built in one pass, because extraction
    writes group by group in that same order — but not after an update,
    where a re-extracted file's pages get the highest ids and would jump
    to the end of the group. Natural ordering is not expressible in SQL,
    so the final sort happens here, with the key `extraction` already uses.
    """
    # `with_text=False` for callers that only need where each page
    # is — the text is most of the table (hundreds of MB in a large collection).
    columns = (
        "page.*" if with_text
        else "page.id, page.file_id, page.number, page.reference"
    )
    rows = conn.execute(
        f"""
        SELECT {columns}, file.name AS file_name, file.relative_path AS file_relative_path
        FROM page
        JOIN file ON file.id = page.file_id
        WHERE file.group_key = ?
        """,
        (group_key,),
    ).fetchall()

    return sorted(
        rows,
        key=lambda row: (natural_sort_key(row["file_relative_path"]), row["number"]),
    )


def group_page_counts(conn, only_extracted_groups: bool = False) -> dict[str, int]:
    """How many pages each group has: the length of `pages_for_group`
    without reading a single page.

    The quality summary and the gap report want only this number.
    Getting it by loading every page with its text (`pages_for_group`) and
    sorting it is too slow: on over a hundred thousand pages in a
    Drive-synced database, the Execution screen would take over a minute to
    open, and the steps table, refreshed every two seconds, as long. The
    count reads `idx_page_file_id` only."""
    sql = """
        SELECT file.group_key, COUNT(*)
        FROM page
        JOIN file ON file.id = page.file_id
        WHERE file.group_key IS NOT NULL
    """
    params: tuple[str, ...] = ()
    if only_extracted_groups:
        sql += """
          AND file.group_key IN (
              SELECT DISTINCT group_key FROM file
              WHERE group_key IS NOT NULL AND status = ?
          )
        """
        params = (EXTRACTED,)
    sql += " GROUP BY file.group_key"
    return {group: count for group, count in conn.execute(sql, params)}


def group_page_positions(conn, with_text: bool = True) -> dict[str, list]:
    """Every group's pages in group order — index 0 is position 1.

    The one definition of "position in the group" that `item.start_order`
    uses, shared by the import range check, the index's physical-page map,
    the gap report and the quality coverage. The number inside
    `page.reference` cannot stand in for it: in a "biblioteca" collection
    it restarts at 1 in every file.
    """
    groups = [
        row["group_key"]
        for row in conn.execute("SELECT DISTINCT group_key FROM file WHERE group_key IS NOT NULL")
    ]
    return {group: pages_for_group(conn, group, with_text=with_text) for group in groups}


def prepare_windows(
    conn, config: ProjectConfig, *, should_stop: Callable[[], bool] | None = None, language: str | None = None
) -> WindowsResult:
    group_keys = [
        row["group_key"]
        for row in conn.execute(
            "SELECT DISTINCT group_key FROM file WHERE group_key IS NOT NULL AND status = ?", (EXTRACTED,)
        ).fetchall()
    ]

    window_size = config.pages_per_window
    result = WindowsResult()
    base_name_of = window_base_names(conn)

    for group_key in group_keys:
        if should_stop is not None and should_stop():
            break

        # Only where each page is, never its text: no engine reads a window
        # from a file any more.
        pages = pages_for_group(conn, group_key, with_text=False)
        page_count = len(pages)
        if page_count == 0:
            continue

        base_name = base_name_of(group_key)
        new_rows: list[tuple] = []
        # One query per group, not one per window.
        existing_keys = {
            row[0] for row in conn.execute("SELECT key FROM window WHERE group_key = ?", (group_key,))
        }

        for start, end in window_spans(page_count, window_size, config.overlap):
            page_block = pages[start:end]
            start_ref = page_block[0]["reference"]
            end_ref = page_block[-1]["reference"]
            key = window_key(base_name, start, end)

            if key in existing_keys:
                result.existing += 1
            else:
                new_rows.append((key, group_key, start_ref, end_ref))
                result.created += 1

        # One commit per group, not per window.
        if new_rows:
            conn.executemany(
                """
                INSERT INTO window (key, group_key, start_ref, end_ref, status)
                VALUES (?, ?, ?, ?, ?)
                """,
                [(*row, WINDOW_PENDING) for row in new_rows],
            )
            conn.commit()

    record_event(
        conn,
        "windows",
        "info",
        "log.windows.summary",
        {"created": result.created, "existing": result.existing},
        language=language,
    )

    return result


# Exactly the name an older version gave a window file (`<group>_j<start>-<end>.txt`,
# see `invalidation._window_file_name`). Nothing else in `windows/` is ours.
LEGACY_WINDOW_FILE = re.compile(r".+_j\d{4,}-\d{4,}\.txt")


def cleanup_legacy_window_files(output_folder: Path | str, should_stop: Callable[[], bool] | None = None) -> int:
    """Removes the `windows/*.txt` left by the manual Claude Code engine
    (which no longer exists) and the folder itself when that leaves it empty.

    Only names in the exact pattern are touched, each one resolved inside
    `windows/` (a name that escapes it, or a link out, is left alone), and
    the folder is only removed if empty: anything the user put there stays.
    Runs inside "Import and generate reports" (background, with Stop), never
    when a project is opened: in a Drive-synced folder this can be thousands
    of deletions. Returns how many files were removed.
    """
    windows_dir = Path(output_folder) / "windows"
    try:
        names = [entry.name for entry in os.scandir(windows_dir) if entry.is_file(follow_symlinks=False)]
    except OSError:
        return 0
    removed = 0
    for name in names:
        if should_stop is not None and should_stop():
            return removed
        if not LEGACY_WINDOW_FILE.fullmatch(name):
            continue
        try:
            target = resolve_within(windows_dir, name)
            if target.parent != windows_dir.resolve():
                continue
            target.unlink()
            removed += 1
        except (ValueError, OSError):
            continue
    try:
        windows_dir.rmdir()  # fails by itself unless empty
    except OSError:
        pass
    return removed


def mark_answered_windows(conn, output_folder: Path | str) -> int:
    """Marks as `done` the pending windows that already have a line in
    `raw_items.jsonl`: what the manual Claude Code engine answered before it
    was removed. Used once, when a project saved with that engine is
    opened, so the automatic classification does not redo them. Returns how
    many windows were marked."""
    answered: set[str] = set()
    try:
        for _, text in raw_items.iter_lines(raw_items.path_in(output_folder)):
            data = raw_items.parse(text)
            key = data.get(raw_items.WINDOW) if data is not None else None
            if isinstance(key, str) and key:
                answered.add(key)
    except (OSError, UnicodeDecodeError):
        return 0
    if not answered:
        return 0
    marked = 0
    keys = sorted(answered)
    # In slices: SQLite limits the number of variables in one statement.
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        placeholders = ", ".join("?" for _ in chunk)
        cursor = conn.execute(
            f"UPDATE window SET status = ? WHERE status = ? AND key IN ({placeholders})",
            (WINDOW_DONE, WINDOW_PENDING, *chunk),
        )
        marked += cursor.rowcount
    conn.commit()
    return marked
