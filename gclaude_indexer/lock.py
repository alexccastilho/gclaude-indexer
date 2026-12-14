# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Cross-machine database lock (spec section 11.3).

When a project is opened, creates `project.lock` (in the output folder,
alongside `project.db`) with the machine name, the user and the time —
updated every minute (heartbeat) while the application is open. Finding a
lock from another machine less than 10 minutes old, refuses to open and
explains which machine is using it. A lock older than that is considered
abandoned and can only be taken over with the user's explicit confirmation.
The lock is removed on close.
"""

from __future__ import annotations

import getpass
import json
import logging
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .paths import folder_key, machine_local_folder, resolved_folder, write_text_atomic

_log = logging.getLogger(__name__)

LOCK_FILE_NAME = "project.lock"
MINUTES_UNTIL_ABANDONED = 10
HEARTBEAT_INTERVAL_S = 60
# The lock is let go this long after the last sign of use (see
# `LockManager`). Five minutes, not one: a browser throttles the timers of
# a tab in the background to about one a minute, and a computer under
# load answers late.
IDLE_RELEASE_S = 5 * 60
_UNREADABLE = "unreadable"
_INSTALLATION_ID = re.compile(r"[0-9a-f]{32}")


@dataclass
class LockInfo:
    machine: str
    user: str
    created_at: str
    updated_at: str
    # `installation_id()` of whoever wrote it; empty in a lock written by an
    # older version, which is then recognised by machine name.
    owner: str = ""


@dataclass
class LockCheckResult:
    # "blocked" and "abandoned" are compared by equality in
    # `web/project_access.py` and `web/routes_relocation.py` to decide which
    # HTTP error to raise, same hazard as the step-status chain in
    # `step_state.py`. "free" and "same_machine" are never compared, only
    # shown in `message` or asserted directly in tests.
    status: str  # "free" | "same_machine" | "blocked" | "abandoned"
    trava: LockInfo | None
    # Translation key plus its parameters, never rendered text: `check_lock()`
    # runs before any request-scoped language is known, and the three lock
    # screens have to read in the interface's language like everything else
    # (user requirement 3). Same shape `config.py` uses for validation
    # errors and `events.py` for the log.
    message_key: str
    message_params: dict[str, object] = field(default_factory=dict)


def machine_identity() -> tuple[str, str]:
    return socket.gethostname(), getpass.getuser()


class LockLostError(Exception):
    """Another installation's lock is where ours was: it took the project
    over. Nothing here may write to the project any more."""


_INSTALLATION_FILE_NAME = "installation_id"
_installation_ids: dict[str, str] = {}
_installation_guard = threading.Lock()


def installation_id() -> str:
    """A random identifier of this installation, kept in the machine's local
    folder. Two computers can share a name (a reinstalled image, a default
    such as DESKTOP-ABC); telling them apart by name alone would let both
    write. If the file cannot be kept, the identifier lasts for this process:
    a lock left by an earlier session then reads as another machine's, which
    is the safe side."""
    folder = machine_local_folder()
    key = str(folder)
    with _installation_guard:
        known = _installation_ids.get(key)
        if known:
            return known
        path = folder / _INSTALLATION_FILE_NAME
        value = ""
        try:
            value = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            value = ""
        if not _INSTALLATION_ID.fullmatch(value):
            value = secrets.token_hex(16)
            try:
                write_text_atomic(path, value)
            except OSError:
                _log.warning("could not keep the installation identifier in %s", folder)
        _installation_ids[key] = value
        return value


def is_ours(lock: LockInfo) -> bool:
    """Whether this installation wrote the lock. One written without the
    identifier (by an older version) is recognised by machine name."""
    if lock.owner:
        return lock.owner == installation_id()
    return lock.machine == machine_identity()[0]


def lock_path(output_folder) -> Path:
    return Path(output_folder) / LOCK_FILE_NAME


def _load(output_folder) -> LockInfo | str | None:
    """The lock, `None` when there is no file, or `_UNREADABLE` when a file
    is there and cannot be understood (half synced, or written by something
    else). The two are not the same: no file means free, an unreadable file
    means someone may be there."""
    path = lock_path(output_folder)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        return _UNREADABLE
    try:
        data = json.loads(text)
        # Unknown keys are ignored, so a lock written by a later version
        # still reads.
        machine, owner = str(data["machine"]), str(data.get("owner") or "")
        tagged = _MACHINE_WITH_OWNER.fullmatch(machine)
        if tagged:
            machine, owner = tagged.group(1), tagged.group(2)
        return LockInfo(
            machine=machine, user=str(data["user"]),
            created_at=str(data["created_at"]), updated_at=str(data["updated_at"]), owner=owner,
        )
    except (json.JSONDecodeError, TypeError, KeyError, AttributeError):
        return _UNREADABLE


def read_lock(output_folder) -> LockInfo | None:
    """The lock in the folder, or `None` when there is none or it cannot be
    read. To tell those two apart, use `check_lock`."""
    lock = _load(output_folder)
    return lock if isinstance(lock, LockInfo) else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _age(stamp: str) -> timedelta:
    """How long ago `stamp` was. Locks written by older versions carry local
    time with no offset; they are read as this machine's local time, which
    is what those versions compare them with."""
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return timedelta.max
    if moment.tzinfo is None:
        return datetime.now() - moment
    return datetime.now(timezone.utc) - moment


# The file keeps the four keys of the first lock format, with the installation
# identifier carried inside `machine` ("NAME#identifier"; a Windows computer
# name cannot contain "#"). A program that knows only that format rebuilds the lock from the keys as
# they are: with a fifth key it fails, takes the failure for "no lock" and
# opens the project for writing beside the computer holding it. With four
# keys it reads the lock and, the machine name never matching its own,
# keeps out.
_MACHINE_WITH_OWNER = re.compile(r"(.*)#([0-9a-f]{32})")


def _write(output_folder, lock: LockInfo) -> None:
    machine = f"{lock.machine}#{lock.owner}" if lock.owner else lock.machine
    write_text_atomic(lock_path(output_folder), json.dumps({
        "machine": machine, "user": lock.user, "created_at": lock.created_at, "updated_at": lock.updated_at,
    }, ensure_ascii=False))


def create_lock(output_folder) -> LockInfo:
    machine, user = machine_identity()
    now = _now()
    lock = LockInfo(machine=machine, user=user, created_at=now, updated_at=now, owner=installation_id())
    _write(output_folder, lock)
    return lock


def refresh_lock(output_folder, lock: LockInfo) -> LockInfo:
    """Heartbeat: updates only `updated_at`, keeping the rest. Raises
    `LockLostError`, without writing, when another installation's lock is in
    the folder now. A missing or unreadable file is written again: the Drive
    client can hide the file for a moment, and that is not a take-over. A
    missing *folder* is another matter (moved from outside, or the drive went
    away): writing would bring it back holding nothing but the lock, so it
    raises `FileNotFoundError`."""
    if not Path(output_folder).is_dir():
        raise FileNotFoundError(str(output_folder))
    current = _load(output_folder)
    if isinstance(current, LockInfo) and not is_ours(current):
        raise LockLostError(str(output_folder))
    updated = LockInfo(
        machine=lock.machine, user=lock.user, created_at=lock.created_at,
        updated_at=_now(), owner=lock.owner or installation_id(),
    )
    _write(output_folder, updated)
    return updated


def keep_alive_for(*folders, interval_s: float = HEARTBEAT_INTERVAL_S):
    """A function to call often during a long job on `folders` that runs
    with no `LockManager` heartbeat (a folder move: the lock file travels
    with the folder). At most once per `interval_s` it renews this
    installation's lock wherever it is now. It never creates a lock and
    never touches another installation's: finding one raises
    `LockLostError`, because the other computer took the project over and
    the job must stop. A write that fails waits for the next call."""
    last = [time.monotonic()]

    def tick() -> None:
        now = time.monotonic()
        if now - last[0] < interval_s:
            return
        last[0] = now
        for folder in folders:
            try:
                current = _load(folder)
            except OSError:
                continue
            if not isinstance(current, LockInfo):
                continue
            if not is_ours(current):
                raise LockLostError(str(folder))
            try:
                refresh_lock(folder, current)
            except OSError:
                continue

    return tick


def remove_lock(output_folder) -> bool:
    """Removes the lock if it is this installation's. Another machine's lock
    stays where it is, and so does a file that cannot be read: it may be
    theirs, half synced. `True` when no lock of ours is left."""
    current = _load(output_folder)
    if current is None:
        return True
    if not isinstance(current, LockInfo) or not is_ours(current):
        return False
    lock_path(output_folder).unlink(missing_ok=True)
    return True


def check_lock(output_folder) -> LockCheckResult:
    lock = _load(output_folder)
    if lock is None:
        return LockCheckResult("free", None, "lock.free")

    if not isinstance(lock, LockInfo):
        # Decided by the file's own date: recent means someone is writing it
        # (or the sync is half way); old means it was left behind.
        try:
            age = timedelta(seconds=max(time.time() - lock_path(output_folder).stat().st_mtime, 0))
        except OSError:
            age = timedelta(0)
        minutes = int(age.total_seconds() // 60)
        if age < timedelta(minutes=MINUTES_UNTIL_ABANDONED):
            return LockCheckResult(
                "blocked", None, "lock.unreadable_recent",
                {"machine": "?", "minutes": minutes, "timeout": MINUTES_UNTIL_ABANDONED},
            )
        return LockCheckResult("abandoned", None, "lock.unreadable_old", {"machine": "?", "minutes": minutes})

    if is_ours(lock):
        return LockCheckResult(
            "same_machine", lock, "lock.same_machine", {"machine": lock.machine},
        )

    age = _age(lock.updated_at)
    minutes = max(int(min(age, timedelta(days=3650)).total_seconds() // 60), 0)

    if age < timedelta(minutes=MINUTES_UNTIL_ABANDONED):
        return LockCheckResult(
            "blocked", lock, "lock.blocked",
            {"machine": lock.machine, "user": lock.user, "minutes": minutes,
             "timeout": MINUTES_UNTIL_ABANDONED},
        )

    return LockCheckResult(
        "abandoned", lock, "lock.abandoned",
        {"machine": lock.machine, "user": lock.user, "minutes": minutes},
    )


class LockManager:
    """Keeps, for the server process, the lock of each project opened in
    this session — and the heartbeat that refreshes it every minute while
    the project is in use (spec section 11.3).

    "in use" means a screen of the project open in the browser
    (each screen asks the server every minute, see `base.html`), a request
    being answered, or a step running in the background (`keep_alive`).
    The server goes on living after the browser is closed (it has no
    window): a lock refreshed for as long as the server lives would show
    the other computer "in use, last activity 1 minute ago" forever. So
    once nothing uses the project for `IDLE_RELEASE_S`, the lock is
    removed and the project is free elsewhere; the next screen opened here
    takes it again, through the same check as the first time."""

    def __init__(
        self,
        heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S,
        idle_release_s: float = IDLE_RELEASE_S,
        keep_alive=None,
    ):
        self._interval = heartbeat_interval_s
        self._idle_release_s = idle_release_s
        self._keep_alive = keep_alive
        self._on_lost = None
        self._locks: dict[str, LockInfo] = {}
        self._last_use: dict[str, float] = {}
        self._in_use: dict[str, int] = {}
        # `folder_key` of each stored key: the same folder spelled another
        # way (`H:` and `h:`; on Google Drive the typed case survives
        # `resolve()`) is found under the key it was first stored with.
        self._folder_keys: dict[str, str] = {}
        self._internal_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    @staticmethod
    def _key(output_folder) -> str:
        return resolved_folder(output_folder)

    def _lookup(self, output_folder) -> tuple[str, str]:
        """`(key, folder_key)`, computed outside the internal lock (both
        read the disk, and on Google Drive that can take a while)."""
        key = self._key(output_folder)
        return key, folder_key(key)

    def _stored(self, key: str, compare: str) -> str:
        """The key this folder is already stored under, compared by
        `folder_key`; a new folder keeps its own spelling. Called with the
        internal lock held."""
        stored = self._folder_keys.get(key)
        if stored is None:
            for known, known_compare in self._folder_keys.items():
                if known_compare == compare:
                    return known
            self._folder_keys[key] = compare
        return key

    def set_keep_alive(self, keep_alive) -> None:
        """`keep_alive(output_folder) -> bool`: whether work the browser
        does not see (a step running in the background) still needs the
        project."""
        self._keep_alive = keep_alive

    def set_on_lost(self, on_lost) -> None:
        """`on_lost(output_folder)`: called from the heartbeat when another
        installation's lock replaced ours, so the server stops every step
        and operation on the project and closes its connections."""
        self._on_lost = on_lost

    def is_open(self, output_folder) -> bool:
        key, compare = self._lookup(output_folder)
        with self._internal_lock:
            return self._stored(key, compare) in self._locks

    def touch(self, output_folder) -> None:
        """Records that the project is being used now."""
        key, compare = self._lookup(output_folder)
        with self._internal_lock:
            key = self._stored(key, compare)
            if key in self._locks:
                self._last_use[key] = time.monotonic()

    def begin_use(self, output_folder) -> None:
        """A request is working on the project: the lock stays while it
        lasts, however long (an import of over a hundred thousand items takes minutes)."""
        key, compare = self._lookup(output_folder)
        with self._internal_lock:
            key = self._stored(key, compare)
            self._in_use[key] = self._in_use.get(key, 0) + 1
            self._last_use[key] = time.monotonic()

    def end_use(self, output_folder) -> None:
        key, compare = self._lookup(output_folder)
        with self._internal_lock:
            key = self._stored(key, compare)
            count = self._in_use.get(key, 0) - 1
            if count > 0:
                self._in_use[key] = count
            else:
                self._in_use.pop(key, None)
            self._last_use[key] = time.monotonic()

    def open(self, output_folder) -> LockInfo:
        key, compare = self._lookup(output_folder)
        with self._internal_lock:
            key = self._stored(key, compare)
            if key not in self._locks:
                self._locks[key] = create_lock(output_folder)
                self._ensure_thread()
            self._last_use[key] = time.monotonic()
            return self._locks[key]

    def take_over(self, output_folder) -> LockInfo:
        """Replaces an abandoned lock with a new one from this machine —
        should only be called after the user's explicit confirmation."""
        key, compare = self._lookup(output_folder)
        with self._internal_lock:
            key = self._stored(key, compare)
            self._locks[key] = create_lock(output_folder)
            self._last_use[key] = time.monotonic()
            self._ensure_thread()
            return self._locks[key]

    def close(self, output_folder) -> None:
        key, compare = self._lookup(output_folder)
        with self._internal_lock:
            key = self._stored(key, compare)
            if key in self._locks:
                remove_lock(output_folder)
                del self._locks[key]
            self._last_use.pop(key, None)

    def forget(self, output_folder) -> None:
        """Stops looking after this folder's lock **without deleting the
        file**: the folder move (`relocation.py`) takes `project.lock` along,
        and the heartbeat must not write it again in the old place in the
        middle of the move."""
        key, compare = self._lookup(output_folder)
        with self._internal_lock:
            key = self._stored(key, compare)
            self._locks.pop(key, None)
            self._last_use.pop(key, None)

    def close_all(self) -> None:
        self._stop.set()
        with self._internal_lock:
            for folder in list(self._locks):
                remove_lock(folder)
            self._locks.clear()
            self._last_use.clear()

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
            self._thread.start()

    def _still_needed(self, folder: str, now: float) -> bool:
        if self._in_use.get(folder, 0) > 0:
            return True
        if now - self._last_use.get(folder, now) < self._idle_release_s:
            return True
        if self._keep_alive is not None:
            try:
                return bool(self._keep_alive(folder))
            except Exception:
                return True  # in doubt, keep the lock: two writers is the worse failure
        return False

    def heartbeat(self) -> None:
        """One beat: refreshes the lock of the projects in use and removes
        the others'."""
        # The lock file is written *outside* the internal lock. The
        # write goes to Google Drive (close to a second), and every request
        # of every screen would wait behind it in `is_open`/`begin_use`. The
        # refreshed entry only replaces the one it came from: a project
        # closed or reopened in the meantime keeps what that action left.
        now = time.monotonic()
        with self._internal_lock:
            snapshot = list(self._locks.items())
        for folder, lock in snapshot:
            if self._still_needed(folder, now):
                try:
                    refreshed = refresh_lock(folder, lock)
                except LockLostError:
                    with self._internal_lock:
                        if self._locks.get(folder) is lock:
                            del self._locks[folder]
                            self._last_use.pop(folder, None)
                    _log.warning("the lock of %s was taken over by another computer", folder)
                    if self._on_lost is not None:
                        try:
                            self._on_lost(folder)
                        except Exception:
                            _log.exception("could not stop the work on %s after losing its lock", folder)
                    continue
                except OSError:
                    # The folder is gone (moved, or the drive went away): a
                    # failure here must not kill the thread of every lock.
                    continue
                with self._internal_lock:
                    if self._locks.get(folder) is lock:
                        self._locks[folder] = refreshed
                continue
            with self._internal_lock:
                if self._locks.get(folder) is not lock or self._in_use.get(folder, 0) > 0:
                    continue
                try:
                    remove_lock(folder)
                except OSError:
                    # Drive is holding the file. An exception leaving here
                    # would kill the thread, and no lock would be refreshed
                    # after that: another machine would see the project as
                    # abandoned. The entry stays: the next beat tries to
                    # release it again.
                    _log.warning("could not release the lock of %s; retrying on the next beat", folder)
                    continue
                del self._locks[folder]
                self._last_use.pop(folder, None)

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.heartbeat()
            except Exception:
                # A beat that fails must not end the loop: without it, the
                # locks of every project stop being refreshed.
                _log.exception("lock heartbeat failed; trying again on the next beat")
