"""`raw_items.jsonl`: the classified items, one JSON object per line.

Classification appends to it (`classification.classify_windows`), the
import reads it whole on every run (`import_items`), and three places
rewrite it: the incremental update drops the items of discarded windows
(`invalidation`), the local engine drops the windows the Rules engine only
stood in for (`engine_local.requeue_fallback_windows`), and opening an old
project reads which windows were already answered (`windows_prep`).

The keys of a line are a recorded contract: projects on disk carry them,
and a key renamed on the way in makes every reader miss the old lines
without any error. They live here so no module spells them on its own.

Read line by line, never whole: on a large collection the file has
gigabytes.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

from .paths import RAW_ITEMS_FILE_NAME, RAW_ITEMS_PENDING_FILE_NAME, write_text_atomic

FILE_NAME = RAW_ITEMS_FILE_NAME

# Keys read back by something other than the import.
WINDOW = "window"
GROUP = "group"
# Written on the lines of a window the Rules engine classified because the
# model was down, so the next run gives it back to the model.
FALLBACK = "fallback"

# The `files` field: the item's file names joined by `", "`. A name with a
# comma in it reads back as two names.
_FILES_SEPARATOR = ", "


def path_in(output_folder: Path | str) -> Path:
    return Path(output_folder) / FILE_NAME


def files_field(files: Iterable[str]) -> str:
    """The `files` field as written; `files_from_field` reads it back."""
    return _FILES_SEPARATOR.join(files)


def files_from_field(value: object) -> list[str]:
    """The file names of a `files` field, stripped, empty ones dropped."""
    return [name.strip() for name in str(value).split(_FILES_SEPARATOR.strip()) if name.strip()]


def make_line(
    window: str,
    group: str,
    *,
    ref_start,
    ref_end,
    order_start,
    order_end,
    type,
    date,
    author,
    summary,
    has_table,
    has_image,
    engine,
    confidence,
    files: Iterable[str],
) -> dict:
    """One line, keys in the order they are written. The values go as
    given: normalizing them is the caller's job (`classification.
    item_to_dict`). Fields an engine adds (`FALLBACK`) come after these."""
    return {
        WINDOW: window,
        GROUP: group,
        "ref_start": ref_start,
        "ref_end": ref_end,
        "order_start": order_start,
        "order_end": order_end,
        "type": type,
        "date": date,
        "author": author,
        "summary": summary,
        "has_table": has_table,
        "has_image": has_image,
        "engine": engine,
        "confidence": confidence,
        "files": files_field(files),
    }


def open_for_append(path: Path) -> IO[str]:
    return open(path, "a", encoding="utf-8")


def append(file: IO[str], line: dict) -> None:
    """Writes one line. Non-ASCII text goes unescaped, U+2028 and U+0085
    included, which is why `iter_lines` splits on `\\n` only."""
    file.write(json.dumps(line, ensure_ascii=False) + "\n")


def iter_lines(path: Path) -> Iterator[tuple[int, str]]:
    """`(line number, text)` of each non-blank line, stripped, read one at a
    time. Numbers count the blank lines too, so they match an editor's.

    Lines end at `\\n` only (after the usual `\\r\\n` translation): never
    `str.splitlines()`, which also breaks on U+0085, U+2028 and U+2029, and
    `json.dumps(ensure_ascii=False)` leaves those unescaped inside strings.
    Text from HTML decoded as latin-1 carries U+0085, and each one would cut
    an item in two "corrupt" lines."""
    with open(path, encoding="utf-8") as file:
        for number, text in enumerate(file, start=1):
            text = text.strip()
            if text:
                yield number, text


def parse(text: str) -> dict | None:
    """The line as a dict, or `None` when it is not a JSON object."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


# The version a rewrite replaces is kept on this computer, outside the synced
# folder: the items are the costly part of a project (hours of a language
# model), they exist nowhere else, and a rewrite decided on a wrong reading
# of the collection (a Drive half synced) would otherwise be final.
BACKUP_FOLDER_NAME = "raw_items_backup"
BACKUPS_KEPT = 3
# Above this, a file that cannot be hard-linked is not copied: the copy
# would take longer than the step it protects.
BACKUP_COPY_LIMIT_BYTES = 256 * 1024 * 1024


def backup_folder(output_folder: Path | str) -> Path:
    from . import workdir

    return workdir.work_folder(output_folder) / BACKUP_FOLDER_NAME


def _keep_previous(path: Path) -> None:
    """Keeps the current file as a local backup before it is replaced, and
    only the newest `BACKUPS_KEPT`. A hard link when the disk allows it (no
    time, no space until the original is replaced), a copy otherwise. Never
    raises: a missing backup does not stop the rewrite."""
    try:
        folder = backup_folder(path.parent)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target = folder / f"raw_items-{stamp}.jsonl"
        try:
            os.link(path, target)
        except OSError:
            if path.stat().st_size > BACKUP_COPY_LIMIT_BYTES:
                return
            shutil.copy2(path, target)
        for old in sorted(folder.glob("raw_items-*.jsonl"), reverse=True)[BACKUPS_KEPT:]:
            old.unlink(missing_ok=True)
    except OSError:
        return


# --- a cleanup that could not be done ------------------------------------------
#
# The update prunes after its commit; with the file held (Google Drive), the
# lines of the discarded windows stay. Window keys are reused, so "drop window
# X later" is not enough: by then X may also have valid lines. What is noted
# is the keys *and* the size of the file then. The file only grows at the end,
# so the lines to drop are the ones that start before that size.

_FINGERPRINT_BYTES = 4096


def pending_prune_path(path: Path) -> Path:
    return path.with_name(RAW_ITEMS_PENDING_FILE_NAME)


def _fingerprint(path: Path, size: int) -> str | None:
    """Of the bytes that end at `size`, to recognize a file that only grew
    since (`None` when it is shorter than that)."""
    with open(path, "rb") as file:
        start = max(0, size - _FINGERPRINT_BYTES)
        file.seek(start)
        data = file.read(size - start)
    return hashlib.sha256(data).hexdigest() if len(data) == size - start else None


def _read_pending(path: Path) -> list[dict]:
    """The noted cleanups that still describe the file at `path`. One made
    before the file was rewritten or replaced is ignored."""
    try:
        noted = json.loads(pending_prune_path(path).read_text(encoding="utf-8"))["prunes"]
        return [
            {"size": int(entry["size"]), "windows": set(entry["windows"]), "groups": set(entry["groups"])}
            for entry in noted if _fingerprint(path, int(entry["size"])) == entry["fingerprint"]
        ]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def remember_failed_prune(path: Path, windows: set[str], groups: set[str]) -> None:
    """Notes what a cleanup could not remove, for the next one to finish.
    Never raises: the caller is already handling the failure."""
    try:
        entries = [*_read_pending(path), {"size": path.stat().st_size, "windows": windows, "groups": groups}]
        write_text_atomic(pending_prune_path(path), json.dumps({"prunes": [
            {
                "size": entry["size"], "fingerprint": _fingerprint(path, entry["size"]),
                "windows": sorted(entry["windows"]), "groups": sorted(entry["groups"]),
            }
            for entry in entries
        ]}, ensure_ascii=False))
    except OSError:
        pass


def finish_failed_prunes(path: Path) -> int:
    """Does now the cleanup an earlier update could not. Returns how many
    lines went. Raises like `prune` when the file is still held."""
    if not pending_prune_path(path).exists():
        return 0
    return prune(path, lambda line: False)


def prune(path: Path, is_stale: Callable[[dict], bool], *, temporary_suffix: str = ".tmp") -> int:
    """Drops the lines `is_stale` accepts. Returns how many were dropped.

    Only a line that parses as an object and that `is_stale` accepts goes:
    unparseable and blank lines stay, because the import already reports
    them and quietly deleting what cannot be read is not this function's
    call. The kept lines are copied byte for byte (`newline=""` on both
    sides), without their line endings rewritten.

    The new file is written beside the real one and renamed over it only
    once complete: a half-written file would lose the items of windows that
    are still valid, and those exist nowhere else. The version replaced is
    kept on this computer (`_keep_previous`). With nothing to drop the
    file is left as it was. On any failure the temporary file goes and the
    error is raised (`ValueError` includes `UnicodeDecodeError` from a
    corrupted file).

    Any cleanup left over from a failure (`remember_failed_prune`) is done in
    the same pass: a rewrite moves the lines its note points at."""
    if not path.exists():
        return 0
    pending = _read_pending(path)
    position = 0
    temporary = path.with_name(path.name + temporary_suffix)
    dropped = 0
    try:
        with open(path, "r", encoding="utf-8", newline="") as source, open(
            temporary, "w", encoding="utf-8", newline=""
        ) as target:
            for text in source:
                line = parse(text)
                left_over = pending and line is not None and any(
                    position < entry["size"]
                    and (line.get(WINDOW) in entry["windows"] or line.get(GROUP) in entry["groups"])
                    for entry in pending
                )
                if pending:
                    position += len(text.encode("utf-8"))
                if line is not None and (left_over or is_stale(line)):
                    dropped += 1
                else:
                    target.write(text)

        if dropped:
            _keep_previous(path)
            temporary.replace(path)
        else:
            temporary.unlink(missing_ok=True)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        pending_prune_path(path).unlink(missing_ok=True)
    except OSError:
        pass  # its fingerprint no longer matches the rewritten file
    return dropped
