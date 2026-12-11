# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Sets follow Google Drive, like the project list does (`drive_catalog.py`).

A set (two or more projects in one Claude Project, `sets.py`) kept only on
the computer that created it would have to be created again on a second
computer, and a set deleted on one would stay on the other.

Inside each "My Drive", next to the project list:

    <My Drive>/.gclaude-indexer/sets.json
    {"version": 1,
     "sets": [{"uuid": ..., "name": ..., "created_at": ..., "updated_at": ...,
               "personal_instructions": ...,
               "members": [{"alias": ..., "folder": "<relative to My Drive>"}]}],
     "removed": ["<uuid>", ...]}

Rules, all applied without asking:

* A set is published only when every member is a project inside that same
  "My Drive": a project on a local disk means nothing on another computer.
* The newer `updated_at` (UTC) wins, on either side. Both computers belong
  to the same person, so their clocks are close enough for "which edit was
  the last one".
* A deletion is a mark (`removed`) and wins over any copy of the set. The
  identifier is random and never reused, so the mark never has to be undone.
  The computer that deleted keeps its own note of it and publishes it again
  if the Drive file ever goes back to an older version.
* A set created by hand on both computers before sets were synced (same
  name, same projects) becomes one set, not two.
* A member whose project was moved inside "My Drive" is found through the
  project list's own record of the move.
* A member whose project has not arrived on this computer yet is kept with
  its folder and no local id, and is resolved when the project appears.
* A file that cannot be read is never overwritten. Conflict copies the
  Drive client leaves (`sets (1).json`) are merged by the same rules.

Members are named by folder, not by project id: the id is each computer's
own handle (`catalog.py`).
"""

from __future__ import annotations

import re
import uuid as uuid_module
from pathlib import Path

from . import catalog, json_store, paths, sets

SETS_FILE_NAME = "sets.json"
FORMAT_VERSION = 1
_KNOWN_KEYS = ("version", "sets", "removed")
_CONFLICT_COPY = re.compile(r"^sets \(\d+\)\.json$", re.IGNORECASE)
_UUID = re.compile(r"[0-9a-f]{32}")
_UNREADABLE = object()


def _sets_file(root: Path) -> Path:
    from .drive_catalog import CATALOG_FOLDER_NAME

    return Path(root) / CATALOG_FOLDER_NAME / SETS_FILE_NAME


def _valid_set(item) -> bool:
    return (
        isinstance(item, dict) and isinstance(item.get("uuid"), str) and bool(_UUID.fullmatch(item["uuid"]))
        and isinstance(item.get("name"), str) and isinstance(item.get("members"), list)
    )


def _read_file(path: Path):
    try:
        exists = path.exists()
    except OSError:
        return _UNREADABLE
    if not exists:
        return {"sets": [], "removed": [], "extra": {}}
    raw = json_store.read_json(path, _UNREADABLE)
    if not isinstance(raw, dict):
        return _UNREADABLE
    version = raw.get("version")
    if type(version) is not int or not 1 <= version <= FORMAT_VERSION:
        return _UNREADABLE
    listed, removed = raw.get("sets", []), raw.get("removed", [])
    if not isinstance(listed, list) or not isinstance(removed, list):
        return _UNREADABLE
    return {
        "sets": [item for item in listed if _valid_set(item)],
        "removed": [r for r in removed if isinstance(r, str) and _UUID.fullmatch(r)],
        "extra": {key: value for key, value in raw.items() if key not in _KNOWN_KEYS},
    }


def _write_file(root: Path, document: dict) -> bool:
    path = _sets_file(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        json_store.write_json(path, {
            **document.get("extra", {}),
            "version": FORMAT_VERSION,
            "sets": document["sets"],
            "removed": document["removed"],
        })
    except OSError:
        return False
    return True


def _stamp(item: dict) -> str:
    value = item.get("updated_at")
    return value if isinstance(value, str) else ""


def _merge_conflict_copies(root: Path, document: dict) -> list[Path]:
    """Folds the readable conflict copies into `document`: every deletion
    mark is kept, and of two copies of a set the newer one stays."""
    folder = _sets_file(root).parent
    try:
        copies = sorted(p for p in folder.iterdir() if _CONFLICT_COPY.match(p.name) and p.is_file())
    except OSError:
        return []
    merged = []
    for copy in copies:
        other = _read_file(copy)
        if other is _UNREADABLE:
            continue
        document["removed"] = sorted(set(document["removed"]) | set(other["removed"]))
        by_uuid = {item["uuid"]: item for item in document["sets"]}
        for item in other["sets"]:
            mine = by_uuid.get(item["uuid"])
            if mine is None or _stamp(item) > _stamp(mine):
                by_uuid[item["uuid"]] = item
        document["sets"] = list(by_uuid.values())
        merged.append(copy)
    return merged


def _drive_members(entry: sets.SetEntry, root: Path, listed_here: bool = False) -> list[dict] | None:
    """The members as the Drive file names them, or `None` when one of them
    is not a project inside this "My Drive" (the set is then local only).

    `listed_here`: this "My Drive" already lists the set. Only then may a
    member whose project is not on this computer keep the folder it was
    published with: that folder is relative to the "My Drive" it came
    from, and means nothing in another one."""
    from .drive_catalog import _relative

    members = []
    for member in entry.members:
        project = catalog.find_member(member.project_id, member.project_created_at) if member.project_id else None
        if project is not None:
            # On this computer: in this "My Drive" or not. A project moved
            # to a local disk makes the set local again.
            relative = _relative(project.output_folder, root)
        else:
            relative = (member.drive_folder or None) if listed_here else None
        if relative is None:
            return None
        members.append({"alias": member.alias, "folder": relative})
    return members if len(members) >= 2 else None


def _local_members(item: dict, root: Path) -> list[sets.SetMember]:
    """The Drive file's members resolved to this computer's project list."""
    by_folder = {
        paths.folder_key(entry.resolved_output_folder(catalog.catalog_folder())): entry
        for entry in catalog.list_projects()
    }
    members = []
    for raw in item["members"]:
        if not isinstance(raw, dict) or not isinstance(raw.get("folder"), str):
            continue
        relative = raw["folder"]
        try:
            folder = paths.resolve_within(root, relative)
        except (ValueError, OSError):
            continue  # a path that leaves "My Drive" is not ours
        project = by_folder.get(paths.folder_key(folder)) or _moved_project(root, relative, by_folder)
        members.append(sets.SetMember(
            project_id=project.id if project is not None else 0,
            alias=str(raw.get("alias") or ""),
            project_created_at=project.created_at if project is not None else "",
            drive_folder=relative,
        ))
    return members


def _moved_project(root: Path, relative: str, by_folder: dict):
    """The project that used to be at `relative`, by the project list's
    record of where it went."""
    from . import drive_catalog

    document = drive_catalog._read(root)
    if not isinstance(document, dict):
        return None
    target = drive_catalog._moved_target(document, relative)
    if target is None:
        return None
    try:
        return by_folder.get(paths.folder_key(paths.resolve_within(root, target)))
    except (ValueError, OSError):
        return None


def _same_set(entry: sets.SetEntry, members: list[dict], item: dict) -> bool:
    from .drive_catalog import _fold

    theirs = {_fold(m["folder"]) for m in item["members"] if isinstance(m, dict) and isinstance(m.get("folder"), str)}
    return (
        entry.name.strip().lower() == item["name"].strip().lower()
        and {_fold(m["folder"]) for m in members} == theirs
    )


def _join_twins(root: Path, local: list[sets.SetEntry], document: dict, fresh: set[str]) -> None:
    """A local set that got its identity in this pass and is the same set as
    one on the Drive (created by hand on both computers) takes the Drive's
    identity. The Drive's text wins, unless only the local one has any."""
    taken = {entry.uuid for entry in local}
    for entry in local:
        if entry.uuid not in fresh:
            continue
        members = _drive_members(entry, root)
        if members is None:
            continue
        twin = next(
            (item for item in document["sets"] if item["uuid"] not in taken and _same_set(entry, members, item)), None,
        )
        if twin is None:
            continue
        fresh.discard(entry.uuid)
        entry.uuid = twin["uuid"]
        taken.add(entry.uuid)
        if str(twin.get("personal_instructions") or "").strip() or not entry.personal_instructions.strip():
            entry.updated_at = ""  # the Drive's copy is taken as it is


def _as_drive(entry: sets.SetEntry, members: list[dict]) -> dict:
    return {
        "uuid": entry.uuid, "name": entry.name, "created_at": entry.created_at,
        "updated_at": entry.updated_at, "personal_instructions": entry.personal_instructions,
        "members": members,
    }


def _synchronize_root(root: Path, local: list[sets.SetEntry], tombstones: set[str], fresh: set[str]) -> bool:
    """One pass over one "My Drive". Changes `local` in place and returns
    whether it changed. `fresh`: the sets that got their identity just now."""
    document = _read_file(_sets_file(root))
    if document is _UNREADABLE:
        return False
    merged_copies = _merge_conflict_copies(root, document)
    drive_changed = bool(merged_copies)
    local_changed = False

    # Deletions made here reach the Drive; deletions on the Drive reach here.
    marks = set(document["removed"])
    if tombstones - marks:
        marks |= tombstones
        drive_changed = True
    kept = [item for item in document["sets"] if item["uuid"] not in marks]
    if len(kept) != len(document["sets"]):
        drive_changed = True
    document["sets"], document["removed"] = kept, sorted(marks)
    before = len(local)
    local[:] = [entry for entry in local if entry.uuid not in marks]
    local_changed = local_changed or len(local) != before

    if fresh:
        _join_twins(root, local, document, fresh)
    by_uuid = {entry.uuid: entry for entry in local}
    listed = {item["uuid"]: index for index, item in enumerate(document["sets"])}

    for item in list(document["sets"]):
        mine = by_uuid.get(item["uuid"])
        if mine is None:
            members = _local_members(item, root)
            if len(members) < 2:
                continue
            local.append(sets.SetEntry(
                id=max((entry.id for entry in local), default=0) + 1, name=item["name"],
                members=sets.unique_aliases(members),
                personal_instructions=str(item.get("personal_instructions") or ""),
                created_at=str(item.get("created_at") or ""), uuid=item["uuid"], updated_at=_stamp(item),
            ))
            local_changed = True
        elif _stamp(item) > mine.updated_at:
            mine.name = item["name"]
            mine.personal_instructions = str(item.get("personal_instructions") or "")
            mine.members = sets.unique_aliases(_local_members(item, root))
            mine.updated_at = _stamp(item)
            local_changed = True
        elif mine.updated_at > _stamp(item):
            members = _drive_members(mine, root, listed_here=True)
            if members is not None:
                document["sets"][listed[item["uuid"]]] = _as_drive(mine, members)
                drive_changed = True
        elif any(member.project_id == 0 and member.drive_folder for member in mine.members):
            # Same edit on both sides; a project that had not arrived yet
            # may be here now.
            resolved = sets.unique_aliases(_local_members(item, root))
            if [m.project_id for m in resolved] != [m.project_id for m in mine.members]:
                mine.members = resolved
                local_changed = True

    for entry in local:
        if entry.uuid in listed:
            continue
        members = _drive_members(entry, root)
        if members is not None:
            document["sets"].append(_as_drive(entry, members))
            drive_changed = True

    if drive_changed and not _write_file(root, document):
        return local_changed
    for copy in merged_copies:
        try:
            copy.unlink()
        except OSError:
            pass
    return local_changed


def synchronize(roots: list[Path]) -> bool:
    """Brings this computer's sets and each "My Drive" file to the same
    state. Returns whether the local sets changed. Called by
    `drive_catalog.synchronize`, after the project list, under its lock."""
    local = sets.list_sets()
    fresh: set[str] = set()
    for entry in local:
        # A set saved before sets had an identity gets one here, once.
        if not entry.uuid:
            entry.uuid = uuid_module.uuid4().hex
            entry.updated_at = entry.updated_at or sets.utc_now()
            fresh.add(entry.uuid)
    changed = bool(fresh)
    tombstones = set(sets.removed_uuids())
    for root in roots:
        changed = _synchronize_root(Path(root), local, tombstones, fresh) or changed
    if changed:
        sets.replace_all(local)
    return changed
