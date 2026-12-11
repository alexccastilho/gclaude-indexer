# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The Windows recycle bin, for the files nothing can generate again.

Deleting a project with its files removes the database and the classified
items. Everything else in the output folder can be produced again from the
source; these two cannot (the items cost hours of a language model). They
go to the recycle bin, so a deletion made by mistake can be undone from
Explorer. A disk without a recycle bin (a network or virtual drive) deletes
at once.

Nothing here raises, and nothing here decides *what* is deleted: the caller
has already made every check (`deletion.py`).
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path

SWITCH_ENV = "GCLAUDE_INDEXER_RECYCLE_BIN"

_FO_DELETE = 3
_FOF_SILENT, _FOF_NOCONFIRMATION, _FOF_ALLOWUNDO, _FOF_NOERRORUI = 0x4, 0x10, 0x40, 0x400


def enabled() -> bool:
    return sys.platform == "win32" and os.environ.get(SWITCH_ENV, "").strip().lower() != "off"


def _shell_delete(path: str) -> bool:
    """Asks the shell to delete `path` with undo. `True` when it reports
    success. No window, no question, no error box."""
    import ctypes
    from ctypes import wintypes

    class _Operation(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL), ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    # The list of paths ends with two null characters; ctypes adds one.
    operation = _Operation(
        None, _FO_DELETE, path + "\0", None,
        _FOF_SILENT | _FOF_NOCONFIRMATION | _FOF_ALLOWUNDO | _FOF_NOERRORUI, False, None, None,
    )
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    return code == 0 and not operation.fAnyOperationsAborted


def remove_file(path: Path) -> bool:
    """Sends one file to the recycle bin; deletes it when that is off or
    does not work. `True` when the file is gone."""
    path = Path(path)
    if enabled():
        # Any shell failure falls back to a plain delete. The shell API
        # takes no long-path prefix and no relative path.
        with contextlib.suppress(Exception):
            if _shell_delete(os.path.abspath(str(path))) and not path.exists():
                return True
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True
