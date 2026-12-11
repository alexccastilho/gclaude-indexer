"""Entry point: starts the GClaude Indexer web interface on 127.0.0.1.

Usage:
    python run_server.py
"""

import os
import sys

# The project folder is synced by Google Drive: never write
# __pycache__ into it (section 11.1). conftest.py does this for the tests;
# it has to be repeated here, because this is the real entry point.
#
# Both forms, not only the first: `sys.dont_write_bytecode` applies to
# this interpreter and does not reach the ones conversion creates. On Windows
# `ProcessPoolExecutor` uses `spawn`, so each worker is a new interpreter
# that re-imports `gclaude_indexer` and, without the environment variable
# (which it inherits, unlike the attribute), writes a `__pycache__` inside
# the synced folder. `Indexer.bat` already sets the variable; whoever calls
# `python run_server.py` by hand does not.
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

# Launched without a console (pythonw.exe, through Indexer.vbs, so that there
# is no server window), Windows never gives this process a real
# stdout/stderr: they are `None`. The first `print()` or log line of uvicorn
# itself would hit `None.write(...)` and bring the process down at once,
# leaving no trace at all: the server would "vanish" when opened through the
# shortcut. Redirects both to a local file (outside the synced folder, like
# everything else that belongs to this machine only) before importing
# anything that may print.
if sys.stdout is None or sys.stderr is None:
    from gclaude_indexer.server_log import open_server_log

    _log_file = open_server_log(os.path.join(os.environ.get("LOCALAPPDATA", "."), "GClaudeIndexer"))
    sys.stdout = _log_file
    sys.stderr = _log_file

from gclaude_indexer.web.app import start_server  # noqa: E402

if __name__ == "__main__":
    start_server()
