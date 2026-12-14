# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Moving the output folder of an existing project to `<source>-AI`.

Older versions allowed the output to be inside the source. The project's own
scan already skips the folder (it has `project.db`), but what was generated
stays exposed to whoever reads the source: another project or another tool
that indexes the same folder, and anyone with access to it. This module takes
the output to the sibling folder suggested by `paths.suggest_output_folder`.

**Journal before touching any file.** `relocation.json`, in the machine's
local folder (never in the synced folder), describes the whole move before
the first `rename`: from where, to where, which items and how. A crash in the
middle (power, process killed) leaves the journal, and the next opening of
the project reads it (`recover`):

- before the commit point (`phase = "moving"`), it undoes in reverse order:
  what was at the destination goes back to the old folder;
- after it (`phase = "committed"`), it finishes: deletes the originals of the
  copies already verified and rewrites paths, catalogs and the work folder.

The direction is decided by the disk, not only by the recorded phase: a
`rename` that finished with no time to note `committed` is recognised
(`project.db` is already at the destination and the old folder no longer has
it) and goes ahead.

**Never overwrites.** A taken destination, an item that already exists on the
other side, or a copy that does not match in size and SHA-256 stop the move
and undo what was done. Symbolic links and junctions are never followed: an
item that is a reparse point refuses the move before it starts.

**Different volumes** (rare: the sibling folder is normally on the same disk)
become a verified copy, after checking the free space, and the original is
only deleted after every copy matches.
"""

from __future__ import annotations

import fnmatch
import hashlib
import contextlib
import os
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import json_store, paths, sync, workdir
from .catalog import relocate_project as relocate_catalog_entry
from .db import connect
from .deletion import GENERATED_FILES, SHARED_FILES
from .lock import LOCK_FILE_NAME, is_ours, read_lock
from .managed_block import BACKUP_SUFFIX, without_managed_block
from .output_names import LEITURA_FOLDER, PROJECT_DB_JOURNAL, PROJECT_DB_SIDECARS
from .events import LOG_FILE_NAME, LOG_FOLDER_NAME, record_event
from .project import load_project, record_paths
from .windows_prep import LEGACY_WINDOW_FILE

JOURNAL_FILE_NAME = "relocation.json"
POSTPONED_FILE_NAME = "relocation-postponed.json"
JOURNAL_VERSION = 1

# What is carried to the new folder. `converted/` is carried, not deleted:
# projects converted by old versions keep in it the PDFs with OCR and the
# extracted texts (`workdir.legacy_path`), which the update reads again to
# renumber sheets without redoing OCR (`invalidation._renumber_status`) and
# which extraction requires for files still in `'converted'`. Losing it
# would force OCR to be redone, or leave those files as failures. It stays
# at the same relative place, and `workdir.intermediate_path` still finds it.
# `leitura/`, the reading parts, only with what the program writes.
CARRIED_FOLDERS = (workdir.CONVERTED_FOLDER, LOG_FOLDER_NAME, LEITURA_FOLDER)
CARRIED_FILES = tuple(GENERATED_FILES) + (paths.OUTPUT_MARKER_NAME,)
# Instruction files: they hold the generated block and, sometimes, text of
# the user's (`managed_block.py`). When the whole folder is ours, they go
# along; in a folder with user files, only if they are entirely ours. If
# they hold user text, they are copied to the new folder and the original
# loses only the generated block, as in the deletion of a project.
INSTRUCTION_FILES = tuple(SHARED_FILES)
# Leftovers of old versions, which are not carried: `windows/` (windows of
# the manual engine, which no longer exists) and `blocks/` (slices of large
# PDFs; the slicing is gone and nothing reads the folder any more). Only the
# names we wrote go; anything else in them stays where it is.
OBSOLETE_FOLDERS = ("windows", workdir.BLOCKS_FOLDER)

_COPY_CHUNK = 1024 * 1024
# Slack beyond the size to copy: the file system rounds up by cluster and
# Drive keeps metadata apart.
_SPACE_MARGIN_BYTES = 64 * 1024 * 1024


class RelocationError(Exception):
    """The move could not be made (or was undone). Carries the translation
    key and the parameters, not the text: the screen is what shows it."""

    def __init__(self, key: str, **params):
        super().__init__(key)
        self.key = key
        self.params = params


class RelocationCancelled(Exception):
    """The user asked for Stop before the commit point: everything was undone."""


# --- detection ----------------------------------------------------------------


def output_inside_source(source_folder: str, output_folder: str) -> bool:
    """The output is inside the source (or is the source). Any disk error is
    "no": opening a project must never fail because of this."""
    try:
        if not source_folder or not output_folder:
            return False
        source = Path(source_folder).resolve()
        # The path as it was written counts too, unresolved: an output that
        # is a junction inside the source is inside it (and `build_plan`
        # refuses to move it, because links are never followed).
        written = Path(os.path.normpath(os.path.abspath(output_folder)))
        return paths.is_inside_folder(written, source) or paths.is_inside_folder(
            Path(output_folder).resolve(), source
        )
    except (OSError, ValueError, RuntimeError):
        return False


# --- postponement (per machine) ----------------------------------------------


def _postponed_path() -> Path:
    return paths.machine_local_folder() / POSTPONED_FILE_NAME


def is_postponed(output_folder) -> bool:
    data = json_store.read_json(_postponed_path(), {})
    return isinstance(data, dict) and paths.folder_key(output_folder) in data


def postpone(output_folder) -> None:
    """The user chose "Postpone": with no deadline. It stays on this
    machine, not in the shared folder: another machine asks again, and the
    Execution screen keeps showing the notice."""
    data = json_store.read_json(_postponed_path(), {})
    if not isinstance(data, dict):
        data = {}
    data[paths.folder_key(output_folder)] = datetime.now().isoformat(timespec="seconds")
    json_store.write_json(_postponed_path(), data)


def _forget_postponement(*folders) -> None:
    data = json_store.read_json(_postponed_path(), {})
    if not isinstance(data, dict):
        return
    changed = False
    for folder in folders:
        if data.pop(paths.folder_key(folder), None) is not None:
            changed = True
    if changed:
        try:
            json_store.write_json(_postponed_path(), data)
        except OSError:
            pass


# --- plan ---------------------------------------------------------------------


@dataclass
class RelocationPlan:
    source: str
    old: str
    new: str
    # "rename": the whole folder is ours alone and is renamed in one go.
    # "items": there are user files; only the generated items go.
    mode: str
    same_volume: bool
    # In execution order; `project.db` last.
    carried: list[str] = field(default_factory=list)
    # Instructions with user text: copied, and the original loses only the block.
    copied_instructions: list[str] = field(default_factory=list)
    # Leftovers that are not carried (deleted after the commit point).
    dropped: list[str] = field(default_factory=list)
    # How many user items stay where they are.
    kept: int = 0
    total_bytes: int = 0
    # The folders among the carried items, for the screen to list them as folders.
    carried_folders: list[str] = field(default_factory=list)


def _is_link(path: Path) -> bool:
    """Symbolic link or junction (a reparse point on Windows): never
    followed and never carried. In doubt (a read error), it is treated as a
    link."""
    try:
        if path.is_symlink():
            return True
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attributes & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return True


def _matches(name: str, patterns) -> bool:
    folded = os.path.normcase(name)
    return any(fnmatch.fnmatchcase(folded, os.path.normcase(pattern)) for pattern in patterns)


def _is_backup_of_instructions(name: str) -> bool:
    folded = os.path.normcase(name)
    for base in INSTRUCTION_FILES:
        base_folded = os.path.normcase(base)
        if folded == base_folded + BACKUP_SUFFIX:
            return True
        if folded.startswith(base_folded + ".") and folded.endswith(BACKUP_SUFFIX):
            return True
    return False


def _classify(entry: os.DirEntry) -> str:
    """`carry`, `instructions`, `obsolete` or `user` for an item at the top
    level of the output folder."""
    name = entry.name
    try:
        is_dir = entry.is_dir(follow_symlinks=False)
    except OSError:
        return "user"
    if is_dir:
        if _matches(name, CARRIED_FOLDERS):
            return "carry"
        if _matches(name, OBSOLETE_FOLDERS):
            return "obsolete"
        return "user"
    if _matches(name, INSTRUCTION_FILES):
        return "instructions"
    if _matches(name, CARRIED_FILES) or _is_backup_of_instructions(name):
        return "carry"
    return "user"


def _instruction_is_ours(path: Path) -> bool:
    """An instruction file with nothing outside the generated block."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return not without_managed_block(text).strip()


def _reading_folder_is_ours(folder: Path) -> bool:
    """`leitura/`: the marker and, one level down, only reading parts.
    Without the marker the folder is not ours, even when empty."""
    from .reading_parts import FOLDER_MARKER, is_part_name

    has_marker = False
    with os.scandir(folder) as entries:
        for entry in entries:
            if _is_link(Path(entry.path)):
                raise RelocationError("relocation.error.link", path=entry.path)
            if not entry.is_dir(follow_symlinks=False):
                if entry.name != FOLDER_MARKER:
                    return False
                has_marker = True
                continue
            with os.scandir(entry.path) as inner:
                for child in inner:
                    if _is_link(Path(child.path)):
                        raise RelocationError("relocation.error.link", path=child.path)
                    if child.is_dir(follow_symlinks=False) or not is_part_name(child.name):
                        return False
    return has_marker


def _source_paths(old: Path) -> list[str]:
    """The relative paths of the project's documents. Opened read-only: the
    database is neither changed nor created."""
    db_path = old / paths.PROJECT_DB_NAME
    try:
        conn = sqlite3.connect(paths.sqlite_readonly_uri(db_path), uri=True, timeout=10)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute("SELECT relative_path FROM file").fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    return [str(row[0]) for row in rows]


def _folder_is_ours(old: Path, folder: Path) -> bool:
    """`logs/` with `execucao.log` only; `converted/` only with
    intermediates of documents this project knows (`file.relative_path`).
    An empty folder is ours. A link at any level refuses the move (it is
    never followed)."""
    if _is_link(folder):
        raise RelocationError("relocation.error.link", path=str(folder))
    name = os.path.normcase(folder.name)
    if name == os.path.normcase(LOG_FOLDER_NAME):
        with os.scandir(folder) as entries:
            for entry in entries:
                if _is_link(Path(entry.path)):
                    raise RelocationError("relocation.error.link", path=entry.path)
                if entry.is_dir(follow_symlinks=False) or entry.name.lower() != LOG_FILE_NAME:
                    return False
        return True
    if name == os.path.normcase(LEITURA_FOLDER):
        return _reading_folder_is_ours(folder)
    # The names `workdir` writes for the project's documents
    # (`<document>.pdf`, `.<ext>.pdf`, `.raw.pdf`, `.txt`, `.<ext>.txt` and
    # the folders `<document>/anexos` and `<document>/midia`).
    is_intermediate = workdir.converted_entry_matcher(_source_paths(old))
    for current, folders, files in os.walk(folder):
        for child in folders + files:
            if _is_link(Path(current) / child):
                raise RelocationError("relocation.error.link", path=str(Path(current) / child))
        for file_name in files:
            relative = (Path(current) / file_name).relative_to(folder).as_posix()
            if not is_intermediate(relative):
                return False
    return True


def _tree_size_without_links(path: Path) -> int:
    """Size of a file or folder. Raises `RelocationError` if it finds a
    link or junction at any level."""
    if _is_link(path):
        raise RelocationError("relocation.error.link", path=str(path))
    if path.is_file():
        return path.stat().st_size
    total = 0
    pending = [path]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                child = Path(entry.path)
                if _is_link(child):
                    raise RelocationError("relocation.error.link", path=str(child))
                if entry.is_dir(follow_symlinks=False):
                    pending.append(child)
                else:
                    total += entry.stat(follow_symlinks=False).st_size
    return total


def _same_volume(a: Path, b: Path) -> bool:
    """Swap point for the tests, which have no two volumes at hand."""
    return os.stat(a).st_dev == os.stat(b).st_dev


def _is_free(path: Path) -> bool:
    if not path.exists():
        return True
    if _is_link(path) or not path.is_dir():
        return False
    try:
        return not any(path.iterdir())
    except OSError:
        return False


def _components_below_source(source_folder: str, output_folder: str) -> list[Path]:
    """The output folder and each folder between it and the source, as
    written (unresolved). A junction in any of them would take the plan,
    after `resolve`, outside the source; none may be a link. If the output
    is not below the source by its spelling, only the output itself is
    checked."""
    written = Path(os.path.normpath(os.path.abspath(output_folder)))
    source_key = paths.folder_spelling_key(source_folder)
    components = [written]
    if not Path(paths.folder_spelling_key(written)).is_relative_to(Path(source_key)):
        return components
    for parent in written.parents:
        if paths.folder_spelling_key(parent) == source_key:
            break
        components.append(parent)
    return components


def build_plan(source_folder: str, output_folder: str, destination: str | None = None) -> RelocationPlan:
    """What the move would do, touching nothing. Raises `RelocationError`
    when it cannot be made (destination taken, link, source at the root)."""
    # Before resolving: `resolve` would follow a junction at the output
    # folder itself and the plan would then move what it points at.
    for component in _components_below_source(source_folder, output_folder):
        if (component.exists() or component.is_symlink()) and _is_link(component):
            raise RelocationError("relocation.error.link", path=str(component))
    source = Path(source_folder).resolve()
    old = Path(output_folder).resolve()
    if destination is None:
        destination = paths.suggest_output_folder(str(source))
    if destination is None:
        raise RelocationError("relocation.error.no_destination", source=str(source))
    new = Path(destination)

    if _is_link(old):
        raise RelocationError("relocation.error.link", path=str(old))
    if not (old / paths.PROJECT_DB_NAME).is_file():
        raise RelocationError("relocation.error.no_project", path=str(old))
    if not _is_free(new):
        raise RelocationError("relocation.error.destination_taken", path=str(new))
    if paths.is_inside_folder(new, source) or paths.is_inside_folder(new, old):
        raise RelocationError("relocation.error.destination_inside", path=str(new))

    carried: list[str] = []
    instructions_ours: list[str] = []
    instructions_mixed: list[str] = []
    dropped: list[str] = []
    kept = 0
    carried_folders: list[str] = []
    with os.scandir(old) as entries:
        listed = sorted(entries, key=lambda e: e.name.lower())
    for entry in listed:
        kind = _classify(entry)
        if kind == "carry" and entry.is_dir(follow_symlinks=False):
            # A `logs` or `converted` folder only goes if it is provably
            # ours; otherwise it is the user's and stays where it is.
            if _folder_is_ours(old, Path(entry.path)):
                carried_folders.append(entry.name)
            else:
                kind = "user"
        if kind == "user":
            kept += 1
        elif kind == "carry":
            carried.append(entry.name)
        elif kind == "obsolete":
            dropped.append(entry.name)
        elif _instruction_is_ours(Path(entry.path)):
            instructions_ours.append(entry.name)
        else:
            instructions_mixed.append(entry.name)

    # The source is never renamed whole: if the output is the source
    # itself, the user's documents are in it.
    same_as_source = paths.folder_key(old) == paths.folder_key(source)
    mode = "rename" if kept == 0 and not same_as_source else "items"
    if mode == "rename":
        carried = carried + instructions_ours + instructions_mixed
        instructions_mixed = []
    else:
        carried = carried + instructions_ours

    def db_order(name: str) -> tuple[int, str]:
        folded = name.lower()
        if folded == paths.PROJECT_DB_NAME:
            return (2, folded)
        if folded in PROJECT_DB_SIDECARS:
            return (1, folded)
        return (0, folded)

    carried.sort(key=db_order)

    total = 0
    for name in carried + instructions_mixed:
        total += _tree_size_without_links(old / name)

    parent = new.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    same_volume = _same_volume(old, parent)

    return RelocationPlan(
        source=str(source), old=str(old), new=str(new), mode=mode, same_volume=same_volume,
        carried=carried, copied_instructions=instructions_mixed, dropped=dropped,
        kept=kept, total_bytes=total, carried_folders=carried_folders,
    )


# --- journal ------------------------------------------------------------------

_journal_lock = threading.RLock()
# Folders with a move in progress in this process, and the thread doing it.
# The same thread may come in again (the route marks the folder before
# closing the connections, and `execute` marks it once more); another thread
# gets "busy".
_in_flight: dict[str, int] = {}
_in_flight_lock = threading.Lock()


def _journal_path() -> Path:
    return paths.machine_local_folder() / JOURNAL_FILE_NAME


def _read_journals() -> dict[str, dict]:
    data = json_store.read_json(_journal_path(), {})
    if not isinstance(data, dict) or not isinstance(data.get("moves"), dict):
        return {}
    return {k: v for k, v in data["moves"].items() if isinstance(v, dict)}


def _write_journal(journal: dict) -> None:
    with _journal_lock:
        moves = _read_journals()
        moves[paths.folder_key(journal["old"])] = journal
        json_store.write_json(_journal_path(), {"version": JOURNAL_VERSION, "moves": moves})


def _drop_journal(journal: dict) -> None:
    with _journal_lock:
        moves = _read_journals()
        if moves.pop(paths.folder_key(journal["old"]), None) is None:
            return
        if moves:
            json_store.write_json(_journal_path(), {"version": JOURNAL_VERSION, "moves": moves})
        else:
            _journal_path().unlink(missing_ok=True)


def pending_for(output_folder) -> dict | None:
    """The journal of an interrupted move that involves this folder (as the
    old folder or as the destination), or `None`."""
    key = paths.folder_key(output_folder)
    for journal in _read_journals().values():
        if key in (paths.folder_key(journal.get("old", "")), paths.folder_key(journal.get("new", ""))):
            return journal
    return None


def in_flight(output_folder) -> bool:
    """A move of this folder is in progress in this process right now."""
    with _in_flight_lock:
        return paths.folder_key(output_folder) in _in_flight


@contextmanager
def flying(*folders):
    """Marks the folders as being moved while the block runs. The requests
    that arrive in the meantime (the Execution screen asks every 2 s) answer
    "busy" instead of opening the database in the middle of the swap."""
    keys = {paths.folder_key(folder) for folder in folders}
    me = threading.get_ident()
    with _in_flight_lock:
        if any(_in_flight.get(key, me) != me for key in keys):
            raise RelocationError("relocation.error.busy")
        added = {key for key in keys if key not in _in_flight}
        for key in added:
            _in_flight[key] = me
    try:
        yield
    finally:
        with _in_flight_lock:
            for key in added:
                _in_flight.pop(key, None)


# --- verified copy ------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(_COPY_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_file_verified(source: Path, target: Path, on_created=None) -> None:
    """Copies byte by byte to a new file (`xb`: never overwrites) and checks
    size and SHA-256 by reading the copy back from the disk."""
    digest = hashlib.sha256()
    with open(source, "rb") as reader, open(target, "xb") as writer:
        if on_created is not None:
            on_created()
        for chunk in iter(lambda: reader.read(_COPY_CHUNK), b""):
            digest.update(chunk)
            writer.write(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    try:
        shutil.copystat(source, target, follow_symlinks=False)
    except OSError:
        pass
    if target.stat().st_size != source.stat().st_size or _sha256(target) != digest.hexdigest():
        raise RelocationError("relocation.error.copy_mismatch", path=str(source))


def _copy_tree_verified(source: Path, target: Path, on_created=None, on_progress=None) -> None:
    """Copies a file or folder, checking each file. `on_created()` runs
    right after the top-level target was created by us (exclusive `xb` or
    `mkdir`): it is what allows the undo to delete it later.
    `on_progress()` runs before each file, never during one."""
    if _is_link(source):
        raise RelocationError("relocation.error.link", path=str(source))
    if source.is_file():
        if on_progress is not None:
            on_progress()
        _copy_file_verified(source, target, on_created)
        return
    target.mkdir(exist_ok=False)
    if on_created is not None:
        on_created()
    with os.scandir(source) as entries:
        children = list(entries)
    for entry in children:
        _copy_tree_verified(Path(entry.path), target / entry.name, on_progress=on_progress)


def _remove_tree(path: Path) -> None:
    """Deletes a file or folder that has already been copied and checked.
    Links are not followed (and do not exist here: the plan refused them)."""
    if _is_link(path):
        # Only the link goes, never what it points at: a junction is a
        # folder to Windows (`rmdir`), a file link is a file (`unlink`).
        try:
            os.rmdir(path)
        except OSError:
            path.unlink(missing_ok=True)
        return
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


# --- execution ----------------------------------------------------------------


def _new_journal(plan: RelocationPlan, created_new: bool) -> dict:
    action = "move" if plan.same_volume else "copy"
    ops = [{"name": name, "action": action} for name in plan.carried]
    ops += [{"name": name, "action": "copy"} for name in plan.copied_instructions]
    return {
        "version": JOURNAL_VERSION,
        "source": plan.source,
        "old": plan.old,
        "new": plan.new,
        "mode": plan.mode,
        "same_volume": plan.same_volume,
        "ops": ops,
        "strip": list(plan.copied_instructions),
        "dropped": list(plan.dropped),
        "created_new": created_new,
        "phase": "moving",
        "started_at": datetime.now().isoformat(timespec="seconds"),
    }


def _check_space(plan: RelocationPlan) -> None:
    if plan.same_volume:
        return
    parent = Path(plan.new).parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    free = shutil.disk_usage(parent).free
    needed = plan.total_bytes + _SPACE_MARGIN_BYTES
    if free < needed:
        raise RelocationError(
            "relocation.error.space", needed=megabytes(needed), free=megabytes(free), path=str(parent),
        )


def megabytes(value: int) -> str:
    return f"{value / (1024 * 1024):,.0f}".replace(",", ".")


def execute(plan: RelocationPlan, should_stop=None, on_finalize=None, on_progress=None) -> str:
    """Makes the move described in `plan` and returns the new folder.

    On any error before the commit point, undoes what it did and raises
    `RelocationError` (or `RelocationCancelled` if Stop was asked for).
    After it, a failure leaves the journal for the next opening to finish.
    `on_finalize(old, new)`: what the interface needs to do at the end
    (empty caches). `on_progress()`: called between items and before
    each copied file; the caller keeps the cross-computer lock alive there
    (`lock.keep_alive_for`), since copying to another disk can take longer
    than the lock takes to look abandoned."""
    old, new = Path(plan.old), Path(plan.new)
    with flying(old, new):
        if pending_for(old) is not None or pending_for(new) is not None:
            raise RelocationError("relocation.error.pending")
        _check_space(plan)
        journal_file = old / PROJECT_DB_JOURNAL
        try:
            if journal_file.is_file() and journal_file.stat().st_size > 0:
                raise RelocationError("relocation.error.db_busy")
        except OSError:
            raise RelocationError("relocation.error.db_busy")

        created_new = False
        if plan.mode == "items" or not plan.same_volume:
            try:
                created_new = paths.ensure_writable_folder(str(new))
            except OSError as exc:
                raise RelocationError("relocation.error.not_writable", path=str(new), error=str(exc))
        else:
            # `os.rename` of the whole folder requires the destination not to
            # exist; an empty folder in its place (the plan checked) goes
            # first. The proof of writing is the rename itself: if it fails,
            # nothing changed.
            if new.exists():
                try:
                    new.rmdir()
                except OSError as exc:
                    raise RelocationError("relocation.error.not_writable", path=str(new), error=str(exc))

        journal = _new_journal(plan, created_new)
        try:
            _write_journal(journal)
        except OSError as exc:
            if created_new:
                _remove_if_empty(new)
            raise RelocationError("relocation.error.journal", error=str(exc))

        try:
            _move_all(journal, should_stop, on_progress)
        except BaseException as exc:
            _undo(journal)
            if isinstance(exc, RelocationCancelled):
                raise
            if isinstance(exc, RelocationError):
                raise
            if isinstance(exc, OSError):
                raise RelocationError("relocation.error.failed", error=f"{type(exc).__name__}: {exc}")
            raise

        journal["phase"] = "committed"
        _write_journal(journal)
        _finish(journal, on_finalize)
        return str(new)


def _remove_if_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


def _move_all(journal: dict, should_stop, on_progress=None) -> None:
    old, new = Path(journal["old"]), Path(journal["new"])
    if journal["mode"] == "rename" and journal["same_volume"]:
        if should_stop is not None and should_stop():
            raise RelocationCancelled()
        if new.exists():
            raise RelocationError("relocation.error.destination_taken", path=str(new))
        os.rename(old, new)
        return
    for op in journal["ops"]:
        if should_stop is not None and should_stop():
            raise RelocationCancelled()
        if on_progress is not None:
            on_progress()
        source, target = old / op["name"], new / op["name"]
        if target.exists() or target.is_symlink():
            raise RelocationError("relocation.error.collision", path=str(target))
        if _is_link(source):
            raise RelocationError("relocation.error.link", path=str(source))
        # Noted before starting, and only after checking that the target is
        # free: the undo (now or on recovery after a crash) only touches
        # the target of an item that was started. A file that showed up
        # there without being ours is never deleted.
        op["started"] = True
        _write_journal(journal)
        if op["action"] == "move":
            os.rename(source, target)
        else:
            def mark_created(op=op):
                # Only after the exclusive creation: a file that showed up at
                # the target before it (a race, or during a crash) is never
                # marked as ours and never deleted. A crash between creating
                # and noting leaves half a copy, and never deletes anything.
                op["created"] = True
                _write_journal(journal)

            if on_progress is None:
                _copy_tree_verified(source, target, on_created=mark_created)
            else:
                _copy_tree_verified(source, target, on_created=mark_created, on_progress=on_progress)


def _undo(journal: dict) -> None:
    """Undoes, in reverse order, what `_move_all` got to do. Decides item by
    item by the disk: what is at the destination and missing from the old
    folder goes back; a copy whose original is still in place is deleted.
    Only items noted as started (`started`) are considered: what is at the
    target of an item that never started is not ours (a collision) and
    stays. Never overwrites: if both sides exist in a `move`, nothing is
    touched, and the project's log says which items those are (the journal
    cannot stay to say it: with one pending, the project does not open)."""
    both_sides: list[str] = []
    old, new = Path(journal["old"]), Path(journal["new"])
    if journal["mode"] == "rename" and journal["same_volume"]:
        if new.exists() and not old.exists():
            os.rename(new, old)
        _drop_journal(journal)
        return
    for op in reversed(journal["ops"]):
        if not op.get("started"):
            continue
        source, target = old / op["name"], new / op["name"]
        if not (target.exists() or target.is_symlink()):
            continue
        if op["action"] == "move":
            if not source.exists():
                os.rename(target, source)
            else:
                both_sides.append(op["name"])
        elif not op.get("created"):
            # A copy noted as started, but the target was not created by us:
            # what is there is someone else's and stays.
            continue
        elif source.exists():
            _remove_tree(target)
        else:
            os.rename(target, source)
    if journal.get("created_new") or journal["mode"] == "rename":
        _remove_if_empty(new)
    _drop_journal(journal)
    if both_sides:
        _record(old, "warning", "log.relocation.both_sides", {
            "old": str(old), "new": str(new), "items": ", ".join(sorted(both_sides)),
        })


def _all_moved(journal: dict) -> bool:
    """Every `rename` finished (what a crash right before noting
    `committed` leaves). Copies do not count: only the recorded phase says
    they were checked."""
    old, new = Path(journal["old"]), Path(journal["new"])
    if journal["mode"] == "rename" and journal["same_volume"]:
        return not old.exists() and (new / paths.PROJECT_DB_NAME).is_file()
    if any(op["action"] != "move" for op in journal["ops"]):
        return False
    return all(
        not (old / op["name"]).exists() and (new / op["name"]).exists() for op in journal["ops"]
    )


def _finish(journal: dict, on_finalize) -> None:
    """After the commit point. Each step is idempotent: after a crash in the
    middle, the next opening repeats what was left."""
    old, new = Path(journal["old"]), Path(journal["new"])

    # The originals of the copies, only now that every copy matched.
    for op in journal["ops"]:
        if op["action"] != "copy":
            continue
        source = old / op["name"]
        if op["name"] in journal.get("strip", []):
            _strip_generated_block(source)
        elif source.exists() or source.is_symlink():
            _remove_tree(source)

    # The leftovers are where they were: in the new folder if it was
    # renamed whole, in the old one in any other case (nothing copied them).
    remaining = new if journal["mode"] == "rename" and journal["same_volume"] else old
    for name in journal.get("dropped", []):
        _drop_obsolete(remaining / name)
    # The lock a late heartbeat may have written again in the old place: it
    # is this machine's and no longer describes anything.
    _remove_own_stray_lock(old)
    if journal["mode"] == "rename" and not journal["same_volume"]:
        _remove_if_empty(old)
    elif journal["mode"] == "items" and old.exists() and paths.folder_key(old) != paths.folder_key(journal.get("source", "")):
        # The old folder only goes if it was left empty; the user's files
        # stay. Never the source itself: even empty, that folder is the
        # user's.
        _remove_if_empty(old)

    from . import drive_catalog

    _rewrite_project_paths(new, old)
    # From the new path in the local list until the Drive list is told,
    # another tab's synchronization does not get in (an old deletion mark on
    # the destination folder would take the project off the list).
    with drive_catalog.exclusive():
        relocate_catalog_entry(str(old), str(new))
        sync.rename_key(old, new)
        _rename_work_folder(old, new)
        _forget_postponement(old)
        _tell_drive_catalog(old, new)
    _record_done(new, old)
    if on_finalize is not None:
        on_finalize(str(old), str(new))
    _drop_journal(journal)


def _strip_generated_block(path: Path) -> None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return
    remaining = without_managed_block(text)
    if remaining != text:
        try:
            path.write_text(remaining, encoding="utf-8")
        except OSError:
            pass


def _drop_obsolete(folder: Path) -> None:
    """`windows/`: only the window files in the exact name we used to write.
    `blocks/`: only PDFs (the slices). The folder goes if left empty."""
    if _is_link(folder) or not folder.is_dir():
        return
    is_windows = os.path.normcase(folder.name) == os.path.normcase("windows")
    for current, folders, files in os.walk(folder, topdown=False):
        current_path = Path(current)
        for name in files:
            path = current_path / name
            if _is_link(path):
                continue
            ours = LEGACY_WINDOW_FILE.fullmatch(name) if is_windows else name.lower().endswith(".pdf")
            if ours and (not is_windows or current_path == folder):
                try:
                    path.unlink()
                except OSError:
                    pass
        for name in folders:
            child = current_path / name
            if not _is_link(child):
                _remove_if_empty(child)
    _remove_if_empty(folder)


def _remove_own_stray_lock(folder: Path) -> None:
    if not (folder / LOCK_FILE_NAME).is_file():
        return
    lock = read_lock(folder)
    if lock is not None and is_ours(lock):
        try:
            (folder / LOCK_FILE_NAME).unlink()
        except OSError:
            pass


def _rewrite_project_paths(new: Path, old: Path) -> None:
    """`project.output_folder`, `project.source_folder` and the
    `config_json` now name the new folder, as this computer sees it
    (`project.record_paths`). Opening a project does not save paths, so this
    is where the stored pair changes. A failure (locked database) stops
    nothing: the project opens by the folder it is in, whatever is stored."""
    try:
        config, conn = load_project(new)
    except Exception:  # noqa: BLE001 - invalid configuration: opening shows the error
        return
    try:
        # A locked database: the stored path stays, and opening does not
        # depend on it.
        with contextlib.suppress(Exception):
            record_paths(conn, config, moved_from=old)
    finally:
        conn.close()


def _rename_work_folder(old: Path, new: Path) -> None:
    """The local work folder is keyed by the output path
    (`workdir.work_folder`); without renaming it, the project in the new
    folder would not find the intermediates and would redo the OCR. If the
    folder for the new path already exists, nothing is overwritten."""
    source = workdir.work_folder(old)
    target = workdir.work_folder(new)
    if paths.folder_key(source) == paths.folder_key(target):
        return
    if source.exists() and not _is_link(source) and not target.exists():
        os.rename(source, target)
    if target.is_dir() and not _is_link(target):
        try:
            (target / workdir.ORIGIN_FILE_NAME).write_text(str(new) + "\n", encoding="utf-8")
        except OSError:
            pass


def adopt_new_path(old_folder, new_folder) -> None:
    """The output folder is already at another path, and it was not the
    program that took it there (Google Drive changed drive or started being
    mirrored in a local folder; someone moved or renamed it). Nothing is
    moved: only what this machine keeps by the path starts to hold for the
    new one, in the same order as `_finish`. The project's id does not
    change, and without this the conversion would be redone, because the
    local work folder is keyed by the output path. The path stored in
    `project.db` is settled by `load_project`, on the next opening."""
    from . import drive_catalog

    old, new = Path(old_folder), Path(new_folder)
    with drive_catalog.exclusive():
        _adopt_new_path(old, new)


def _adopt_new_path(old: Path, new: Path) -> None:
    relocate_catalog_entry(str(old), str(new))
    # Each step on its own: the old path may be on a drive that went away
    # (`OSError` even to resolve the path), and the catalog has already
    # changed. The project opens all the same; the conversion redoes what it
    # does not find.
    for step in (sync.rename_key, _rename_work_folder):
        try:
            step(old, new)
        except OSError:
            pass
    try:
        _forget_postponement(old)
    except OSError:
        pass
    _tell_drive_catalog(old, new)


def _tell_drive_catalog(old: Path, new: Path) -> None:
    """The Drive list is told about the new folder: it is published, loses
    the deletion mark an old project may have left there, and the other
    computers fix their own entry instead of creating another."""
    from . import drive_catalog

    drive_catalog.mark_relocated(old, new)


def _record_done(new: Path, old: Path) -> None:
    _record(new, "info", "log.relocation.done", {"old": str(old), "new": str(new)})


def _record(folder: Path, level: str, key: str, params: dict) -> None:
    """One line in the log of the project in `folder`; never raises."""
    db_path = folder / paths.PROJECT_DB_NAME
    if not db_path.is_file():
        return
    try:
        conn = connect(db_path)
    except sqlite3.Error:
        return
    try:
        record_event(conn, "relocation", level, key, params)
    except sqlite3.Error:
        pass
    finally:
        conn.close()


# --- recovery -----------------------------------------------------------------


def recover(output_folder, on_finalize=None) -> bool:
    """Finishes or undoes the interrupted move that involves this folder.
    Returns `True` if no journal of it is left. Disk errors (the destination
    drive is not mounted, for example) leave the journal for next time and
    return `False`."""
    journal = pending_for(output_folder)
    if journal is None:
        return True
    old, new = Path(journal["old"]), Path(journal["new"])
    try:
        with flying(old, new):
            journal = pending_for(output_folder)  # another request may have finished it
            if journal is None:
                return True
            # Drive away: deciding by the disk now would delete the journal
            # without having put anything back. Left for when the folders
            # return.
            if not old.exists() and not new.exists():
                return False
            # Before the commit point, the old folder has to be there (it is
            # where everything goes back to). After it, the old folder may
            # be gone for having been left empty: what matters is the
            # database at the destination, checked below.
            if journal.get("mode") == "items" and not old.exists() and journal.get("phase") != "committed":
                return False
            if journal.get("phase") == "moving" and _all_moved(journal):
                journal["phase"] = "committed"
                _write_journal(journal)
            if journal.get("phase") == "committed":
                if not (new / paths.PROJECT_DB_NAME).is_file():
                    return False
                # A missing old folder is only "removed for having been left
                # empty" if the folder above it is there. Without it, the
                # drive is away: finishing now would leave the originals
                # (even `project.db`, in a copy between volumes) in the old
                # folder for good. Left for when the drive returns. This
                # holds for every move except the rename on the same volume,
                # where the old folder is gone on purpose.
                copies_or_items = journal.get("mode") == "items" or not journal.get("same_volume", True)
                if copies_or_items and not old.exists() and not old.parent.exists():
                    return False
                _finish(journal, on_finalize)
            else:
                _undo(journal)
    except RelocationError:
        return False
    except OSError:
        return False
    return pending_for(output_folder) is None
