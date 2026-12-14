# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Path resolution without relying on a fixed absolute path or drive letter.

Rule from spec section 11.5: the application root is located from the
running file's own position, never hard-coded as an absolute path in code
or in the database. Every relative-path resolution against a base is
validated to prevent escaping it (including via `..`), per section 7.
"""

from __future__ import annotations

import contextlib
import secrets
import importlib
import os
import re
import threading
import time
from pathlib import Path


def app_root() -> Path:
    """Application package root, derived from this file's own location."""
    return Path(__file__).resolve().parent.parent


# Overrides the folder below. Set by the elevated sensor helper, which
# receives it on its command line (`sensor_service.py`): elevating with a
# *different* administrator account than the logged-on one changes
# `%LOCALAPPDATA%`, and the helper would then publish its reading into a
# folder the server never looks at. The server's own value is passed down
# so both processes agree on one folder no matter whose token is running.
LOCAL_FOLDER_ENV = "GCLAUDE_INDEXER_LOCAL_FOLDER"
# Under `%LOCALAPPDATA%`; a generated `.bat` builds the same path by itself.
LOCAL_FOLDER_NAME = "GClaudeIndexer"


def machine_local_folder() -> Path:
    """Per-machine local folder for what cannot live in the Drive-synced
    folder: venv, Ollama models, downloaded installers (section 11.1).
    Resolved at runtime from `%LOCALAPPDATA%`, never hard-coded as a literal
    path."""
    override = os.environ.get(LOCAL_FOLDER_ENV, "").strip()
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / LOCAL_FOLDER_NAME


def path_as_seen_from(folder: Path | str, target: Path | str) -> str:
    """`target` as a file inside `folder` should name it: relative to
    `folder`, so the text carries no drive letter or user name and still
    holds when both travel together to another computer. On different
    drives there is no relative path and the full one is given."""
    try:
        return os.path.relpath(str(target), str(folder))
    except ValueError:
        return str(target)


def resolve_within(base: Path, relative: str) -> Path:
    """Resolves `relative` inside `base`, refusing any escape attempt.

    Raises `ValueError` if the resulting path is not contained in `base`
    (for example, through `..` or a disguised absolute path).
    """
    resolved_base = Path(base).resolve()
    candidate = (resolved_base / relative).resolve()

    try:
        common = os.path.commonpath([str(resolved_base), str(candidate)])
    except ValueError:
        # Different Windows drive letters — there's no way to be contained.
        raise ValueError(
            f"Path '{relative}' is outside the allowed folder '{resolved_base}'"
        )

    if common != str(resolved_base):
        raise ValueError(
            f"Path '{relative}' is outside the allowed folder '{resolved_base}'"
        )

    return candidate


def natural_sort_key(text: str) -> list[int | str]:
    """Sort key where "doc10" comes after "doc2", not before it.

    Shared by `extraction.py` and `windows_prep.pages_for_group`: the
    windows and the classification slice the group's pages by position, so
    the two must agree on what that position is.
    """
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


# --- Folders of a new project ------------------------------------------------

# The suggested output folder is a sibling of the source: `<parent>\<name>-AI`.
# It is never inside the source, or the generated index itself would be read
# as a document of the collection on reindexing.
OUTPUT_FOLDER_SUFFIX = "AI"
PROJECT_DB_NAME = "project.db"
# What the classification engines write, one item per line, and the import
# step reads back into the database.
RAW_ITEMS_FILE_NAME = "raw_items.jsonl"
# What a cleanup of that file could not remove, until the next one does.
RAW_ITEMS_PENDING_FILE_NAME = "raw_items.pending.json"
# Marker the Sets write in the destination folder (which has no
# `project.db`): it is what makes the scan of any project recognise the
# folder as generated output and not index it as a document.
OUTPUT_MARKER_NAME = ".gclaude-output"
_WRITE_PROOF_NAME = ".gclaude-escrita-teste"


def _normalize_folder(text: str) -> Path | None:
    """Absolute, resolved path, or `None` if the text is not absolute.

    `H:XYZ` (a drive with no slash) is relative to the current directory of
    that drive and, resolved, would land in some arbitrary folder; so it is
    refused instead of "fixed". Windows drops a trailing dot and space from
    the last component when it creates the folder, so `resolve` alone would
    let `Acervo.` and `Acervo` look like different folders."""
    text = (text or "").strip()
    if not text or not Path(text).is_absolute():
        return None
    path = Path(text).resolve(strict=False)
    stripped = path.name.rstrip(" .")
    if stripped and stripped != path.name:
        path = path.with_name(stripped)
    return path


def folder_key(folder) -> str:
    """Identity of a folder for "is it the same folder?": absolute, resolved
    by the disk (8.3 short name, junction, `subst` drive, `..`, trailing
    slash) and case-insensitive, since on Windows case does not tell folders
    apart (`normcase`, not `casefold`: `Straße` and `STRASSE` are different
    folders). `strict=False`: the folder may not exist (it has already
    moved). It is the key written in the journal and in the postponement of
    the folder move: changing the normalization loses the records that
    already exist."""
    try:
        resolved = Path(os.path.abspath(str(folder))).resolve(strict=False)
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(str(folder)))
    return os.path.normcase(os.path.normpath(str(resolved)))


def folder_spelling_key(folder) -> str:
    """The folder as it was written: absolute, normalized (`..`, slashes,
    trailing slash) and case-insensitive, *without* asking the disk. For
    when the spelling is what counts: finding a junction (which `folder_key`
    would follow), deciding whether the opened folder is the stored one, and
    the name of the work folder (`workdir.work_folder`), which is derived
    from this key and cannot change."""
    return os.path.normcase(os.path.normpath(os.path.abspath(str(folder))))


def resolved_folder(folder) -> str:
    """The folder resolved by the disk, in the spelling the disk returns (on
    Google Drive, the typed case stays). The key written in
    `sincronizacao.json` and used in memory by the lock and by the screens'
    readers, which also use it as a path; that is why it does not go through
    `normcase`."""
    return str(Path(folder).resolve())


def _key(path: Path) -> Path:
    return Path(folder_spelling_key(path))


def _same_folder(a: Path, b: Path) -> bool:
    if _key(a) == _key(b):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def is_inside_folder(child: Path, parent: Path) -> bool:
    """`child` is in `parent` (or is `parent`). Compares the resolved paths
    and, to catch junctions, links and 8.3 short names, also each existing
    ancestor of `child` with `os.path.samefile`. Different drives never
    contain each other."""
    if _key(child).is_relative_to(_key(parent)):
        return True
    for ancestor in (child, *child.parents):
        if ancestor.exists() and parent.exists() and _same_folder(ancestor, parent):
            return True
    return False


def holds_generated_output(entry_names) -> bool:
    """A folder with `project.db` or with the Sets' marker is generated
    output. Takes the names the folder listing already brought, so the scan
    does not pay one disk query per folder."""
    names = {name.lower() for name in entry_names}
    return PROJECT_DB_NAME in names or OUTPUT_MARKER_NAME in names


def _is_root(path: Path) -> bool:
    # Root of a drive (`H:\`) or of a UNC share (`\\srv\share`): `anchor`
    # covers both, and a root has no sibling folder.
    return path == Path(path.anchor)


def _is_free(path: Path) -> bool:
    if not path.exists():
        return True
    try:
        return path.is_dir() and not any(path.iterdir())
    except OSError:
        return False


# Google Drive for desktop shows each folder shared with me (and reached
# through a shortcut) at `<drive>\.shortcut-targets-by-id\<id>\<folder>`. The
# `<id>` folder only accepts the shared folder: creating anything else there
# fails ("Incorrect function"). So the sibling `<folder>-AI` goes to the
# "My Drive" of the same drive, whose name depends on the account's language.
_DRIVE_SHORTCUT_TARGETS = ".shortcut-targets-by-id"
_MY_DRIVE_NAMES = ("Meu Drive", "My Drive", "Mi unidad", "Mon Drive", "Meine Ablage", "Il mio Drive")


def _in_shortcut_container(folder: Path) -> bool:
    """`folder` sits directly in the `<id>` folder of a Drive shortcut, where
    nothing but the shared folder can be created."""
    return folder.parent.parent.name.lower() == _DRIVE_SHORTCUT_TARGETS


def _shortcut_target(lnk: Path) -> str | None:
    """The target of a Windows `.lnk` shortcut, as Windows itself gives it.
    On the Drive virtual drive the shortcut file does not open for reading
    (`Errno 22`), so reading the format directly does not work. `None` on
    failure."""
    if os.name != "nt":
        return None
    import subprocess

    # The path goes through an environment variable: none of it is read as
    # code. The output is UTF-8: PowerShell 5.1 would write in the OEM code
    # page and a path with an accent ("C:\Users\João\...") would come back
    # garbled.
    script = (
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
        "(New-Object -ComObject WScript.Shell).CreateShortcut($env:GCLAUDE_LNK).TargetPath"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            env={**os.environ, "GCLAUDE_LNK": str(lnk)},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    target = (result.stdout or "").strip()
    return target or None


def _my_drive_folder(shortcut_target: Path) -> Path | None:
    drive_root = shortcut_target.parent.parent.parent
    for name in _MY_DRIVE_NAMES:
        candidate = drive_root / name
        if candidate.is_dir():
            return candidate
    # "My Drive" mirrored in a local folder: the Drive's drive then holds
    # only the shortcut `Meu Drive.lnk` pointing at it.
    for name in _MY_DRIVE_NAMES:
        lnk = drive_root / f"{name}.lnk"
        if not lnk.exists():
            continue
        target = _shortcut_target(lnk)
        if target and Path(target).is_dir():
            return Path(target)
    return None


def suggest_output_folder(source: str) -> str | None:
    """`<parent>/<name>-AI`, or `-AI-2`, `-AI-3`... if it already exists and
    is not empty. For a Google Drive shared folder, the parent is
    "My Drive". `None` for a source that is not an absolute path, is a root,
    or is a shared folder on a drive with no recognisable "My Drive"."""
    origin = _normalize_folder(source)
    if origin is None or _is_root(origin):
        return None
    parent = origin.parent
    if _in_shortcut_container(origin):
        parent = _my_drive_folder(origin)
        if parent is None:
            return None
    base = f"{origin.name}-{OUTPUT_FOLDER_SUFFIX}"
    candidate = parent / base
    number = 2
    while not _is_free(candidate):
        candidate = parent / f"{base}-{number}"
        number += 1
    return str(candidate)


def check_new_project_folders(source: str, output: str) -> list:
    """Folder rules for the *creation* of a project. Kept out of
    `config._validate` on purpose (returns `ConfigErrorMessage`): that one
    runs every time a project is opened, and a project created by an older
    version with the output inside the source has to keep opening."""
    origin = _normalize_folder(source)
    destination = _normalize_folder(output)
    # Imported here, and by name: this module is copied alone to the elevated
    # sensor reader (`sensor_service.HELPER_MODULES`), which has no `config`,
    # and the test of that list looks for the file's relative imports.
    ConfigErrorMessage = importlib.import_module(f"{__package__}.config").ConfigErrorMessage

    errors: list = []
    if origin is None:
        errors.append(ConfigErrorMessage("config_error.output_not_absolute", {"path": source}))
    if destination is None:
        errors.append(ConfigErrorMessage("config_error.output_not_absolute", {"path": output}))
    if origin is None or destination is None:
        return errors

    if _is_root(origin):
        return [ConfigErrorMessage("config_error.source_is_drive_root", {"path": str(origin)})]

    if _same_folder(destination, origin):
        return [ConfigErrorMessage("config_error.output_same_as_source", {"path": str(destination)})]
    if is_inside_folder(destination, origin):
        return [ConfigErrorMessage("config_error.output_inside_source", {"path": str(destination)})]
    if is_inside_folder(origin, destination):
        return [ConfigErrorMessage("config_error.source_inside_output", {"path": str(destination)})]

    if not destination.exists() and _in_shortcut_container(destination):
        return [
            ConfigErrorMessage(
                "config_error.output_in_shortcut_container",
                {"path": str(destination), "suggestion": suggest_output_folder(str(origin)) or ""},
            )
        ]

    if destination.exists() and not (destination / PROJECT_DB_NAME).exists():
        if not destination.is_dir():
            return [ConfigErrorMessage("config_error.output_not_writable", {"path": str(destination)})]
        if not _is_free(destination):
            return [
                ConfigErrorMessage(
                    "config_error.output_not_empty",
                    {"path": str(destination), "suggestion": suggest_output_folder(str(origin)) or ""},
                )
            ]
    return []


def ensure_writable_folder(folder: str) -> bool:
    """Creates the folder (if missing) and proves it can be written to.
    Returns whether it was *created now*, so the caller can undo it if the
    rest fails. Raises `OSError` (no permission, missing drive, invalid
    name)."""
    path = Path(folder)
    created = not path.exists()
    path.mkdir(parents=True, exist_ok=True)
    proof = path / _WRITE_PROOF_NAME
    try:
        proof.write_text("", encoding="utf-8")
    except OSError:
        if created:
            _remove_if_empty(path)
        raise
    try:
        proof.unlink()
    except OSError:
        pass
    return created


def _remove_if_empty(path: Path) -> None:
    try:
        path.rmdir()  # only removes an empty folder
    except OSError:
        pass


# One write at a time per target file in this process. The temporary file has
# a name of its own per write, so two processes (a second server, the sensor
# helper) writing the same record never share one either: with a fixed
# `<name>.tmp` one of them would replace the target with the other's
# half-written text. The lock is per path, not global: a slow write to Google
# Drive does not hold every other record's write behind it.
_ATOMIC_WRITE_LOCKS: dict[str, threading.Lock] = {}
_ATOMIC_WRITE_LOCKS_GUARD = threading.Lock()
# On NTFS, `os.replace` over a file someone has open for reading (another
# route reading the catalog, the antivirus, the Drive client) raises
# `PermissionError`. Measured on a Google Drive mirror folder:
# 4 of 300 replaces. The reading lasts milliseconds: retrying for under a
# second settles it.
_REPLACE_RETRY_SECONDS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.5)


def _atomic_write_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(path))
    with _ATOMIC_WRITE_LOCKS_GUARD:
        return _ATOMIC_WRITE_LOCKS.setdefault(key, threading.Lock())


_STALE_TEMPORARY_SECONDS = 10 * 60


def _sweep_stale_temporaries(path: Path) -> None:
    """Removes the temporary files of `path` that a killed process left
    behind. The names are unique, so nothing else ever overwrites them, and
    in a synced folder they would be uploaded and stay for good. Only ones
    old enough that no write in progress can still own them."""
    limit = time.time() - _STALE_TEMPORARY_SECONDS
    try:
        with os.scandir(path.parent) as entries:
            prefix = path.name + "."
            for entry in entries:
                if entry.name.startswith(prefix) and entry.name.endswith(".tmp"):
                    with contextlib.suppress(OSError):
                        if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < limit:
                            os.unlink(entry.path)
    except OSError:
        return


def write_text_atomic(path: Path, text: str) -> None:
    """Writes to a temporary file beside the target, forces it to disk
    (`fsync`) and swaps it in with `os.replace`: a crash in the middle leaves
    the old file whole, never half a file nor an empty one. Used by the
    machine's JSON records and by the project lock."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    with _atomic_write_lock(path):
        _sweep_stale_temporaries(path)
        try:
            with open(temporary, "w", encoding="utf-8") as file:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            for wait in (*_REPLACE_RETRY_SECONDS, None):
                try:
                    os.replace(temporary, path)
                    return
                except PermissionError:
                    if wait is None:
                        raise
                    time.sleep(wait)
        finally:
            # Gone after a successful replace; left behind by any failure.
            with contextlib.suppress(OSError):
                temporary.unlink()


def sqlite_readonly_uri(path) -> str:
    """Read-only `file:` URI for `sqlite3.connect(..., uri=True)`, with the
    path escaped. Built by hand (`f"file:{path}"`), a `#` in a folder name
    would start a fragment: SQLite would open the truncated path *without*
    `mode=ro`, possibly creating an empty file; `%20` and the like would be
    decoded. A UNC path (`//server/folder`) becomes `file:////server/...`
    (empty authority), which is what SQLite accepts on Windows."""
    from urllib.parse import quote

    posix = Path(os.path.abspath(str(path))).as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    return "file://" + quote(posix, safe="/:") + "?mode=ro"
