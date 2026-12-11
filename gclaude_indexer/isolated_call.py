# GClaude Indexer - indexador local de acervos documentais para o Claude.
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.
"""One long call in a process of its own, watched from this one.

For the work that reads a third-party file with a native library and may
take hours (an Outlook mailbox): a crash or a hang of the reader ends that
process, not the server, and the memory it took goes back with it.

There is no deadline for the whole call, since a large file takes the time
it takes. The call says it is alive through `heartbeat()`; a call that
stays silent for `stall_seconds` is ended with everything it started.
"""

from __future__ import annotations

import multiprocessing
import time
from collections.abc import Callable
from typing import Any

from . import no_window
from .worker_pool import _kill_children

# How often the watching side looks at the call, and so how long Stop and a
# finished call take to be noticed.
POLL_SECONDS = 0.5
# After Stop is passed on, how long the call has to save its progress and
# return before it is ended.
STOP_GRACE_SECONDS = 60.0


class IsolatedCallError(Exception):
    """The call raised; the message is the one of the original error."""


class IsolatedCallStalled(IsolatedCallError):
    """The call gave no sign of life for the allowed time and was ended."""


class IsolatedCallCrashed(IsolatedCallError):
    """The process of the call ended without an answer."""


class IsolatedCallStopped(Exception):
    """Stop was asked and the call did not return in time; it was ended."""


def _child(target, args, answer, stop, beat) -> None:
    no_window.install()

    def heartbeat() -> None:
        beat.value = time.time()

    def should_stop() -> bool:
        heartbeat()
        return stop.is_set()

    try:
        result = target(*args, should_stop, heartbeat)
    except BaseException as exc:
        answer.send(("error", str(exc) or exc.__class__.__name__))
    else:
        answer.send(("ok", result))
    finally:
        answer.close()


def run_isolated(
    target: Callable[..., Any],
    args: tuple,
    *,
    stall_seconds: float,
    should_stop: Callable[[], bool] | None = None,
    stop_grace_seconds: float = STOP_GRACE_SECONDS,
) -> Any:
    """`target(*args, should_stop, heartbeat)` in a new process; its return
    value, which has to cross `pickle`, as do `target` (a module-level
    function) and `args`.

    The `should_stop` the call receives answers what this side's
    `should_stop` answered, and counts as a heartbeat. Raises
    `IsolatedCallError` with the message of what the call raised,
    `IsolatedCallStalled` after `stall_seconds` of silence,
    `IsolatedCallCrashed` when the process dies, and `IsolatedCallStopped`
    when Stop was asked and the call did not return within the grace time.
    """
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    stop = context.Event()
    beat = context.Value("d", time.time())
    process = context.Process(target=_child, args=(target, args, sender, stop, beat), daemon=True)
    process.start()
    sender.close()
    stop_asked_at: float | None = None
    try:
        while True:
            if receiver.poll(POLL_SECONDS):
                try:
                    kind, value = receiver.recv()
                except (EOFError, OSError):
                    raise IsolatedCallCrashed("the process of the call ended without an answer") from None
                if kind == "error":
                    raise IsolatedCallError(value)
                return value
            if not process.is_alive() and not receiver.poll(0):
                raise IsolatedCallCrashed(
                    f"the process of the call ended without an answer (exit code {process.exitcode})"
                )
            now = time.time()
            if stop_asked_at is None and should_stop is not None and should_stop():
                stop.set()
                stop_asked_at = now
            if stop_asked_at is not None and now - stop_asked_at > stop_grace_seconds:
                raise IsolatedCallStopped()
            # A clock set back must not read as silence, nor as an old sign.
            silence = max(0.0, now - min(beat.value, now))
            if silence > stall_seconds:
                raise IsolatedCallStalled(
                    f"no sign of progress for {int(stall_seconds // 60)} min; the reading was ended"
                )
    finally:
        receiver.close()
        if process.is_alive():
            _kill_children(process)
            process.kill()
        process.join(30)
