# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The account: one name and one password, the same on every computer of
the person.

The file sits beside the project list, in `<My Drive>/.gclaude-indexer/`,
so the account made on one computer is the account of the others. There is
no server to ask: the file travels with the Drive, and the strength of the
password is what protects it from someone who copies it. The password is
never stored, only its Argon2id hash.

Each computer also keeps a copy of the last account it saw. A Drive that
has not mounted yet must not look like "no account here", or the screen
would offer to create one to whoever opened it first.

Forgetting the password has one way out, on purpose without a back door:
closing the program, deleting `account.json` from the Drive folder and from
this computer's folder, and creating the account again.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import re
import threading
import unicodedata
import uuid as uuid_module
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import json_store, paths

ACCOUNT_FILE_NAME = "account.json"
FORMAT_VERSION = 1

MIN_PASSWORD_CHARS = 12
MAX_PASSWORD_BYTES = 1024
MAX_NAME_CHARS = 64

# RFC 9106's second recommended setting (64 MiB, 3 passes, 4 lanes), above
# the OWASP minimum for Argon2id. Written out instead of left to the
# library's defaults: a hash made today must cost the same after an update.
TIME_COST = 3
MEMORY_COST_KIB = 65536
PARALLELISM = 4

# How many different accounts one login is checked against. More than one
# only happens when two computers created an account before they synced.
_MAX_CANDIDATES = 4
_CONFLICT_COPY = re.compile(r"^account \(\d+\)\.json$", re.IGNORECASE)

# One hash at a time: each takes 64 MiB, and nothing here is in a hurry.
_HASHING = threading.Lock()
_WRITING = threading.Lock()


class AccountError(Exception):
    """A refusal the screen explains. `reason` is the i18n key suffix."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Account:
    uuid: str
    name: str
    password_hash: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Found:
    """What this computer can see. `exists`: some account file is there,
    readable or not — creating another is then never offered."""

    accounts: tuple[Account, ...]
    exists: bool
    unreadable: bool


def _hasher():
    from argon2 import PasswordHasher

    return PasswordHasher(time_cost=TIME_COST, memory_cost=MEMORY_COST_KIB, parallelism=PARALLELISM)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _same_name(a: str, b: str) -> bool:
    def fold(text: str) -> bytes:
        return unicodedata.normalize("NFKC", text).strip().casefold().encode("utf-8")

    return hmac.compare_digest(fold(a), fold(b))


# --- where the file is --------------------------------------------------------


def local_file() -> Path:
    return paths.machine_local_folder() / ACCOUNT_FILE_NAME


def _drive_folders() -> list[Path]:
    from . import drive_catalog

    if not drive_catalog.enabled():
        return []
    return [root / drive_catalog.CATALOG_FOLDER_NAME for root in drive_catalog.my_drive_folders()]


def _files_in(folder: Path) -> list[Path]:
    """The account file of a Drive folder and the copies Google Drive makes
    when two computers wrote it at the same time (`account (1).json`)."""
    found = []
    with contextlib.suppress(OSError):
        for entry in folder.iterdir():
            if entry.name.lower() == ACCOUNT_FILE_NAME or _CONFLICT_COPY.match(entry.name):
                found.append(entry)
    return sorted(found)


def _read(path: Path) -> Account | None:
    raw = json_store.read_json(path, None)
    if not isinstance(raw, dict):
        return None
    version = raw.get("version")
    if type(version) is not int or not 1 <= version <= FORMAT_VERSION:
        return None
    fields = [raw.get(key) for key in ("uuid", "name", "password_hash", "created_at", "updated_at")]
    if not all(isinstance(value, str) and value for value in fields):
        return None
    account = Account(*fields)
    if not account.password_hash.startswith("$argon2id$") or len(account.name) > MAX_NAME_CHARS:
        return None
    return account


def _write(path: Path, account: Account) -> bool:
    document = {
        "version": FORMAT_VERSION, "uuid": account.uuid, "name": account.name,
        "password_hash": account.password_hash, "created_at": account.created_at,
        "updated_at": account.updated_at,
    }
    try:
        paths.write_text_atomic(path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        return False
    return True


def _newest_of_each(accounts: list[Account]) -> list[Account]:
    newest: dict[str, Account] = {}
    for account in accounts:
        known = newest.get(account.uuid)
        if known is None or account.updated_at > known.updated_at:
            newest[account.uuid] = account
    return sorted(newest.values(), key=lambda account: account.created_at)


def find() -> Found:
    """The accounts a login is checked against. The Drive is the truth when
    it has one; this computer's copy only stands in while the Drive has
    none to show (not mounted yet, file not arrived)."""
    exists = unreadable = False
    on_drive: list[Account] = []
    for folder in _drive_folders():
        for path in _files_in(folder):
            exists = True
            account = _read(path)
            if account is None:
                unreadable = True
            else:
                on_drive.append(account)
    local: list[Account] = []
    path = local_file()
    with contextlib.suppress(OSError):
        if path.exists():
            exists = True
            account = _read(path)
            if account is None:
                unreadable = True
            else:
                local.append(account)
    accounts = _newest_of_each(on_drive) or local
    return Found(tuple(accounts[:_MAX_CANDIDATES]), exists, unreadable and not accounts)


def drive_already_in_use() -> bool:
    """A Drive that already holds this program's project list and no
    account: either the program is older than the login, or the account
    made on another computer has not arrived yet. The screen says so before
    it lets a second account be created."""
    from . import drive_catalog

    for folder in _drive_folders():
        with contextlib.suppress(OSError):
            if (folder / drive_catalog.CATALOG_FILE_NAME).exists():
                return True
    return False


# --- creating and checking ----------------------------------------------------


def check_name(name: str) -> str:
    name = unicodedata.normalize("NFKC", name or "").strip()
    if not name or len(name) > MAX_NAME_CHARS or any(unicodedata.category(c).startswith("C") for c in name):
        raise AccountError("name")
    return name


def check_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD_CHARS:
        raise AccountError("password_short")
    if len(password.encode("utf-8", "surrogatepass")) > MAX_PASSWORD_BYTES:
        raise AccountError("password_long")


def create(name: str, password: str) -> Account:
    """The first account. Refused when any account file is already there:
    looked at again here, under the lock, so two requests cannot both
    create."""
    name = check_name(name)
    check_password(password)
    with _HASHING:
        password_hash = _hasher().hash(password)
    now = utc_now()
    account = Account(uuid_module.uuid4().hex, name, password_hash, now, now)
    with _WRITING:
        if find().exists:
            raise AccountError("exists")
        _store_everywhere(account)
        if account not in find().accounts:
            # Nothing was written (folder read-only, disk full): saying
            # "created" would log the person in to an account that is gone
            # at the next start.
            raise AccountError("not_saved")
    return account


def verify(name: str, password: str) -> Account | None:
    """The account this name and password open, or `None`. Always costs
    one hash, whether the name exists or not, so the time taken says
    nothing; the caller gives one answer for every kind of failure."""
    from argon2.exceptions import Argon2Error, InvalidHashError

    if not isinstance(name, str) or not isinstance(password, str):
        return None
    too_long = len(password.encode("utf-8", "surrogatepass")) > MAX_PASSWORD_BYTES
    candidates = [account for account in find().accounts if _same_name(account.name, name)]
    hasher = _hasher()
    winner = None
    with _HASHING:
        if not candidates or too_long:
            hasher.hash("no such account" if not too_long else "too long")
            return None
        for account in candidates:
            try:
                if hasher.verify(account.password_hash, password):
                    winner = account
                    break
            except (Argon2Error, InvalidHashError):
                continue
    return winner


def adopt(account: Account) -> None:
    """After a login: this is the account, everywhere this computer can
    write. Its copy here is refreshed, a Drive folder that had another one
    or none gets it, and the copies left by a conflict are removed."""
    with _WRITING:
        _store_everywhere(account)


def _is_there(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return True


def _store_everywhere(account: Account) -> None:
    """A file in the Drive that is there and cannot be read is never
    touched: it may be half downloaded, or written by a newer version of
    the program on the other computer. Same rule as the project list."""
    if _read(local_file()) != account:
        _write(local_file(), account)
    for folder in _drive_folders():
        target = folder / ACCOUNT_FILE_NAME
        known = _read(target)
        if known is None and _is_there(target):
            continue
        if known != account and not _write(target, account):
            continue  # Drive read-only or offline: the copies stay
        for path in _files_in(folder):
            if _CONFLICT_COPY.match(path.name) and _read(path) is not None:
                with contextlib.suppress(OSError):
                    path.unlink()
