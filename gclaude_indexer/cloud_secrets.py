# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The keys of the cloud engines, encrypted for this Windows user (DPAPI).

They live in this computer's private folder (`paths.machine_local_folder`),
never in the project or in Google Drive: another computer cannot decrypt
them, so each one has its own. A key is never shown again, logged or put in
an address.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

from .paths import machine_local_folder

GEMINI_KEY = "gemini"
NVIDIA_KEY = "nvidia"
KAGGLE_TOKEN = "kaggle"  # noqa: S105 (a file name)
OPENROUTER_KEY = "openrouter"
COLAB_CLIENT = "colab-client"
COLAB_TOKEN = "colab-token"  # noqa: S105 (a file name)
_NAMES = frozenset({GEMINI_KEY, NVIDIA_KEY, KAGGLE_TOKEN, OPENROUTER_KEY, COLAB_CLIENT, COLAB_TOKEN})
_NO_WINDOW = 1  # CRYPTPROTECT_UI_FORBIDDEN


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def _dpapi(function: str, data: bytes) -> bytes:
    if sys.platform != "win32":
        raise OSError("the keys can only be kept on Windows")
    source = _Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    target = _Blob()
    call = getattr(ctypes.windll.crypt32, function)
    if not call(ctypes.byref(source), None, None, None, None, _NO_WINDOW, ctypes.byref(target)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(target.data, ctypes.c_void_p))


def _path(name: str) -> Path:
    if name not in _NAMES:
        raise ValueError(name)
    return machine_local_folder() / "cloud" / f"{name}.bin"


def save(name: str, value: str) -> None:
    path = _path(name)
    encrypted = _dpapi("CryptProtectData", value.encode("utf-8"))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(encrypted)
    temporary.replace(path)


def load(name: str) -> str | None:
    """The secret, or `None` when there is none here or it was encrypted by
    another user or computer: both mean "enter it on this computer"."""
    try:
        return _dpapi("CryptUnprotectData", _path(name).read_bytes()).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def remove(name: str) -> None:
    _path(name).unlink(missing_ok=True)
