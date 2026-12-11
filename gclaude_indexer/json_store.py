# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Reading and writing of this machine's JSON records: catalogs (local and
shared), sync, sets, preferences, and the journal and postponement of the
folder move.

The caller gives the path. This module never looks for the local folder by
itself. That is how the tests isolate the real records: they swap the folder
in the module that owns each record (`catalog.machine_local_folder`,
`relocation._journal_path`...), and the swap holds here too.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from .paths import write_text_atomic

# One record read or write at a time in the process. On NTFS, `os.replace`
# fails while another thread has the file open for reading, and the screens
# read the catalog on every request.
_LOCK = threading.RLock()


def read_json(path: Path, default):
    """The content of `path`, or `default` if the file is missing, cannot be
    read, is not UTF-8 or is not JSON. Checking the type of the content is up
    to the caller."""
    with _LOCK:
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return default


def write_json(path: Path, data) -> None:
    """Writes `data` in the usual format of the records (indent of 2, accents
    not escaped) with an atomic swap (`paths.write_text_atomic`)."""
    text = json.dumps(data, ensure_ascii=False, indent=2)
    with _LOCK:
        write_text_atomic(path, text)
