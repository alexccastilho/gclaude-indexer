# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Who may use the screens: the sessions of the people who logged in, and
the brake on wrong passwords.

The server listens on 127.0.0.1, which every Windows user of the machine
and every program on it can reach. A session is what tells the owner's
browser from the rest. Sessions live in this process's memory: closing the
program logs everybody out, and nothing about them is ever written to disk.

The account itself (name and password hash) is in `account.py`.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time

SESSION_COOKIE_NAME = "gclaude_session"
# Twelve hours without a request from the person; never more than a week
# since the login, however busy.
IDLE_SECONDS = 12 * 3600
ABSOLUTE_SECONDS = 7 * 24 * 3600
# One person on a few browsers. A bound, so that nothing grows without limit.
MAX_SESSIONS = 64
CLOCK_TOLERANCE_SECONDS = 5 * 60

FAILURES_BEFORE_WAIT = 5
FIRST_WAIT_SECONDS = 30
LONGEST_WAIT_SECONDS = 15 * 60
# How long a login waits for the ones in front of it before giving up.
ATTEMPT_QUEUE_SECONDS = 5


def _key(token: str) -> str:
    # The token is the secret; the table keeps only its digest.
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


class SessionStore:
    """The open sessions. Wall-clock time on purpose: a laptop that slept
    through the night comes back logged out."""

    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[float, float]] = {}  # digest -> (started, last used)

    def start(self) -> str:
        token = secrets.token_urlsafe(32)
        now = self._clock()
        with self._lock:
            self._drop_expired(now)
            while len(self._sessions) >= MAX_SESSIONS:
                oldest = min(self._sessions, key=lambda digest: self._sessions[digest][1])
                del self._sessions[oldest]
            self._sessions[_key(token)] = (now, now)
        return token

    def check(self, token: str | None, renew: bool = True) -> bool:
        """Whether the token is an open session. `renew` moves the idle
        clock: only what the person does counts, never a screen polling."""
        if not token:
            return False
        digest = _key(token)
        now = self._clock()
        with self._lock:
            session = self._sessions.get(digest)
            if session is None:
                return False
            started, last_used = session
            if self._expired(started, last_used, now):
                del self._sessions[digest]
                return False
            if renew:
                self._sessions[digest] = (started, now)
            return True

    def end(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._sessions.pop(_key(token), None)

    def end_all(self) -> None:
        with self._lock:
            self._sessions.clear()

    @staticmethod
    def _expired(started: float, last_used: float, now: float) -> bool:
        # A clock set back never makes a session last longer. A few minutes
        # are let through: Windows corrects its clock by seconds all the time.
        return (
            now - last_used >= IDLE_SECONDS
            or now - started >= ABSOLUTE_SECONDS
            or now < last_used - CLOCK_TOLERANCE_SECONDS
        )

    def _drop_expired(self, now: float) -> None:
        for digest, (started, last_used) in list(self._sessions.items()):
            if self._expired(started, last_used, now):
                del self._sessions[digest]


class LoginThrottle:
    """After five wrong passwords in a row, a wait that doubles each time,
    up to fifteen minutes. Nothing sleeps: the login answers at once that
    it is too soon. One counter for the whole server, since every request
    comes from 127.0.0.1 and there is one account."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._wait_until = 0.0
        self._one_at_a_time = threading.Lock()

    def seconds_to_wait(self) -> int:
        with self._lock:
            remaining = self._wait_until - self._clock()
        return int(remaining) + 1 if remaining > 0 else 0

    def failed(self) -> int:
        """Counts one wrong password. Returns the failures in a row."""
        with self._lock:
            self._failures += 1
            extra = self._failures - FAILURES_BEFORE_WAIT
            if extra >= 0:
                wait = min(FIRST_WAIT_SECONDS * (2 ** min(extra, 10)), LONGEST_WAIT_SECONDS)
                self._wait_until = self._clock() + wait
            return self._failures

    def succeeded(self) -> None:
        with self._lock:
            self._failures = 0
            self._wait_until = 0.0

    def attempt(self, check):
        """One try at the password, start to finish, one at a time: the
        wait is looked at and the result counted with nothing in between.
        Without this, a hundred requests sent together would all pass the
        "is it too soon?" question before the first wrong answer counted.

        `check()` returns what a right password gives, or `None`. Returns
        `(result, seconds to wait, failures in a row)`; a try that arrives
        while too many others are queued is answered as "too soon"."""
        if not self._one_at_a_time.acquire(timeout=ATTEMPT_QUEUE_SECONDS):
            return None, max(self.seconds_to_wait(), 1), 0
        try:
            wait = self.seconds_to_wait()
            if wait:
                return None, wait, 0
            result = check()
            if result is None:
                return None, 0, self.failed()
            self.succeeded()
            return result, 0, 0
        finally:
            self._one_at_a_time.release()


sessions = SessionStore()
throttle = LoginThrottle()
