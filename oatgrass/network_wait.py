"""Waiting for a lost network to come back, for jobs that can run for hours.

A laptop loses wifi, or sleeps. Inside ``waiting_for_network()`` a tracker request that
can't get through waits and is sent again, for up to 12 hours, so no album is skipped.
Elsewhere (Verify, a single lookup) a request fails as before.

The check is the request itself, not a separate ping: it goes through the usual pacing,
which also keeps this run's ``--slow`` setting alive. A call that can't connect never
reaches the tracker, so it costs nothing there.

The screen shows one line that is replaced in place. The log file gets two lines for
each outage, however long it lasts: when it began and when it ended.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import math
import time
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Iterator, TypeVar
from urllib.parse import urlparse

from oatgrass import logger
from oatgrass.search.resilience import ServerUnreachable, never_sent

GIVE_UP_AFTER_SECONDS = 12 * 3600.0
# Between checks; the last one repeats. Short, so that work resumes soon after the network does.
CHECK_DELAYS = (10.0, 30.0, 60.0)
CONNECT_TEST_SECONDS = 5.0

_T = TypeVar("_T")
_now = time.monotonic
_sleep = asyncio.sleep


class NetworkLost(ServerUnreachable):
    """The tracker stayed out of reach for the whole wait."""

    def __init__(self, message: str, *, time_limit: bool = False) -> None:
        super().__init__(message)
        self.time_limit = time_limit  # the run's own time limit ended the wait


def format_wait(seconds: float) -> str:
    """"45 s", "4 min", "2 h 14 min"."""
    if seconds < 60:
        return f"{int(seconds)} s"
    hours, minutes = divmod(int(seconds) // 60, 60)
    if not hours:
        return f"{minutes} min"
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


async def can_connect(base_url: str) -> bool:
    """Whether the real server accepts a connection. No request is sent, so it is not an API call.

    The certificate is checked, so a wifi login page doesn't pass for the tracker.
    """
    url = urlparse(base_url)
    secure = url.scheme != "http"
    port = url.port or (443 if secure else 80)
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(url.hostname, port, ssl=secure or None), CONNECT_TEST_SECONDS
        )
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


class _Outage:
    def __init__(self, name: str) -> None:
        self.name = name
        self.since = _now()
        self.checks = 0
        self.next_check = 0.0
        self.over = False
        self.lock = asyncio.Lock()


class NetworkWait:
    """The outages of one run, by server."""

    def __init__(self, stop_at: float | None = None) -> None:
        self._stop_at = stop_at  # the run's time limit, on the time.monotonic() clock
        self._reached: set[str] = set()
        self._outages: dict[str, _Outage] = {}

    def is_waiting(self, base_url: str) -> bool:
        return base_url in self._outages

    async def is_lost(self, base_url: str, exc: BaseException, *, last_attempt: bool) -> bool:
        """Whether this failure means the network went away, not that the url is wrong or
        the server is slow: only when a server had already answered in this run."""
        if base_url in self._reached:
            if never_sent(exc):
                return True
            # A dead connection can also look like a slow reply.
            if not (last_attempt or self.is_waiting(base_url)):
                return False
            if not await can_connect(base_url):
                return True
            self.reached(base_url)  # the network is back; only the tracker is slow
            return False
        other = next(iter(self._reached), None)
        return other is not None and never_sent(exc) and not await can_connect(other)

    async def wait(self, name: str, base_url: str) -> None:
        """Return when the request should be sent again. Raises NetworkLost at the limit."""
        outage = self._outages.get(base_url)
        if outage is None:
            outage = self._outages[base_url] = _Outage(name)
            if self._limit(outage) <= 0:
                self._give_up(base_url, outage)
            logger.get_logger().warning(
                f"Can't reach {name}. Is the network down? Waiting up to {format_wait(self._limit(outage))} "
                "for it to come back, then carrying on from here."
            )
        async with outage.lock:  # several requests may be waiting: send one per check
            if outage.over:
                return
            delay = CHECK_DELAYS[min(outage.checks, len(CHECK_DELAYS) - 1)]
            outage.checks += 1
            outage.next_check = _now() + delay
            while not outage.over and (left := outage.next_check - _now()) > 0:
                if _now() - outage.since >= self._limit(outage):
                    self._give_up(base_url, outage)
                self._show()
                await _sleep(min(1.0, left))
            self._show()

    def reached(self, base_url: str) -> None:
        """The server answered: any outage is over."""
        self._reached.add(base_url)
        outage = self._outages.pop(base_url, None)
        if outage is None:
            return
        outage.over = True
        self._show()
        logger.get_logger().success(
            f"{outage.name} can be reached again after {format_wait(_now() - outage.since)}. Carrying on."
        )

    def close(self) -> None:
        self._outages.clear()
        self._show()

    def _limit(self, outage: _Outage) -> float:
        if self._stop_at is None:
            return GIVE_UP_AFTER_SECONDS
        return max(0.0, min(GIVE_UP_AFTER_SECONDS, self._stop_at - outage.since))

    def _give_up(self, base_url: str, outage: _Outage) -> None:
        limit = self._limit(outage)
        self._outages.pop(base_url, None)
        self._show()
        if limit < GIVE_UP_AFTER_SECONDS:
            raise NetworkLost(f"The time limit was reached while {outage.name} could not be reached.", time_limit=True)
        raise NetworkLost(f"{outage.name} could not be reached for {format_wait(limit)}.")

    def _show(self) -> None:
        show = getattr(logger.get_logger(), "set_alert", None)
        if show is None:
            return
        if not self._outages:
            show(None)
            return
        names = " or ".join(sorted({outage.name for outage in self._outages.values()}))
        waited = format_wait(_now() - min(outage.since for outage in self._outages.values()))
        left = math.ceil(min(outage.next_check for outage in self._outages.values()) - _now())
        what = f"Trying again in {left} s" if left > 0 else "Trying again now"
        show(f"[NO CONNECTION] Can't reach {names} ({waited} so far). {what}. Ctrl-C stops.")


_current: ContextVar[NetworkWait | None] = ContextVar("oatgrass_network_wait", default=None)


def current() -> NetworkWait | None:
    return _current.get()


@contextlib.contextmanager
def waiting_for_network(stop_at: float | None = None) -> Iterator[NetworkWait]:
    """Tracker requests made inside wait for a lost network. ``stop_at``: the run's time limit."""
    network = NetworkWait(stop_at)
    token = _current.set(network)
    try:
        yield network
    finally:
        _current.reset(token)
        network.close()


def waits_for_network(job: Callable[..., Awaitable[_T]]) -> Callable[..., Awaitable[_T]]:
    """Decorator: the whole job runs in ``waiting_for_network``, inside its own ``max_minutes`` if it has one."""
    signature = inspect.signature(job)

    @functools.wraps(job)
    async def run(*args: Any, **kwargs: Any) -> _T:
        minutes = signature.bind(*args, **kwargs).arguments.get("max_minutes")
        with waiting_for_network(_now() + minutes * 60 if minutes else None):
            return await job(*args, **kwargs)

    return run
