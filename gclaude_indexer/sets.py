# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Sets: two or more projects in a single Claude Project.

A set is a named selection of projects from the catalog, each with an
alias, plus the text the person already uses as the Project's instructions.
`combined_package.py` reads the set and builds the package with the names
prefixed by the alias (`atas__index.md`), so that two collections do not
collide in the same Project.

The set lives in `sets.json` in the machine's local folder, not inside any
project: a collection can belong to several sets. A set whose projects are
all in the same "My Drive" is published there and shows up on the other
computers of the same account (`drive_sets.py`).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field, fields
import uuid as uuid_module
from datetime import datetime, timezone
from pathlib import Path

from . import json_store
from .paths import machine_local_folder

SETS_FILE_NAME = "sets.json"

# Alias for a name that leaves nothing usable ("***", "???").
DEFAULT_ALIAS = "acervo"


@dataclass
class SetMember:
    project_id: int
    alias: str
    # The `created_at` stamp of the catalog entry when the project joined
    # the set. The id is not an identity: the catalog gives a new project
    # the id of a deleted one and renumbers ids that collide. The folder
    # move and the renumbering do not touch the stamp
    # (`catalog.find_member`). Empty in a set saved without it: the id is
    # what counts.
    project_created_at: str = ""
    # Where the project is inside "My Drive", as the set was published
    # there (`drive_sets.py`). Lets a member whose project has not arrived
    # on this computer yet (`project_id` 0) be found when it does.
    drive_folder: str = ""


@dataclass
class SetEntry:
    id: int
    name: str
    members: list[SetMember] = field(default_factory=list)
    personal_instructions: str = ""
    created_at: str = ""
    # The set's identity across computers and when it last changed
    # (UTC). `id` stays a local handle for the URL.
    uuid: str = ""
    updated_at: str = ""


def sets_path() -> Path:
    return machine_local_folder() / SETS_FILE_NAME


def propose_alias(name: str, taken: set[str]) -> str:
    """An alias that is safe as a file name and unique among `taken`.

    Lower case, no accents, and any run that is not a letter or a digit
    becomes a hyphen (`Diretoria / Região Sul` → `diretoria-regiao-
    sul`): the alias becomes a file name prefix in the ZIP and in the
    combined folder, and has to be valid on Windows, on Drive and in the
    Project. A collision gets `-2`, `-3`...
    """
    decomposed = unicodedata.normalize("NFKD", name)
    base = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
    base = re.sub(r"[^a-z0-9]+", "-", base).strip("-") or DEFAULT_ALIAS
    candidate = base
    n = 2
    while candidate in taken:
        candidate = f"{base}-{n}"
        n += 1
    return candidate


def unique_aliases(members: list[SetMember]) -> list[SetMember]:
    """The same members with normalized aliases and no repeats, in the given
    order. Applies to what comes from the form and to what comes from the
    file: two `atas` in the same set would give two `atas__index.md` in the
    ZIP."""
    used: set[str] = set()
    result = []
    for member in members:
        alias = propose_alias(member.alias, used)
        used.add(alias)
        result.append(SetMember(
            project_id=int(member.project_id), alias=alias, project_created_at=member.project_created_at,
            drive_folder=member.drive_folder,
        ))
    return result


def _read() -> list[SetEntry]:
    """The saved sets, tolerating anything that is not what we wrote (same
    criterion as the catalog)."""
    data = json_store.read_json(sets_path(), [])
    if not isinstance(data, list):
        return []

    known = {item.name for item in fields(SetEntry)} - {"members"}
    entries: list[SetEntry] = []
    for item in data:
        if not isinstance(item, dict) or "id" not in item or "name" not in item:
            continue
        raw_members = item.get("members") or []
        try:
            members = [
                SetMember(
                    project_id=int(m["project_id"]), alias=str(m.get("alias", "")),
                    project_created_at=str(m.get("project_created_at") or ""),
                    drive_folder=str(m.get("drive_folder") or ""),
                )
                for m in raw_members if isinstance(m, dict) and "project_id" in m
            ]
            entry = SetEntry(**{k: v for k, v in item.items() if k in known}, members=unique_aliases(members))
        except (TypeError, ValueError):
            continue
        entries.append(entry)
    return entries


def _write(entries: list[SetEntry]) -> None:
    json_store.write_json(sets_path(), [asdict(e) for e in entries])


def list_sets() -> list[SetEntry]:
    return _read()


def find_set(set_id: int) -> SetEntry | None:
    for entry in _read():
        if entry.id == set_id:
            return entry
    return None


REMOVED_FILE_NAME = "sets_removed.json"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def removed_uuids() -> list[str]:
    """Sets deleted on this computer. Kept for good and published to every
    "My Drive" (`drive_sets.py`): a Drive file that goes back to an older
    version must not bring a deleted set back."""
    data = json_store.read_json(machine_local_folder() / REMOVED_FILE_NAME, [])
    return [item for item in data if isinstance(item, str)] if isinstance(data, list) else []


def set_removed_uuids(values: list[str]) -> None:
    json_store.write_json(machine_local_folder() / REMOVED_FILE_NAME, sorted(set(values)))


def member_label(member: SetMember) -> str:
    """What to call a member whose project is not on this computer."""
    folder = member.drive_folder.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return folder or f"#{member.project_id}"


def replace_all(entries: list[SetEntry]) -> None:
    """Writes the whole list as given: for `drive_sets.py`, which brings
    what the other computer changed and must not stamp it as changed here."""
    _write(sorted(entries, key=lambda e: e.id))


def save_set(entry: SetEntry) -> SetEntry:
    """Saves the set and returns it with an id (a new one when 0), a creation
    date and unique aliases. An id that already exists is replaced."""
    entries = _read()
    entry.members = unique_aliases(entry.members)
    if entry.id <= 0:
        entry.id = max((e.id for e in entries), default=0) + 1
    if not entry.created_at:
        entry.created_at = datetime.now().isoformat(timespec="seconds")
    if not entry.uuid:
        entry.uuid = uuid_module.uuid4().hex
    entry.updated_at = utc_now()
    remaining = [e for e in entries if e.id != entry.id]
    remaining.append(entry)
    remaining.sort(key=lambda e: e.id)
    _write(remaining)
    return entry


def remove_set(set_id: int) -> None:
    entries = _read()
    gone = [e.uuid for e in entries if e.id == set_id and e.uuid]
    _write([e for e in entries if e.id != set_id])
    if gone:
        set_removed_uuids(removed_uuids() + gone)
