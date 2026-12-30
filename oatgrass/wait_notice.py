"""A replaced-in-place "still waiting" line for anything slow, trackers and Discogs alike.

Waiting on a server used to be silent: a request sat until its timeout, then a
back-off slept, with nothing on screen to say what was happening. WaitNotice
shows one status line while the wait lasts ("waiting for reply, 6s so far", or
a retry countdown) and clears it afterwards.

It goes through logger.status(), the same idiom the pacing waits use, so it
sits under the live task line when a live region is open and overwrites itself
in place otherwise.

It is purely cosmetic and must never get in the way of a request: every display
call is guarded, and stopping it never awaits.
"""

from __future__ import annotations

import asyncio
import time
from typing import Callable

from oatgrass import logger

# A reply that takes longer than this gets a "waiting for reply" line; faster
# ones stay quiet so quick requests do not flicker.
IN_FLIGHT_NOTICE_GRACE_SECONDS = 2.0


class WaitNotice:
    """A replaced-in-place status line shown while the client is waiting.

    Used for a request that is waiting on the server ("waiting for reply, 6s so
    far") and for the sleep between retries ("retrying in 8s ... 5s left"), the
    two places that used to be silent. It goes through logger.status(), so it
    sits under the live task line when one is open and overwrites itself in
    place otherwise, the same way pacing waits do.

    It is purely cosmetic and must never get in the way of a request: every
    display call is guarded, and stopping it never awaits.
    """

    def __init__(
        self,
        render: Callable[[int], str],
        *,
        grace: float,
        interval: float,
        immediate: bool = False,
        on_enter: Callable[[], None] | None = None,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        """on_enter / on_exit let a caller record the wait elsewhere (for example in
        the shared HTTP activity tracker). on_exit runs once, when the wait ends or
        stop() is called, whichever comes first."""
        self._render = render
        self._on_enter = on_enter
        self._on_exit = on_exit
        self._exited = False
        self._grace = grace
        self._interval = interval
        self._immediate = immediate
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._started = 0.0
        self._shown = False

    async def __aenter__(self) -> "WaitNotice":
        self._started = time.monotonic()
        self._call(self._on_enter)
        if self._immediate:
            self._show()
        self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        self.stop()
        return False

    def stop(self) -> None:
        """Stop ticking and clear the line. Safe to call more than once."""
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
        if not self._exited:
            self._exited = True
            self._call(self._on_exit)
        if self._shown:
            self._shown = False
            self._call(lambda: logger.get_logger().clear_status())

    @staticmethod
    def _call(hook: Callable[[], None] | None) -> None:
        if hook is None:
            return
        try:
            hook()
        except Exception:  # pragma: no cover - cosmetic only
            pass

    def _show(self) -> None:
        try:
            log = logger.get_logger()
            if getattr(log, "live_step_active", False) is True:
                return  # the step line already says this, with a clock
            log.status(self._render(int(time.monotonic() - self._started)))
            self._shown = True
        except Exception:  # pragma: no cover - cosmetic only
            pass

    async def _wait(self, timeout: float) -> bool:
        """True if stopped while waiting. Uses an Event, not asyncio.sleep, so it
        neither busy-loops nor depends on sleep being patched in tests."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def _run(self) -> None:
        # Quiet at first when not immediate, then show and refresh each interval.
        # An immediate notice was already shown by __aenter__, so it only refreshes.
        if not self._immediate:
            if await self._wait(self._grace):
                return
            self._show()
        while not await self._wait(self._interval):
            self._show()
