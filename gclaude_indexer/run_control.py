# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Cooperative pause/interrupt control for the steps.

Every long step (scan, conversion, extraction, windowing, classification)
accepts an optional `should_stop` — a no-argument function that returns
`True` once the user has asked to stop. It is checked between one item and
the next in each step's main loop. Since every step is already resumable
(it saves what it processed so far and picks up exactly there next time —
spec section 2, acceptance criterion 3), stopping midway never loses work
nor corrupts state: "pause" and "resume later" are the same thing as
running the step again.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field


@dataclass
class StopSignal:
    """One per (project, step) running in this server session — triggered
    by the interface's "Pause" button, checked by the step's loop."""

    _event: threading.Event = field(default_factory=threading.Event)
    # State of one run, shared by the steps of the same chain ("Run all
    # steps" uses a single signal for all of them): for example, whether
    # the scan has already warned about the unverified files.
    run_state: dict = field(default_factory=dict)

    def request_stop(self) -> None:
        self._event.set()

    def should_stop(self) -> bool:
        return self._event.is_set()


class OperationCancelled(Exception):
    """The user pressed Stop on an operation that runs as one unit:
    "Update the collection", "Import and generate reports". Raised at a
    checkpoint *before* anything is committed, so stopping leaves the
    project exactly as it was; raised between output files of a generation,
    it leaves each file either the old one or the new one, never half."""


def checkpoint(should_stop) -> None:
    """Raises `OperationCancelled` when `should_stop` says so. A `None`
    `should_stop` is the plain, unstoppable call."""
    if should_stop is not None and should_stop():
        raise OperationCancelled()
