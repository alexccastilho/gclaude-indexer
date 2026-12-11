# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

r"""The project list follows Google Drive with no configuration.

The projects are on Drive and sync. The list of them (`catalog.py`) is kept
on each machine. The shared catalog solves that for whoever configures it on
both computers, and almost nobody does: a project would show up on one
computer and not on the other. Worse, the list stores the absolute path, and
Drive changes its path by itself (another drive letter, or "My Drive" starts
being mirrored in `C:\Users\...\Meu Drive (account)` and only
`Meu Drive.lnk` is left on the drive): the entry would then point at a place
that does not exist.

This module does two things, both without asking anything:

1. **A list inside each "My Drive".** `<My Drive>/.gclaude-indexer/
   projects.json` holds the projects of that account, with the path relative
   to "My Drive" (the same on every computer). Each machine publishes there
   the projects it has and adopts the ones it does not know yet. The local
   list is still the one the rest of the program reads, and the id is still
   per machine.

2. **Finding again the folder whose path changed.** An entry whose folder no
   longer exists is looked for, by the end of its path, inside the "My Drive"
   folders of now. Only a single candidate counts, with a `project.db`, with
   the same project name, and that is not another project of the list. Any
   doubt is left to the "Locate" screen.

**In doubt, the project shows.** Nothing leaves the list for being absent
from the Drive file (it may have gone back to an old version in a sync
conflict): only what has a deletion mark leaves, written when someone deletes
the project. The mark has no date, because the clocks of two machines cannot
be compared: registering the project again is what erases it. An unreadable
file is never overwritten, and no project folder is ever deleted from here.

The file, which once published is a contract between versions:

    {"version": 1,
     "projects": [{"name": ..., "created_at": ..., "folder": "<relative>"}],
     "removed":  ["<relative>", ...],
     "moved":    [{"from": "<relative>", "to": "<relative>"}, ...]}

`moved` is a folder that changed place inside the same "My Drive" (the
program moved it, or the user pointed at it in "Locate"): the other computer
fixes its own entry, with the same id, instead of ending up with a broken one
and a new one. Keys this version does not know are written back as they came.
"""

from __future__ import annotations

import os
import posixpath
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import catalog, json_store, paths
from .project import describe_project

CATALOG_FOLDER_NAME = ".gclaude-indexer"
CATALOG_FILE_NAME = "projects.json"
FORMAT_VERSION = 1
_KNOWN_KEYS = ("version", "projects", "removed", "moved")

# `off` turns everything off: no drive is searched, nothing is read or
# written outside the local folder. The test suite runs this way (the root
# `conftest.py`).
SWITCH_ENV = "GCLAUDE_INDEXER_DRIVE_CATALOG"

# One synchronization at a time in the process: two tabs opening the
# Projects screen would read-modify-write the same list. The routes that
# register or delete a project hold the same lock (`exclusive`).
_LOCK = threading.RLock()
# How long a screen waits for another synchronization before going on
# without it.
_LOCK_WAIT_SECONDS = 3.0
_state = threading.local()

_DETECTION_SECONDS = 120.0
# With no "My Drive" at all: Drive may still be starting.
_EMPTY_DETECTION_SECONDS = 10.0
# A project whose folder is gone makes the "My Drive" folders be looked for
# again, without waiting the two minutes; the screen's polls come in bursts.
_FORCED_DETECTION_SECONDS = 5.0
_last_forced_detection = float("-inf")
_detected: tuple[float, list[Path]] | None = None
# Target of each `Meu Drive.lnk`: each read is a PowerShell run. Valid for
# as long as the detection is.
_lnk_targets: dict[str, str] = {}

# Fixed drives only: the Google Drive for desktop one is fixed (check with
# `Win32_LogicalDisk`, `DriveType` 3). USB sticks, network drives and CDs
# are left out: a `Meu Drive.lnk` planted there would point the program
# wherever the owner of the stick wanted, and a network drive that is down
# hangs the screen.
_DRIVE_FIXED = 3

# Projects the user registered here whose deletion mark on Drive still has
# to go. Kept in a file: the write to Drive may fail now and the program be
# closed before the next attempt.
_PENDING_FILE_NAME = "drive_catalog_pending.json"

_UNREADABLE = object()

# The interface (`web/state.py`) is what knows whether a project is open or
# has a step running, and how to release what the server holds through the
# old path.
_in_use_check = None
_before_relink = None


def enabled() -> bool:
    return os.environ.get(SWITCH_ENV, "").strip().lower() != "off"


def set_in_use_check(check) -> None:
    global _in_use_check
    _in_use_check = check


def set_before_relink(hook) -> None:
    """`hook(output_folder) -> bool`: releases the reader, the lock and the
    caches of the old path; `False` if it cannot be done now (a step
    running)."""
    global _before_relink
    _before_relink = hook


def _in_use(entry: catalog.CatalogEntry) -> bool:
    if _in_use_check is None:
        return False
    try:
        return bool(_in_use_check(entry.output_folder))
    except Exception:  # noqa: BLE001 - in doubt it is in use: nothing leaves the list
        return True


def _may_relink(entry: catalog.CatalogEntry) -> bool:
    if _before_relink is None:
        return not _in_use(entry)
    try:
        return bool(_before_relink(entry.output_folder))
    except Exception:  # noqa: BLE001 - in doubt, it is left to the "Locate" screen
        return False


@contextmanager
def exclusive():
    """For whoever registers or deletes a project: another tab's
    synchronization does not get in the middle (between writing the local
    list and fixing the Drive one)."""
    with _LOCK:
        yield


# --- where the "My Drive" folders are -----------------------------------------


def _logical_drives() -> list[str]:
    listdrives = getattr(os, "listdrives", None)  # since Python 3.12
    if listdrives is not None:
        try:
            return list(listdrives())
        except OSError:
            return []
    import string

    return [f"{letter}:\\" for letter in string.ascii_uppercase if os.path.exists(f"{letter}:\\")]


def _drive_type(root: str) -> int:
    if os.name != "nt":
        return _DRIVE_FIXED
    try:
        import ctypes

        return int(ctypes.windll.kernel32.GetDriveTypeW(str(root)))
    except Exception:  # noqa: BLE001 - no answer from Windows, the drive is left out
        return 0


def _drive_roots() -> list[Path]:
    if os.name != "nt":
        return []
    return [Path(drive) for drive in _logical_drives() if _drive_type(drive) == _DRIVE_FIXED]


_LOCAL_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")


def _acceptable_target(target: str) -> bool:
    r"""The target of a `Meu Drive.lnk` is only good if it is an ordinary
    folder on a fixed disk. Checked by the text, before touching the path:
    asking Windows about `\\server\folder` already opens the network
    connection."""
    if not _LOCAL_ABSOLUTE.match(target):
        return False  # network (UNC) or relative path
    path = Path(os.path.normpath(target))  # `C:\folder\..` is the root
    if len(path.parts) < 2:
        return False  # the root of a drive is nobody's "My Drive"
    return _drive_type(path.anchor) == _DRIVE_FIXED


def _lnk_target(lnk: Path) -> str | None:
    key = str(lnk)
    if key not in _lnk_targets:
        target = paths._shortcut_target(lnk)
        if not target:
            # No answer (Drive still starting): the failure is not kept, or
            # "My Drive" would stay invisible until the program is reopened.
            return None
        _lnk_targets[key] = target
    return _lnk_targets[key]


def _my_drive_in(root: Path) -> Path | None:
    """The "My Drive" of a drive: the folder, or the target of the shortcut
    Drive leaves in its place when it mirrors the account in a local folder."""
    for name in paths._MY_DRIVE_NAMES:
        try:
            direct = root / name
            if direct.is_dir():
                return direct
            lnk = root / f"{name}.lnk"
            if lnk.exists():
                target = _lnk_target(lnk)
                if target and _acceptable_target(target) and Path(target).is_dir():
                    return Path(target)
        except OSError:
            continue
    return None


def _detect_my_drive_folders() -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for root in _drive_roots():
        folder = _my_drive_in(root)
        if folder is None:
            continue
        key = paths.folder_key(folder)
        if key not in seen:
            seen.add(key)
            found.append(folder)
    return found


def my_drive_folders() -> list[Path]:
    """The "My Drive" folders of this machine, one per account. Kept for a
    short time: the Projects screen asks every time it opens."""
    global _detected
    now = time.monotonic()
    if _detected is not None:
        when, folders = _detected
        if now - when < (_DETECTION_SECONDS if folders else _EMPTY_DETECTION_SECONDS):
            return list(folders)
    # The shortcut may have changed target (another account, another
    # mirrored folder): what was known about it expires together.
    _lnk_targets.clear()
    folders = _detect_my_drive_folders()
    _detected = (now, folders)
    return list(folders)


def forget_detected_folders() -> None:
    global _detected, _last_forced_detection
    _detected = None
    _last_forced_detection = float("-inf")
    _lnk_targets.clear()


# --- the file on Drive ----------------------------------------------------------


def _catalog_file(root: Path) -> Path:
    return Path(root) / CATALOG_FOLDER_NAME / CATALOG_FILE_NAME


def _fold(relative: str) -> str:
    """The comparison key of a relative path, the way Windows compares:
    lower case, not `casefold` (`Straße` and `STRASSE` are different
    folders, see `paths.folder_key`), and with no `//` or `.` in the middle.
    Empty for what does not point at a folder inside "My Drive"."""
    text = posixpath.normpath(str(relative).replace("\\", "/")).strip("/")
    return "" if text in ("", ".") else text.lower()


def _relative(folder, root: Path) -> str | None:
    """`folder` relative to the "My Drive" `root`, with `/`, or `None` if it
    is not inside it. The comparison is by the folder key (case-insensitive);
    the text returned keeps the spelling of the disk. `normcase` does not
    change the length, so the cut holds for both."""
    folder_key, root_key = paths.folder_key(folder), paths.folder_key(root)
    prefix = root_key.rstrip("\\/") + os.sep
    if not folder_key.startswith(prefix):
        return None
    try:
        spelled = str(Path(os.path.abspath(str(folder))).resolve(strict=False))
    except (OSError, RuntimeError):
        spelled = os.path.abspath(str(folder))
    if len(spelled) != len(folder_key):
        spelled = folder_key
    return spelled[len(prefix):].replace("\\", "/").strip("/") or None


def _read(root: Path):
    """The Drive list. Empty if the file does not exist; `_UNREADABLE` if it
    exists and is not what we wrote (half downloaded, in conflict, from a
    future version, from another program): nobody touches that one."""
    return _read_file(_catalog_file(root))


def _read_file(path: Path):
    try:
        exists = path.exists()
    except OSError:
        return _UNREADABLE
    if not exists:
        return {"projects": [], "removed": [], "moved": [], "extra": {}}
    raw = json_store.read_json(path, _UNREADABLE)
    if not isinstance(raw, dict):
        return _UNREADABLE
    version = raw.get("version")
    # `type(...) is int`: `True` is an `int` too in Python.
    if type(version) is not int or not 1 <= version <= FORMAT_VERSION:
        return _UNREADABLE
    projects, removed, moved = raw.get("projects", []), raw.get("removed", []), raw.get("moved", [])
    if not isinstance(projects, list) or not isinstance(removed, list) or not isinstance(moved, list):
        return _UNREADABLE
    return {
        "projects": [
            p for p in projects
            if isinstance(p, dict) and isinstance(p.get("folder"), str) and _fold(p["folder"])
        ],
        "removed": [r for r in removed if isinstance(r, str) and _fold(r)],
        "moved": [
            m for m in moved
            if isinstance(m, dict) and isinstance(m.get("from"), str) and isinstance(m.get("to"), str)
            and _fold(m["from"]) and _fold(m["to"]) and _fold(m["from"]) != _fold(m["to"])
        ],
        "extra": {key: value for key, value in raw.items() if key not in _KNOWN_KEYS},
    }


def _write(root: Path, document: dict) -> bool:
    path = _catalog_file(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        json_store.write_json(path, {
            **document.get("extra", {}),
            "version": FORMAT_VERSION,
            "projects": document["projects"],
            "removed": document["removed"],
            "moved": document.get("moved", []),
        })
    except OSError:
        # Drive out of space, read-only or still mounting: the local list
        # still holds, and the next opening tries again.
        return False
    return True


# When two computers write the list before the Drive has synced, the Drive
# client keeps both: one stays `projects.json`, the other becomes
# `projects (1).json`. If nothing read that copy, whatever only it held (a
# project created on the other computer, a deletion made there) would be
# lost.
_CONFLICT_COPY = re.compile(r"^projects \(\d+\)\.json$", re.IGNORECASE)


def _conflict_copies(root: Path) -> list[Path]:
    folder = Path(root) / CATALOG_FOLDER_NAME
    try:
        return sorted(p for p in folder.iterdir() if _CONFLICT_COPY.match(p.name) and p.is_file())
    except OSError:
        return []


_STALE_COPY_SECONDS = 7 * 24 * 3600


def _much_older(copy: Path, root: Path) -> bool:
    try:
        return _catalog_file(root).stat().st_mtime - copy.stat().st_mtime > _STALE_COPY_SECONDS
    except OSError:
        return False  # no main file to compare with: the copy is all there is


def _merge_conflict_copies(root: Path, document: dict) -> list[Path]:
    """Folds every readable conflict copy into `document` and returns the
    copies that were folded in, for the caller to delete once the merged
    list is on disk. A deletion wins over a listing: the `removed` marks of
    both sides are kept, and a project marked removed is not listed again.
    A copy that cannot be read is left where it is."""
    merged = []
    for copy in _conflict_copies(root):
        other = _read_file(copy)
        if other is _UNREADABLE:
            continue
        marks = {_fold(r) for r in document["removed"]}
        # A copy from long before the list as it is now (older versions
        # never read them, so one can be months old) says nothing
        # about a project created in the same folder since: its deletion
        # marks do not beat what the list has. In doubt, the project shows.
        current = {_fold(p["folder"]) for p in document["projects"]} if _much_older(copy, root) else set()
        for relative in other["removed"]:
            if _fold(relative) not in marks and _fold(relative) not in current:
                document["removed"].append(relative)
                marks.add(_fold(relative))
        document["projects"] = [p for p in document["projects"] if _fold(p["folder"]) not in marks]
        listed = {_fold(p["folder"]) for p in document["projects"]}
        for project in other["projects"]:
            key = _fold(project["folder"])
            if key not in listed and key not in marks:
                document["projects"].append(project)
                listed.add(key)
        routes = {_fold(m["from"]) for m in document["moved"]}
        for move in other["moved"]:
            if _fold(move["from"]) not in routes:
                document["moved"].append(move)
                routes.add(_fold(move["from"]))
        merged.append(copy)
    return merged


def _has_project(folder) -> bool:
    """There is a `project.db` with content: Drive creates the file empty
    before downloading it."""
    try:
        path = Path(folder) / paths.PROJECT_DB_NAME
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _recorded_folder(folder) -> str | None:
    """The output path stored inside `project.db`, read-only."""
    try:
        conn = sqlite3.connect(
            paths.sqlite_readonly_uri(Path(folder) / paths.PROJECT_DB_NAME), uri=True, timeout=10,
        )
    except sqlite3.Error:
        return None
    try:
        row = conn.execute("SELECT output_folder FROM project ORDER BY id LIMIT 1").fetchone()
        return str(row[0]) if row and row[0] else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _resolved_entries() -> list[catalog.CatalogEntry]:
    from dataclasses import replace

    folder = catalog.catalog_folder()
    return [replace(e, output_folder=e.resolved_output_folder(folder)) for e in catalog.list_projects()]


def _valid_date(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return value.strip()


# --- what the user registered here that still has a mark on Drive --------------


def _pending_file() -> Path:
    return paths.machine_local_folder() / _PENDING_FILE_NAME


def _pending() -> list[str]:
    raw = json_store.read_json(_pending_file(), [])
    return [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []


def _set_pending(folders: list[str]) -> None:
    try:
        json_store.write_json(_pending_file(), folders)
    except OSError:
        pass


def _add_pending(output_folder) -> None:
    key = paths.folder_key(output_folder)
    folders = _pending()
    if key not in {paths.folder_key(f) for f in folders}:
        _set_pending(folders + [str(output_folder)])


def _drop_pending(keys: set[str]) -> None:
    if not keys:
        return
    folders = _pending()
    kept = [f for f in folders if paths.folder_key(f) not in keys]
    if len(kept) != len(folders):
        _set_pending(kept)


# --- publish and adopt ----------------------------------------------------------


def _moved_target(document: dict, relative: str) -> str | None:
    """Where the folder `relative` went, following the move records."""
    route = {_fold(m["from"]): m["to"] for m in document["moved"]}
    current, target = _fold(relative), None
    for _step in range(len(route) + 1):
        if current not in route:
            break
        target = route[current]
        current = _fold(target)
    return target


def _deferred() -> set[str]:
    """Folders a project of the list will be taken to as soon as possible
    (a step is running now): reserved, so they do not come in as another
    project in the meantime."""
    if not hasattr(_state, "deferred"):
        _state.deferred = set()
    return _state.deferred


def _publish_and_adopt(root: Path, amend=None) -> bool:
    """One pass over a "My Drive". Returns whether the local list changed.

    `amend(document) -> bool`: what the caller wants to change in the Drive
    list, applied over what this pass read and written together, in a
    single write."""
    # From here inwards, whoever fixes a path (`adopt_new_path`) does not
    # touch the Drive list again: this pass writes what it read.
    _state.depth = getattr(_state, "depth", 0) + 1
    try:
        return _publish_and_adopt_unguarded(root, amend)
    finally:
        _state.depth -= 1


def _publish_and_adopt_unguarded(root: Path, amend) -> bool:
    from . import relocation

    document = _read(root)
    if document is _UNREADABLE:
        return False

    local_changed = False
    merged_copies = _merge_conflict_copies(root, document)
    drive_changed = bool(merged_copies)
    drive_changed = (bool(amend(document)) if amend is not None else False) or drive_changed

    # 0. What the user registered here counts for more than the deletion
    #    mark and the move record: both go. If the write fails, the pending
    #    entry stays and the project does not leave the list because of the
    #    mark.
    kept_here: dict[str, str] = {}  # folded relative path -> folder key
    for folder in _pending():
        relative = _relative(folder, root)
        if relative is not None:
            kept_here[_fold(relative)] = paths.folder_key(folder)
    if kept_here:
        removed_before, moved_before = len(document["removed"]), len(document["moved"])
        document["removed"] = [r for r in document["removed"] if _fold(r) not in kept_here]
        document["moved"] = [m for m in document["moved"] if _fold(m["from"]) not in kept_here]
        if (len(document["removed"]), len(document["moved"])) != (removed_before, moved_before):
            drive_changed = True

    removed = {_fold(r) for r in document["removed"]}
    entries = _resolved_entries()
    known = {paths.folder_key(e.output_folder) for e in entries}

    # 1. A folder that changed place inside this "My Drive" on another
    #    computer: the entry here follows it, with the same id.
    for entry in entries:
        relative = _relative(entry.output_folder, root)
        if relative is None or _has_project(entry.output_folder):
            continue
        target = _moved_target(document, relative)
        if target is None or _fold(target) in removed:
            continue
        try:
            folder = paths.resolve_within(root, target)
        except (ValueError, OSError):
            continue
        key = paths.folder_key(folder)
        if key == paths.folder_key(root) or key in known or describe_project(folder) is None:
            continue
        if (
            relocation.in_flight(entry.output_folder) or relocation.pending_for(entry.output_folder)
            or not _may_relink(entry)
        ):
            _deferred().add(key)
            continue
        relocation.adopt_new_path(entry.output_folder, folder)
        known.add(paths.folder_key(folder))
        local_changed = True

    # 2. What another computer deleted leaves the list here. Never the folder.
    removed_here = False
    leaving = []
    for entry in _resolved_entries() if local_changed else entries:
        relative = _relative(entry.output_folder, root)
        if relative is None or _in_use(entry):
            continue
        gone = _fold(relative) in removed
        if not gone and not _has_project(entry.output_folder):
            # Moved on another computer and deleted there afterwards: the mark
            # is on the new folder, and the entry here still points at the
            # old one.
            target = _moved_target(document, relative)
            gone = target is not None and _fold(target) in removed
        if gone:
            leaving.append(paths.folder_key(entry.output_folder))
    for key in leaving:
        # By the folder, read again each time: with the shared catalog,
        # taking one entry out can renumber the others.
        for entry in _resolved_entries():
            if paths.folder_key(entry.output_folder) == key:
                catalog.remove_project(entry.id)
                removed_here = True
                break
    local_changed = local_changed or removed_here
    if local_changed:
        entries = _resolved_entries()
    known = {paths.folder_key(e.output_folder) for e in entries}

    # 3. What Drive lists and this machine does not know comes in, if the
    #    folder has arrived whole. While Drive has not finished downloading,
    #    nothing shows.
    root_key = paths.folder_key(root)
    for project in document["projects"]:
        if _fold(project["folder"]) in removed:
            continue
        try:
            folder = paths.resolve_within(root, project["folder"])
        except (ValueError, OSError):
            continue  # a path that leaves "My Drive": not ours
        key = paths.folder_key(folder)
        if key == root_key or key in known or key in _deferred() or not _has_project(folder):
            continue
        if relocation.in_flight(folder) or relocation.pending_for(folder):
            continue  # the program is bringing a project of the list here
        summary = describe_project(folder)
        if summary is None:
            continue  # the database does not open yet: half downloaded
        name = project.get("name")
        if not isinstance(name, str) or not name.strip():
            name = summary.name or folder.name
        catalog.register_project(name, str(folder), created_at=_valid_date(project.get("created_at")))
        known.add(key)
        local_changed = True

    # 4. What this machine has in this "My Drive" and the file does not list.
    listed = {_fold(p["folder"]) for p in document["projects"]}
    for entry in entries:
        relative = _relative(entry.output_folder, root)
        if relative is None or _fold(relative) in removed or not _has_project(entry.output_folder):
            continue
        key = _fold(relative)
        stale = [m for m in document["moved"] if _fold(m["from"]) == key]
        if stale:
            # There is a project again in the folder another one left.
            document["moved"] = [m for m in document["moved"] if _fold(m["from"]) != key]
            drive_changed = True
        if key in listed:
            continue
        published = {"name": entry.name, "created_at": entry.created_at, "folder": relative}
        if entry.uuid:
            published["uuid"] = entry.uuid  # optional: older versions ignore it
        document["projects"].append(published)
        listed.add(key)
        drive_changed = True

    if not drive_changed or _write(root, document):
        _drop_pending(set(kept_here.values()))
        for copy in merged_copies:
            # Only now: the merged list is on disk. A copy that cannot be
            # deleted is merged again next time, which changes nothing.
            try:
                copy.unlink()
            except OSError:
                pass
    return local_changed


# --- the folder changed path ----------------------------------------------------


_MIRRORED = re.compile(
    r"^(?:%s) \(.+\)$" % "|".join(re.escape(name) for name in paths._MY_DRIVE_NAMES), re.IGNORECASE,
)


def _tail_inside_my_drive(old_folder: str) -> tuple[str, ...] | None:
    r"""The path inside "My Drive", if the old path went through one
    (`H:\Meu Drive\...` or the mirrored folder `...\Meu Drive (account)\...`)."""
    parts = Path(os.path.normpath(str(old_folder))).parts
    names = {name.lower() for name in paths._MY_DRIVE_NAMES}
    for index in range(len(parts) - 2, 0, -1):
        if parts[index].lower() in names or _MIRRORED.match(parts[index]):
            return parts[index + 1:]
    return None


def _same_project(candidate: Path, uuid: str, old_key: str) -> bool:
    """Whether the project in `candidate` is the one the entry names. By
    the identifier when both have one; otherwise by the path recorded in
    the database, which is this computer's old path only when this computer
    was the last to write it."""
    summary = describe_project(candidate)
    if summary is None:
        return False
    if uuid and summary.uuid:
        return summary.uuid == uuid
    recorded = _recorded_folder(candidate)
    return bool(recorded) and paths.folder_key(recorded) == old_key


def _candidates(old_folder: str, roots: list[Path], uuid: str = "") -> list[Path]:
    """Where the folder of the old path may be now.

    If the old path went through a "My Drive", only the same path inside
    it, in the "My Drive" folders of now. Otherwise, the folders that end
    like the old path and whose database stores exactly that path: the same
    folder seen from somewhere else, not another project with the same
    name."""
    inside = _tail_inside_my_drive(old_folder)
    found: list[Path] = []
    seen: set[str] = set()

    def consider(root: Path, tail) -> None:
        try:
            candidate = paths.resolve_within(root, "/".join(tail))
        except (ValueError, OSError):
            return
        key = paths.folder_key(candidate)
        if key != paths.folder_key(root) and key not in seen and _has_project(candidate):
            seen.add(key)
            found.append(candidate)

    if inside is not None:
        for root in roots:
            consider(root, inside)
        if not uuid:
            return found
        # Same place inside "My Drive", but provably another project.
        return [c for c in found if not ((s := describe_project(c)) and s.uuid and s.uuid != uuid)]
    parts = Path(os.path.normpath(str(old_folder))).parts
    for start in range(1, len(parts)):
        for root in roots:
            consider(root, parts[start:])
    old_key = paths.folder_key(old_folder)
    return [c for c in found if _same_project(c, uuid, old_key)]


def _marked_removed(folder: Path, roots: list[Path]) -> bool:
    for root in roots:
        relative = _relative(folder, root)
        if relative is None:
            continue
        document = _read(root)
        if document is not _UNREADABLE and _fold(relative) in {_fold(r) for r in document["removed"]}:
            return True
    return False


def _relink_moved(roots: list[Path]) -> bool:
    from . import relocation

    if not roots:
        return False
    changed = False
    entries = _resolved_entries()
    known = {paths.folder_key(e.output_folder) for e in entries}
    for entry in entries:
        if _has_project(entry.output_folder):
            continue
        if relocation.in_flight(entry.output_folder) or relocation.pending_for(entry.output_folder):
            continue  # a folder move made by the program: it settles itself
        if any(_relative(entry.output_folder, root) is not None for root in roots):
            # "My Drive" is where it was; it is the folder that left it.
            # That is for the move record or for "Locate".
            continue
        found = _candidates(entry.output_folder, roots, entry.uuid)
        if len(found) != 1 or paths.folder_key(found[0]) in known or _marked_removed(found[0], roots):
            continue
        summary = describe_project(found[0])
        if summary is None or (summary.name or "").strip() != (entry.name or "").strip():
            continue
        if not _may_relink(entry):
            _deferred().add(paths.folder_key(found[0]))
            continue
        relocation.adopt_new_path(entry.output_folder, found[0])
        known.add(paths.folder_key(found[0]))
        changed = True
    return changed


# --- what the rest of the program calls -----------------------------------------


def synchronize(fresh: bool = False) -> bool:
    """Finds again the folders whose path changed and settles the local list
    with the one of each "My Drive". Returns whether the local list changed.
    Never raises: a list that is incomplete for a minute recovers; a
    Projects screen that is down does not.

    `fresh`: a project's folder is gone, so the "My Drive" folders are
    looked for again instead of trusting what was known a moment ago."""
    global _last_forced_detection
    if not enabled():
        return False
    if not _LOCK.acquire(timeout=_LOCK_WAIT_SECONDS):
        return False  # another tab is at it (a slow deletion, for example)
    _state.depth = getattr(_state, "depth", 0) + 1
    _state.deferred = set()
    try:
        now = time.monotonic()
        if fresh and now - _last_forced_detection >= _FORCED_DETECTION_SECONDS:
            _last_forced_detection = now
            forget_detected_folders()
        roots = [root for root in my_drive_folders() if Path(root).is_dir()]
        changed = _relink_moved(roots)
        for root in roots:
            changed = _publish_and_adopt(root) or changed
        try:
            from . import drive_sets

            # After the projects: a set's members are found in the list the
            # lines above have just brought up to date.
            drive_sets.synchronize(roots)
        except Exception:  # noqa: BLE001 - the sets never take the project list down
            pass
        return changed
    except Exception:  # noqa: BLE001 - the Drive list never takes a screen down
        return False
    finally:
        _state.depth -= 1
        _state.deferred = set()
        _LOCK.release()


def _roots_holding(output_folder) -> list[tuple[Path, str]]:
    found = []
    for root in my_drive_folders():
        relative = _relative(output_folder, root)
        if relative is not None:
            found.append((Path(root), relative))
    return found


def mark_removed(output_folder) -> None:
    """The user deleted the project: the other computers take it off the list."""
    if not enabled():
        return
    try:
        with _LOCK:
            _drop_pending({paths.folder_key(output_folder)})
            for root, relative in _roots_holding(output_folder):
                document = _read(root)
                if document is _UNREADABLE:
                    continue
                key = _fold(relative)
                document["projects"] = [p for p in document["projects"] if _fold(p["folder"]) != key]
                if key not in {_fold(r) for r in document["removed"]}:
                    document["removed"].append(relative)
                _write(root, document)
    except Exception:  # noqa: BLE001 - the Drive list never takes a screen down
        pass


def mark_registered(output_folder) -> None:
    """The user created, opened or located the project in this folder: an
    old deletion mark stops counting, and the project is published right
    away, in a single write. If the write fails, it stays noted on this
    machine."""
    if not enabled():
        return
    try:
        with _LOCK:
            _state.deferred = set()
            holding = _roots_holding(output_folder)
            if holding:
                _add_pending(output_folder)
            for root, _relative_path in holding:
                _publish_and_adopt(root)
    except Exception:  # noqa: BLE001 - the Drive list never takes a screen down
        pass


def mark_relocated(old_folder, new_folder) -> None:
    """A project's folder went from `old_folder` to `new_folder`
    (`relocation`). Inside the same "My Drive", the move record is left for
    the other computers; the new folder is published and loses the deletion
    mark an old project may have left on it. A single write per
    "My Drive"."""
    if not enabled() or getattr(_state, "depth", 0):
        return  # inside a pass, the pass is what publishes
    try:
        with _LOCK:
            _state.deferred = set()
            roots = my_drive_folders()
            if any(_relative(new_folder, root) is not None for root in roots):
                _add_pending(new_folder)
            for root in roots:
                old, new = _relative(old_folder, root), _relative(new_folder, root)
                if old is None and new is None:
                    continue

                def amend(document, old=old, new=new) -> bool:
                    if old is None:
                        return False
                    key = _fold(old)
                    before = (len(document["projects"]), list(document["moved"]))
                    document["projects"] = [p for p in document["projects"] if _fold(p["folder"]) != key]
                    if new is not None and _fold(new) != key:
                        document["moved"] = [
                            m for m in document["moved"] if _fold(m["from"]) not in (key, _fold(new))
                        ] + [{"from": old, "to": new}]
                    return before != (len(document["projects"]), document["moved"])

                _publish_and_adopt(Path(root), amend)
    except Exception:  # noqa: BLE001 - the Drive list never takes a screen down
        pass
