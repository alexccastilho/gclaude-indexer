# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""What this computer left running or stored on a remote service, written down
before it is asked for and taken out only after it was deleted.

One small file per thing, in this computer's private folder, held with a lock
of the operating system while a run uses it. Two programs open at the same
time therefore never delete each other's machine, and the lock ends by itself
when the program that held it goes down.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from .paths import machine_local_folder

try:
    import msvcrt
except ImportError:  # the tests that need the lock run on Windows only
    msvcrt = None

COLAB, KAGGLE = "colab", "kaggle"
_NAME = re.compile(r"[A-Za-z0-9_-]{1,100}")
# Past the content, so that a locked file can still be read.
_LOCK_AT = 4096


def _folder() -> Path:
    return machine_local_folder() / "cloud" / "remote"


def _path(kind: str, name: str) -> Path:
    if kind not in (COLAB, KAGGLE) or not _NAME.fullmatch(name):
        raise ValueError(f"{kind} {name}")
    return _folder() / f"{kind}-{name}.txt"


def _lock(file) -> bool:
    if msvcrt is None:
        return True
    try:
        file.seek(_LOCK_AT)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


class Record:
    """Holds one entry. `forget` after the deletion; `release` leaves it for
    the next cleanup."""

    def __init__(self, kind: str, name: str):
        self._path = _path(kind, name)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self._path, "a+b")
        if not _lock(self._file):
            self._file.close()
            raise OSError("in use")
        os.fsync(self._file.fileno())

    def release(self) -> None:
        self._file.close()

    def forget(self) -> None:
        self._file.close()
        for _ in range(5):
            try:
                self._path.unlink(missing_ok=True)
                return
            except OSError:  # another program is looking at it right now
                time.sleep(0.1)


def names(kind: str) -> list[str]:
    """Everything written down, in use or not."""
    prefix = f"{kind}-"
    found = (path.stem.removeprefix(prefix) for path in sorted(_folder().glob(f"{prefix}*.txt")))
    return [name for name in found if _NAME.fullmatch(name)]


def clean(kind: str, delete) -> int:
    """`delete(name)` for each entry nobody is using; `False` from it keeps
    the entry. Returns how many are still there."""
    left = 0
    for name in names(kind):
        try:
            record = Record(kind, name)
        except OSError:
            continue  # another run is using it
        if delete(name):
            record.forget()
        else:
            record.release()
            left += 1
    return left


def abandoned(kind: str) -> int:
    return clean(kind, lambda _name: False)


def forget_all(kind: str) -> None:
    """The user says they were ended on the service's own site."""
    clean(kind, lambda _name: True)
