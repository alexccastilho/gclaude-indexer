# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The `servidor.log` of the server without a console, with a size limit.

`run_server.py` imports this before anything that prints, so this module
imports nothing from the rest of the package.

The file is opened in append mode at every start, and left alone it only
grows: the Execution screen queries the server five times every 2 s, and
each query leaves an access line. On a machine in use it went past 19 MB.
So, above `MAX_BYTES` at startup, the current file becomes `servidor.log.1`
(which replaces the previous one) and a new one begins. The access lines
stay: they are what shows, afterwards, what the screen asked for and when.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TextIO

LOG_NAME = "servidor.log"
MAX_BYTES = 5 * 1024 * 1024


def open_server_log(folder: Path | str) -> TextIO:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / LOG_NAME
    try:
        if path.stat().st_size > MAX_BYTES:
            os.replace(path, path.with_name(LOG_NAME + ".1"))
    except OSError:
        # No file, or another process has it open: go on appending.
        pass
    return open(path, "a", encoding="utf-8", buffering=1)
