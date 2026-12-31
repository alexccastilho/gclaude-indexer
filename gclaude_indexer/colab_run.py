# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""A classification on a Google Colab machine: sends the pending windows and
the program's own reading code, follows the answers and deletes the machine.

The whole job goes at once and runs there (`remote_worker`), which is how the
speeds in docs/QUALITY.md were measured. Only the text of the pages the model
has to read is sent; nothing stays there, the machine is deleted at the end,
on a stop and on an error.
"""

from __future__ import annotations

import json
import shlex
import time

from .cloud_api import CloudStopError
from .cloud_models import COLAB_LAYOUTS
from .colab_api import ColabError, Machine, Session, SignInNeeded, delete_forgotten_machines
from .config import ProjectConfig
from .remote_run import OLLAMA_VERSION, RemoteSource, package, program_files

FOLDER = "content/gclaude"
# The two limits that keep a machine from spending units for nothing.
MAX_MINUTES = 120
STALLED_MINUTES = 20
POLL_SECONDS = 5
# How many readings in a row may fail before the machine counts as lost.
MAX_LOST_POLLS = 24

_START = """#!/bin/bash
cd /content/gclaude
(command -v zstd || apt-get install -y -qq zstd) >setup.log 2>&1
curl -fsSL https://ollama.com/install.sh | OLLAMA_VERSION={version} sh >>setup.log 2>&1
unzip -qo program.zip >>setup.log 2>&1
exec timeout {seconds} python3 -m gclaude_indexer.remote_worker /content/gclaude >>setup.log 2>&1
"""


class ColabSource(RemoteSource):
    poll_seconds = POLL_SECONDS

    def __init__(self, conn, config: ProjectConfig, model: str, prepare, *, language=None, should_stop=None):
        self._card = config.colab_card
        layout = COLAB_LAYOUTS.get((self._card, model))
        if layout is None:
            raise CloudStopError("log.colab.does_not_fit", model=model, card=self._card)
        super().__init__(conn, model, layout, prepare, language=language, should_stop=should_stop)
        self._machine: Machine | None = None
        self._parts = 0
        self._phase = ""
        self._lost_polls = 0

    def _start(self) -> None:
        try:
            session = Session()
            if delete_forgotten_machines(session):
                raise CloudStopError("log.colab.machine_left")
            self._log("log.colab.asking", card=self._card)
            machine = Machine(session, self._card, self._should_stop)
            try:
                self._machine = machine.__enter__()
            except (ColabError, OSError) as exc:
                if machine.left_on:
                    self._log("log.colab.machine_left", "error")
                if isinstance(exc, SignInNeeded):
                    raise
                raise CloudStopError("log.colab.no_machine", card=self._card, error=str(exc)) from None
            self._started = self._last_news = time.monotonic()
            self._send(machine)
        except SignInNeeded:
            raise CloudStopError("log.colab.sign_in_needed") from None
        except ColabError as exc:
            raise CloudStopError("log.colab.lost", error=str(exc)) from None

    def _close(self) -> None:
        machine, self._machine = self._machine, None
        if machine is None:
            return
        if machine.delete():
            minutes = max(1, round((time.monotonic() - self._started) / 60))
            self._log("log.colab.deleted", card=self._card, minutes=minutes)
        else:
            self._log("log.colab.machine_left", "error")

    def _send(self, machine: Machine) -> None:
        found = machine.run(
            "import subprocess\nprint(subprocess.run(['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'],"
            " capture_output=True, text=True).stdout)"
        ).strip()
        # Colab may hand over another card, with another price.
        if ("6000" if self._card == "G4" else self._card) not in found:
            raise CloudStopError("log.colab.other_card", card=self._card, found=found[:60] or "-")
        machine.run("import os\nos.makedirs('/content/gclaude', exist_ok=True)")
        machine.put(f"{FOLDER}/program.zip", package(program_files()))
        machine.put(f"{FOLDER}/job.json", json.dumps(self._job, ensure_ascii=False).encode("utf-8"))
        script = _START.format(version=shlex.quote(OLLAMA_VERSION), seconds=MAX_MINUTES * 60)
        machine.put(f"{FOLDER}/start.sh", script.encode("utf-8"))
        machine.run(
            "import subprocess\nsubprocess.Popen(['bash', '/content/gclaude/start.sh'], start_new_session=True)"
        )
        self._log("log.colab.preparing", card=found[:60], model=self._job["model"], windows=len(self._job["windows"]))

    def _poll(self) -> None:
        now = time.monotonic()
        if now - self._started > MAX_MINUTES * 60:
            raise CloudStopError("log.colab.time_limit", minutes=MAX_MINUTES)
        if now - self._last_news > STALLED_MINUTES * 60:
            raise CloudStopError("log.colab.stalled", minutes=STALLED_MINUTES)
        try:
            raw = self._machine.get(f"{FOLDER}/status.json")
            status = json.loads(raw) if raw else {}
            while self._parts < int(status.get("parts") or 0):
                self._keep(json.loads(self._machine.get(f"{FOLDER}/part-{self._parts + 1:05d}.json") or b"[]"))
                self._parts += 1
                self._last_news = time.monotonic()
            self._lost_polls = 0
        except SignInNeeded:
            raise CloudStopError("log.colab.sign_in_needed") from None
        except (ColabError, ValueError) as exc:
            self._lost_polls += 1
            if self._lost_polls >= MAX_LOST_POLLS:
                raise CloudStopError("log.colab.lost", error=str(exc)[:200]) from None
            return
        phase = status.get("phase", "")
        if phase != self._phase:
            self._phase, self._last_news = phase, time.monotonic()
            if phase == "reading":
                self._log("log.colab.reading", minutes=max(1, round((time.monotonic() - self._started) / 60)))
        self._finished = phase == "done"
        if phase == "failed":
            raise CloudStopError("log.colab.lost", error=str(status.get("error"))[:200])
