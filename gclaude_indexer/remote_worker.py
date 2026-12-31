# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Runs on the remote machine (Colab or Kaggle), never on the user's computer: reads the windows
of a job file with a model served by Ollama and writes the answers in numbered
files, which `colab_run` and `kaggle_run` fetch.

    python -m gclaude_indexer.remote_worker <folder of the job>

`status.json` in the same folder says what is going on: `phase` (`install`,
`model`, `reading`, `done` or `failed`), `parts` (answer files ready) and
`error`. A job with `minutes` starts no window after that time; the ones left
out stay pending on the computer (`cut`).
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import asdict
from pathlib import Path

BASE_PORT = 11434
# Fixed context: one that changes between requests reloads the shared model.
CONTEXT = 16384
PART_SECONDS = 5


def _write(path: Path, data) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def _address(index: int) -> str:
    return f"http://127.0.0.1:{BASE_PORT + index}"


def _start_servers(count: int, parallel: int, folder: Path, one_card_each: bool = False) -> list[subprocess.Popen]:
    servers = []
    for index in range(count):
        environment = dict(
            os.environ, OLLAMA_HOST=f"127.0.0.1:{BASE_PORT + index}", OLLAMA_NUM_PARALLEL=str(parallel),
            OLLAMA_MAX_LOADED_MODELS="1", OLLAMA_FLASH_ATTENTION="1", OLLAMA_KV_CACHE_TYPE="q8_0",
            OLLAMA_KEEP_ALIVE="30m", LLAMA_ARG_CACHE_RAM="0",
        )
        if one_card_each:
            environment["CUDA_VISIBLE_DEVICES"] = str(index)
        with open(folder / f"ollama-{index}.log", "ab") as log:
            servers.append(subprocess.Popen(["ollama", "serve"], env=environment, stdout=log, stderr=log))
    for index in range(count):
        for _ in range(60):
            try:
                urllib.request.urlopen(f"{_address(index)}/api/version", timeout=2).read()
                break
            except OSError:
                time.sleep(1)
        else:
            raise RuntimeError("Ollama did not start")
    return servers


def _load_model(address: str, model: str) -> None:
    body = json.dumps({
        "model": model, "prompt": "ok", "stream": False, "think": False,
        "options": {"num_predict": 1, "num_ctx": CONTEXT},
    }).encode()
    request = urllib.request.Request(
        f"{address}/api/generate", data=body, headers={"Content-Type": "application/json"}
    )
    urllib.request.urlopen(request, timeout=900).read()


def _new_engine(address: str, model: str):
    from .engine_local import LocalEngine

    engine = LocalEngine(model=model, url_base=address)
    # Nothing to measure: the model was already loaded with this context.
    engine.context_ceiling = engine.num_ctx = CONTEXT
    engine._planned = True
    return engine


def run(folder: Path, answer=None) -> None:
    """`answer(engine, pages)`: only the tests pass one."""
    from .classification import WindowPage

    if answer is None:
        from .engine_cloud import answer_with as answer

    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    status = {"phase": "reading", "parts": 0, "error": "", "cut": False}
    limit = time.monotonic() + 60 * job["minutes"] if job.get("minutes") else None
    pending: queue.Queue = queue.Queue()
    for window in job["windows"]:
        pending.put(window)
    ready: list[dict] = []
    lock = threading.Lock()

    def work(index: int) -> None:
        engine = _new_engine(_address(index % job["servers"]), job["model"])
        while True:
            if limit is not None and time.monotonic() > limit:
                status["cut"] = not pending.empty() or status["cut"]
                return
            try:
                window = pending.get_nowait()
            except queue.Empty:
                return
            pages = [WindowPage(**page) for page in window["pages"]]
            whole = {(page.file_id, page.reference): text for page, text in zip(pages, window["whole"]) if text}
            engine.page_text = lambda page, whole=whole: whole.get((page.file_id, page.reference), "")
            line: dict = {"window": window["key"]}
            for attempt in range(3):
                try:
                    found = answer(engine, pages)
                    line.update(items=[asdict(item) for item in found.items],
                                warnings=found.last_window_warnings, notes=found.last_window_notes, error="")
                    break
                except Exception as exc:  # the window stays pending on the computer
                    line["error"] = f"{type(exc).__name__}: {exc}"[:300]
                    time.sleep(3 * attempt)
            with lock:
                ready.append(line)

    def save_part() -> None:
        with lock:
            lines, ready[:] = list(ready), []
        if lines:
            status["parts"] += 1
            _write(folder / f"part-{status['parts']:05d}.json", lines)
            _write(folder / "status.json", status)

    _write(folder / "status.json", status)
    threads = [threading.Thread(target=work, args=(index,)) for index in range(job["workers"])]
    for thread in threads:
        thread.start()
    while any(thread.is_alive() for thread in threads):
        threads[0].join(timeout=PART_SECONDS) if threads[0].is_alive() else time.sleep(PART_SECONDS)
        save_part()
    save_part()
    status["phase"] = "done"
    _write(folder / "status.json", status)


def main() -> int:
    folder = Path(sys.argv[1])
    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    servers: list[subprocess.Popen] = []
    try:
        _write(folder / "status.json", {"phase": "model", "parts": 0, "error": ""})
        servers = _start_servers(1, 1, folder)
        subprocess.run(["ollama", "pull", job["model"]], check=True, capture_output=True, timeout=1500)
        servers.pop().terminate()
        time.sleep(2)
        servers = _start_servers(job["servers"], -(-job["workers"] // job["servers"]), folder, job["one_card_each"])
        for index in range(job["servers"]):
            _load_model(_address(index), job["model"])
        run(folder)
        return 0
    except Exception as exc:
        _write(folder / "status.json", {"phase": "failed", "parts": 0, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return 1
    finally:
        for server in servers:
            server.terminate()


if __name__ == "__main__":
    sys.exit(main())
