# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""How many workers to use in the CPU-bound steps.

With conversion (with OCR) and extraction processing one file at a time, and
`ocrmypdf` called with no `--jobs`, on an 8 physical-core machine the OCR
of a whole collection uses just one. This is where the system's biggest
time gain lives.

**Physical** cores, not logical: OCR and PDF rendering saturate the
execution unit, and counting hyperthreads leads to contention rather than
gain.
"""

from __future__ import annotations

# Mode values are in English, although they are stored verbatim in
# `ProjectConfig.parallelism`, and therefore in existing project databases.
# `classification.py`'s engine literals follow the same rule (see
# `orchestrator.py`'s docstring): keeping `run.engine` (fed by config) and
# `item.engine` (fed by the engines) in two different languages would make
# `quality.compare_runs` unable to match one against the other, which is
# exactly the failure mode a stale project's stored `parallelism` value
# would otherwise reproduce here. No compatibility shim: an old project's
# `"automatico"` simply falls through the `mode not in MODES` branch below
# the same way an unknown value always does.
MODES = ("economy", "automatic", "maximum")


def _physical_cores() -> int:
    try:
        import psutil
        return psutil.cpu_count(logical=False) or 1
    except Exception:
        import os
        return max(1, (os.cpu_count() or 2) // 2)


def workers_for(mode: str) -> int:
    physical = max(1, _physical_cores())
    if mode == "economy":
        return 1
    if mode == "maximum":
        return physical
    # automatic (and any unknown value): leaves one core free so the UI
    # keeps responding while the collection is processed.
    return max(1, physical - 1)


# Files that need no OCR (HTML, text, DOCX, e-mail...) spend almost
# all their time waiting on the disk, not on the CPU — measured on a Google
# Drive folder: ~200 ms to read a small HTML file, ~30 ms to convert it.
# One worker per core leaves the cores idle; reads from Drive scale with
# concurrency (8 at once: ~9 files/s, 32 at once: ~38 files/s). Processes,
# not threads: the conversion itself is pure Python, and at those rates it
# fills a core, which threads would serialize on the GIL. ~70 MB each, so
# 32 of them stay well inside any machine that can run OCR.
IO_WORKERS_CAP = 32


def io_workers_for(mode: str) -> int:
    """Workers for the I/O-bound conversions (no OCR)."""
    if mode == "economy":
        return 1
    physical = max(1, _physical_cores())
    if mode == "maximum":
        return min(IO_WORKERS_CAP, physical * 4)
    return min(IO_WORKERS_CAP // 2, max(2, physical * 2))
