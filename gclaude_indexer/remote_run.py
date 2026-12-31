# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""What the engines that send the whole job to a remote machine share (Google
Colab and Kaggle): the package with the program's own reading code, the list
of windows and the answers by window. The remote side is `remote_worker`.
"""

from __future__ import annotations

import io
import json
import sqlite3
import time
import zipfile
from dataclasses import asdict

from . import fulltext
from .classification import ClassifiedItem, WindowPage, WindowPageLoader, load_window_pages
from .cloud_api import CloudStopError
from .engine_cloud import WindowAnswer, WindowUnread
from .events import record_event
from .file_status import WINDOW_PENDING
from .paths import app_root

# The version every measurement was made with.
OLLAMA_VERSION = "0.40.26"


def program_files() -> dict[str, bytes]:
    """The program's Python code, so that the machine reads with the very same
    prompt and rules. No project file and no key."""
    root, files = app_root(), {}
    for folder, patterns in (("gclaude_indexer", ("*.py", "*.json")), ("config", ("*",))):
        for pattern in patterns:
            for file in sorted((root / folder).rglob(pattern)):
                relative = file.relative_to(root)
                if file.is_file() and "__pycache__" not in relative.parts and relative.parts[1] != "web":
                    files[relative.as_posix()] = file.read_bytes()
    return files


def package(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in files.items():
            target.writestr(name, data)
    return buffer.getvalue()


def job_windows(conn: sqlite3.Connection, prepare) -> list[dict]:
    """The pending windows with pages for the model. `whole`: the full text of
    each page the window cut, for the second reading of an untyped page."""
    loader, windows = WindowPageLoader(conn), []
    for window in conn.execute("SELECT * FROM window WHERE status = ? ORDER BY id", (WINDOW_PENDING,)).fetchall():
        pages = prepare(load_window_pages(conn, window, loader))
        if not pages:
            continue
        whole = []
        for page in pages:
            text = fulltext.page_text(conn, page.file_id, page.reference) or ""
            whole.append(text if len(text) > len(page.text) else "")
        windows.append({"key": window["key"], "pages": [asdict(page) for page in pages], "whole": whole})
    return windows


class RemoteSource:
    """The answers of one remote job, by window key.

    A subclass starts the job in `_start`, asks for news in `_poll` (which
    calls `_keep`, sets `_finished` or raises `CloudStopError`) and deletes
    everything in `_close`.
    """

    poll_seconds = 5.0

    def __init__(self, conn, model: str, layout, prepare, *, language=None, should_stop=None):
        self._conn, self._language = conn, language
        self._should_stop = should_stop or (lambda: False)
        windows = job_windows(conn, prepare)
        self._job = {
            "model": model, "servers": layout.servers, "workers": min(layout.workers, max(1, len(windows))),
            "one_card_each": layout.one_card_each, "windows": windows,
        }
        self._answers: dict[str, WindowAnswer] = {}
        self._failed: dict[str, str] = {}
        self._finished = False
        # Why the job ended early. What had arrived is still written; whoever
        # reads the windows raises this at the end.
        self.ended: CloudStopError | None = None

    def _start(self) -> None:
        raise NotImplementedError

    def _poll(self) -> None:
        raise NotImplementedError

    def _close(self) -> None:
        raise NotImplementedError

    def _log(self, key: str, level: str = "info", **params) -> None:
        record_event(self._conn, "classification", level, key, params, language=self._language)

    def __enter__(self) -> "RemoteSource":
        if self._job["windows"]:
            try:
                self._start()
            except BaseException:
                self._close()
                raise
        return self

    def __exit__(self, *_error) -> None:
        self._close()

    def _keep(self, lines: list[dict]) -> None:
        for line in lines:
            if line.get("error"):
                self._failed[line["window"]] = str(line["error"])
                continue
            self._answers[line["window"]] = WindowAnswer(
                [ClassifiedItem(**item) for item in line["items"]], line["warnings"], line["notes"]
            )

    def answer(self, window_key: str, pages: list[WindowPage], should_stop) -> WindowAnswer | None:
        """The window's answer, or `None` when asked to stop meanwhile."""
        while window_key not in self._answers:
            if should_stop is not None and should_stop():
                return None
            if self.ended is not None:
                raise WindowUnread("", quiet=True)
            if window_key in self._failed or self._finished:
                raise WindowUnread(self._failed.get(window_key, "-"))
            try:
                self._poll()
            except CloudStopError as exc:
                self.ended = exc
                self._close()  # nothing more will come: stop spending now
                continue
            if window_key not in self._answers and not self._finished:
                self._sleep(should_stop)
        return self._answers.pop(window_key)

    def _sleep(self, should_stop) -> None:
        limit = time.monotonic() + self.poll_seconds
        while time.monotonic() < limit and not (should_stop is not None and should_stop()):
            time.sleep(min(1.0, self.poll_seconds))


def parse_answers(raw: bytes | None) -> dict:
    data = json.loads(raw or b"{}")
    if not isinstance(data, dict):
        raise ValueError("unexpected answer file")
    return data
