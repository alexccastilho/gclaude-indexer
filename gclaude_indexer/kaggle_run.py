# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""A classification on Kaggle: a private dataset with the job, a private
notebook with two T4 cards that reads it, and the answers in one file at the
end. Both are deleted afterwards, also on a stop and on an error.

Unlike Colab, Kaggle hands the files over only when the notebook ends, so
there is no progress by window; the notebook stops by itself before the time
limit and gives what it has read.
"""

from __future__ import annotations

import json
import time
import uuid

from . import remote_record
from .cloud_api import CloudStopError
from .cloud_models import KAGGLE_LAYOUTS
from .kaggle_api import (
    ANSWER_FILE,
    JOB_FILE,
    Account,
    AccountTooNew,
    KaggleError,
    TokenRefused,
    delete_forgotten_runs,
)
from .remote_run import OLLAMA_VERSION, RemoteSource, package, parse_answers, program_files

# Of the 30 hours a week. The reading stops first, the session some time after.
READING_MINUTES = 300
SESSION_MINUTES = 360
QUEUE_MINUTES = 60
DATASET_MINUTES = 15
POLL_SECONDS = 15
MAX_LOST_POLLS = 40

_SCRIPT = '''import json, os, pathlib, subprocess, sys, zipfile
folder = pathlib.Path("/tmp/gclaude")
folder.mkdir(exist_ok=True)
job = next(pathlib.Path("/kaggle/input").rglob("{job}"))
with zipfile.ZipFile(job) as package:
    package.extractall(folder)
print(subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True).stdout)
with open(folder / "setup.log", "w") as log:
    subprocess.run(["bash", "-c", "command -v zstd || (apt-get update -qq; apt-get install -y -qq zstd)"], stdout=log, stderr=log)
    subprocess.run(["bash", "-c", "curl -fsSL https://ollama.com/install.sh | OLLAMA_VERSION={version} sh"], stdout=log, stderr=log)
    subprocess.run([sys.executable, "-m", "gclaude_indexer.remote_worker", str(folder)], cwd=folder, stdout=log, stderr=log)
status = folder / "status.json"
answers = json.loads(status.read_text()) if status.exists() else {{"phase": "failed", "error": "the reader did not start"}}
answers["lines"] = [line for part in sorted(folder.glob("part-*.json")) for line in json.loads(part.read_text())]
pathlib.Path("/kaggle/working/{answers}").write_text(json.dumps(answers))
'''


class KaggleSource(RemoteSource):
    poll_seconds = POLL_SECONDS

    def __init__(self, conn, model: str, prepare, *, language=None, should_stop=None):
        super().__init__(conn, model, KAGGLE_LAYOUTS[model], prepare, language=language, should_stop=should_stop)
        self._job["minutes"] = READING_MINUTES
        self._slug = f"gclaude-{uuid.uuid4().hex[:12]}"
        self._account: Account | None = None
        self._record: remote_record.Record | None = None
        self._running = False
        self._lost_polls = 0

    def _start(self) -> None:
        try:
            self._account = account = Account()
            delete_forgotten_runs(account)
            hours = account.gpu_hours_left()
            if hours is not None and hours < 0.5:
                raise CloudStopError("log.kaggle.no_hours")
            self._log("log.kaggle.sending", model=self._job["model"], windows=len(self._job["windows"]),
                      hours="?" if hours is None else f"{hours:.0f}")
            files = {**program_files(), "job.json": json.dumps(self._job, ensure_ascii=False).encode("utf-8")}
            self._record = remote_record.Record(remote_record.KAGGLE, self._slug)
            account.create_dataset(self._slug, package(files))
            self._wait_dataset()
            script = _SCRIPT.format(job=JOB_FILE, version=OLLAMA_VERSION, answers=ANSWER_FILE)
            account.start_notebook(self._slug, script, SESSION_MINUTES * 60)
            self._started = time.monotonic()
        except TokenRefused:
            raise CloudStopError("log.kaggle.token_refused") from None
        except AccountTooNew:
            raise CloudStopError("log.kaggle.account_too_new") from None
        except (KaggleError, OSError) as exc:
            raise CloudStopError("log.kaggle.lost", error=str(exc)[:200]) from None

    def _wait_dataset(self) -> None:
        limit = time.monotonic() + DATASET_MINUTES * 60
        while True:
            try:
                if self._account.dataset_ready(self._slug):
                    return
            except KaggleError as exc:
                if exc.code not in (403, 404):  # it takes a moment to show up
                    raise
            if self._should_stop() or time.monotonic() > limit:
                raise KaggleError("the dataset was not ready in time")
            time.sleep(min(5, self.poll_seconds))

    def _poll(self) -> None:
        minutes = (time.monotonic() - self._started) / 60
        if minutes > SESSION_MINUTES + QUEUE_MINUTES or (not self._running and minutes > QUEUE_MINUTES):
            raise CloudStopError("log.kaggle.time_limit", minutes=round(minutes))
        try:
            status, reason = self._account.notebook_status(self._slug)
            if status == "COMPLETE":
                self._read_answers()
            self._lost_polls = 0
        except TokenRefused:
            raise CloudStopError("log.kaggle.token_refused") from None
        except (KaggleError, ValueError) as exc:
            self._lost_polls += 1
            if self._lost_polls >= MAX_LOST_POLLS:
                raise CloudStopError("log.kaggle.lost", error=str(exc)[:200]) from None
            return
        if status == "RUNNING" and not self._running:
            self._running = True
            self._started = time.monotonic()  # the queue does not count
            self._log("log.kaggle.running")
        if status == "ERROR" or status.startswith("CANCEL"):
            raise CloudStopError("log.kaggle.lost", error=reason[:200] or status)

    def _read_answers(self) -> None:
        answers = parse_answers(self._account.notebook_answer(self._slug))
        self._keep(answers.get("lines") or [])
        if answers.get("phase") != "done":
            raise CloudStopError("log.kaggle.lost", error=str(answers.get("error") or "no answer file")[:200])
        if answers.get("cut"):
            raise CloudStopError("log.kaggle.time_limit", minutes=READING_MINUTES)
        self._finished = True

    def _close(self) -> None:
        record, self._record = self._record, None
        if record is None:
            return
        for attempt in range(4):
            if self._account.delete(self._slug):
                record.forget()
                self._log("log.kaggle.deleted")
                return
            if attempt < 3:
                time.sleep(min(3, self.poll_seconds))
        record.release()
        self._log("log.kaggle.left", "error")
