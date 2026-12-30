"""What the program is waiting on right now, with a clock that resets on every change.

A progress line that only says "Step 2/3" cannot tell a slow server from a stuck
program. This keeps one small state, updated at the places that wait, so the
progress line can say which it is:

    waiting on OPS browse · 6s            a request is in flight
    last reply 3s ago (OPS browse)        between requests (working, or pacing not yet known)
    rate limit wait, 28s left (OPS collage)   the shared rate limiter is holding us back
    retrying RED collage in 5s (no reply within 20s)   backing off after a failure

The seconds restart whenever the state changes (a request starts, a reply
arrives, a back-off begins), so a counter that keeps climbing without a state
change is itself the signal that something is stuck.

Purely informational: nothing here ever affects a request, and every call is
cheap and cannot raise.
"""

from __future__ import annotations

import math
import time
from typing import Callable

IN_FLIGHT = "flight"
IDLE = "idle"
PACING = "pacing"
BACKOFF = "backoff"
PAUSED = "paused"


class HttpActivity:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.reset()

    def reset(self) -> None:
        """Forget everything (a new run starts with no history)."""
        self.state: str | None = None
        self.label = ""
        self.reason = ""
        self._since = self._clock()
        self._until: float | None = None

    def _set(self, state: str, label: str, *, reason: str = "", seconds: float | None = None) -> None:
        now = self._clock()
        if state != self.state or label != self.label:
            self._since = now  # a different state or request: the clock restarts
        self.state, self.label, self.reason = state, label, reason
        self._until = now + seconds if seconds is not None else None

    def begin(self, label: str) -> None:
        """A request is going out."""
        self._set(IN_FLIGHT, label)

    def end(self) -> None:
        """The request finished (answered or failed); the clock restarts."""
        if self.state is None:
            return
        # Always restart: "last reply Ns ago" counts from this moment.
        self.state = IDLE
        self._since = self._clock()
        self._until = None

    def pacing(self, label: str, seconds_left: float) -> None:
        """The shared rate limiter is making us wait. Called on every wait tick."""
        self._set(PACING, label, seconds=max(0.0, seconds_left))

    def paused(self, name: str) -> None:
        """The user paused the tracker by hand, for as long as they like."""
        self._set(PAUSED, name)

    def backoff(self, label: str, delay: float, reason: str) -> None:
        """Sleeping before a retry."""
        self._set(BACKOFF, label, reason=reason, seconds=max(0.0, delay))

    def _left(self) -> int:
        if self._until is None:
            return 0
        return max(0, math.ceil(self._until - self._clock()))

    def describe(self) -> str:
        """One short phrase for the progress line, or "" before anything has happened."""
        if self.state is None:
            return ""
        elapsed = max(0, int(self._clock() - self._since))
        if self.state == IN_FLIGHT:
            return f"waiting on {self.label} · {elapsed}s"
        if self.state == PACING:
            return f"rate limit wait, {self._left()}s left ({self.label})"
        if self.state == PAUSED:
            return f"{self.label} is paused by you; run 'oatgrass pacing resume'"
        if self.state == BACKOFF:
            why = f" ({self.reason})" if self.reason else ""
            return f"retrying {self.label} in {self._left()}s{why}"
        return f"last reply {elapsed}s ago ({self.label})" if self.label else f"last reply {elapsed}s ago"


# The one shared instance. The tracker client, Discogs and the rate limiter write
# to it; the Compact-mode progress line reads it.
activity = HttpActivity()
