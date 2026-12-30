"""Oatgrass's side of pacing: settings, progress text and error wording.

The pacing itself (rules, shared state, when a call may go) is the Sagegrass library's.
``wait_for_turn`` follows its steps for one request and returns the ticket, on which
the caller reports the result.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import time  # noqa: F401  (tests move its clock)
from typing import Any, Awaitable, Callable

import sagegrass

from oatgrass import logger
from oatgrass.__version__ import __version__
from oatgrass.activity import activity
from oatgrass.ledger import ledger as run_ledger
from oatgrass.progress_timing import format_progress_bar
from oatgrass.tracker_profile import (
    behaves_as,
    resolve_estimated_seconds_per_request,
)

# How Oatgrass is named in the shared pacing file.
sagegrass.set_client_id(f"oatgrass/{__version__}")


class _SagegrassDebugForwarder(logging.Handler):
    """Send the pacing library's debug detail to Oatgrass's own debug log."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            logger.get_logger().debug(f"[pacing via sagegrass] {record.getMessage()}")
        except Exception:
            return


def _forward_sagegrass_debug_log() -> None:
    lib_log = logging.getLogger(sagegrass.LOGGER_NAME)
    if not any(isinstance(h, _SagegrassDebugForwarder) for h in lib_log.handlers):
        lib_log.addHandler(_SagegrassDebugForwarder())
    lib_log.setLevel(logging.DEBUG)
    lib_log.propagate = False


_forward_sagegrass_debug_log()

# The rules themselves live in the Sagegrass library (sagegrass.profiles); these
# names are Oatgrass's view of them, for display and settings.
GAZELLE_MIN_INTERVAL_SECONDS = sagegrass.profiles.RED.min_interval
GAZELLE_WAIT_LOG_THRESHOLD_SECONDS = 1.75
GAZELLE_PACING_STATUS_THRESHOLD_SECONDS = 6.0
# The longest one request waits before the scan ends with the results so far. A pause made by
# hand (``oatgrass pacing pause``) doesn't count: that is waited out.
MAX_WAIT_SECONDS = 1800.0

# ---------------------------------------------------------------------------
# FEATURE FLAG: minimum spacing between calls on a server that publishes a
# cost budget ("budget mode").
#
# The library's default is sagegrass.profiles.OPS.min_interval, now 2.05 s, and it
# holds whatever the budget pays for. This setting can only make Oatgrass slower
# than that. Servers WITHOUT a budget never read it; they keep their own
# profile's spacing.
#
# How to change it (first one found wins):
#   1. environment variable  OATGRASS_BUDGET_MIN_INTERVAL=<seconds>
#   2. config.toml           [advanced]  budget_min_interval_seconds = <seconds>
#   3. the library's own pace
#
# The --slow multiplier still applies on top. The cost budget itself is
# unaffected: spacing never lets Oatgrass spend more than the balance allows.
# ---------------------------------------------------------------------------
BUDGET_MIN_INTERVAL_ENV = "OATGRASS_BUDGET_MIN_INTERVAL"
BUDGET_MIN_INTERVAL_HARD_FLOOR = sagegrass.profiles.OPS.min_interval
BUDGET_MIN_INTERVAL_DEFAULT = BUDGET_MIN_INTERVAL_HARD_FLOOR

DISCOGS_MAX_CONCURRENT_REQUESTS = 25


_slow_mode_concurrent_runs: int | None = None  # --slow T: tools sharing the account in all
_unseen_tools: int | None = None  # --unseen N: how many of them are outside Sagegrass (None: T-1)
_high_priority = False  # --priority
# The Limiters of this process, one per tracker and setting.
_limiters: dict[tuple, sagegrass.Limiter] = {}
# How many sessions were last seen on each tracker, for display and estimates.
_last_known_participant_count_by_tracker: dict[str, int] = {}


_slow_mode_notice_emitted = False


def set_slow_mode_concurrent_runs(concurrent_runs: int | None, unseen: int | None = None) -> None:
    """Set ``--slow T`` (tools sharing the account in all) and ``--unseen N``.

    ``unseen`` alone means T = N + 1. Without it, N = T - 1 (0.6's meaning).
    Each tracker's value is declared to the shared state at this run's first call.
    """
    global _slow_mode_concurrent_runs, _unseen_tools, _slow_mode_notice_emitted
    _slow_mode_notice_emitted = False
    _seen_sharing.clear()
    _sharing_warned.clear()
    if concurrent_runs is None and unseen is None:
        _slow_mode_concurrent_runs = _unseen_tools = None
        return
    total = int(unseen) + 1 if concurrent_runs is None else int(concurrent_runs)
    if total < 2:
        raise ValueError("--slow takes a number of tools, 2 or more.")
    if unseen is not None and not 1 <= int(unseen) <= total - 1:
        if total == 2:
            raise ValueError("With --slow 2, --unseen can only be 1.")
        raise ValueError(f"With --slow {total}, --unseen must be 1 to {total - 1}.")
    _slow_mode_concurrent_runs = total
    _unseen_tools = None if unseen is None else int(unseen)


def get_unseen_tools() -> int | None:
    """``--unseen N`` as given, or N = T - 1 when only ``--slow T`` was given; None when unset."""
    if _slow_mode_concurrent_runs is None:
        return None
    return _slow_mode_concurrent_runs - 1 if _unseen_tools is None else _unseen_tools


def set_high_priority(on: bool) -> None:
    """``--priority``: this run's calls go ahead of calls that have waited less than a minute."""
    global _high_priority
    _high_priority = bool(on)


def describe_sharing_flags(total: int, unseen: int) -> str:
    """The flags for a value, as a user would type them."""
    return f"--slow {total}" if unseen == total - 1 else f"--slow {total} --unseen {unseen}"


_budget_min_interval_from_config: float | None = None
_spacing_warnings: set[str] = set()  # already shown: the setting is read again for every call


def set_budget_min_interval(seconds: float | None) -> None:
    """Apply the config.toml ``[advanced] budget_min_interval_seconds`` value (None: unset)."""
    global _budget_min_interval_from_config
    _spacing_warnings.clear()
    _budget_min_interval_from_config = None if seconds is None else float(seconds)


def _warn_about_spacing(message: str) -> None:
    if message not in _spacing_warnings:
        _spacing_warnings.add(message)
        logger.get_logger().warning(message)


def _clamp_budget_min_interval(value: float, source: str) -> float:
    if value != value or value in (float("inf"), float("-inf")):
        _warn_about_spacing(f"Ignoring non-finite budget minimum spacing from {source}.")
        return BUDGET_MIN_INTERVAL_DEFAULT
    if value < BUDGET_MIN_INTERVAL_HARD_FLOOR:
        _warn_about_spacing(
            f"Budget minimum spacing {value}s from {source} is below the safe floor; "
            f"using {BUDGET_MIN_INTERVAL_HARD_FLOOR}s."
        )
        return BUDGET_MIN_INTERVAL_HARD_FLOOR
    return value


def describe_budget_min_interval() -> tuple[float, str]:
    """(seconds, source) for the budget-mode minimum spacing; see the FEATURE FLAG note above."""
    raw = os.environ.get(BUDGET_MIN_INTERVAL_ENV)
    if raw is not None and raw.strip():
        try:
            return _clamp_budget_min_interval(float(raw), f"${BUDGET_MIN_INTERVAL_ENV}"), "environment"
        except ValueError:
            _warn_about_spacing(
                f"Ignoring {BUDGET_MIN_INTERVAL_ENV}={raw!r}: not a number of seconds."
            )
    if _budget_min_interval_from_config is not None:
        return _clamp_budget_min_interval(_budget_min_interval_from_config, "config.toml [advanced]"), "config"
    return BUDGET_MIN_INTERVAL_DEFAULT, "default"


def get_budget_min_interval() -> float:
    """Minimum seconds between calls on a budgeted server (before the --slow multiplier)."""
    return describe_budget_min_interval()[0]


def get_slow_mode_concurrent_runs() -> int | None:
    """Return the active slow-mode target run count."""
    return _slow_mode_concurrent_runs


def get_slow_mode_multiplier() -> float:
    """How much slower calls go with --slow: T / (T - N)."""
    total, unseen = get_slow_mode_concurrent_runs(), get_unseen_tools()
    if total is None or unseen is None:
        return 1.0
    return total / (total - unseen)


def get_effective_interval(base_interval_seconds: float) -> float:
    """Return the active pacing interval for a base interval."""
    return max(0.0, float(base_interval_seconds)) * get_slow_mode_multiplier()


def get_last_known_participant_count(tracker_name: str) -> int:
    """Last participant count observed for this tracker across any scope, or
    1 (assume alone) before any reservation has been made yet this process."""
    return _last_known_participant_count_by_tracker.get(tracker_name.upper(), 1)


# (tracker name, action) -> (cost, units in a window, seconds in a window), once a budgeted server's reply has shown them.
_budget_estimate_inputs: dict[tuple[str, str], tuple[int, int, float]] = {}


def _budget_seconds_per_request(tracker_name: str, action: str | None) -> float | None:
    """Sustained seconds per call implied by the live budget, or None when it isn't known yet."""
    known = _budget_estimate_inputs.get((tracker_name.upper(), action or ""))
    if known is None:
        return None
    cost, capacity, window_seconds = known
    return max(get_budget_min_interval(), cost * window_seconds / capacity)


def estimate_pacing_wait_seconds(
    tracker_name: str,
    action: str | None,
    remaining_requests: int,
    active_participant_count: int | None = None,
) -> float | None:
    """Rough projected wait time for `remaining_requests` more calls to this
    tracker/action, from the pacing rule -- a display estimate, not a
    scheduling decision."""
    per_request = _budget_seconds_per_request(tracker_name, action)
    if per_request is None:
        per_request = resolve_estimated_seconds_per_request(tracker_name)
    if active_participant_count is None:
        active_participant_count = get_last_known_participant_count(tracker_name)
    return get_effective_interval(per_request) * max(1, active_participant_count) * max(0, remaining_requests)


def _describe_hold(total: int, unseen: int) -> str:
    tools = "tool" if unseen == 1 else "tools"
    return f"holding {unseen}/{total} of the API allowance for {unseen} other {tools}"


def describe_slow_mode() -> str | None:
    """Return a user-facing description of active slow mode."""
    total, unseen = get_slow_mode_concurrent_runs(), get_unseen_tools()
    if total is None or unseen is None:
        return None
    return f"Slow mode active: {_describe_hold(total, unseen)} ({describe_sharing_flags(total, unseen)})."


def describe_slow_mode_once() -> str | None:
    """Like describe_slow_mode(), but only the first call in a session returns it.

    For screen-only, no-log-file contexts that redraw repeatedly (the
    interactive menu loop, --verify). Search workflows get their own log file
    and should call describe_slow_mode() directly. Resets whenever slow mode
    is (re)configured via set_slow_mode_concurrent_runs().
    """
    global _slow_mode_notice_emitted
    if _slow_mode_notice_emitted:
        return None
    description = describe_slow_mode()
    _slow_mode_notice_emitted = description is not None
    return description


class PacingCoordinationUnavailable(RuntimeError):
    """Oatgrass can't pace this call safely, so it was not sent. Stops the run.

    Worded for users: Sagegrass is a name they don't know, and database errors don't help
    them, so both stay in the debug log.
    """


class BudgetPacingUnsafe(PacingCoordinationUnavailable):
    """A call on a server that charges by cost that would be refused, or whose price can't be read.

    OPS charges refused calls, so sending one to "see what happens" costs budget and
    counts against the account.
    """


class CostListUnavailable(BudgetPacingUnsafe):
    """The list of API call costs could not be read. It may work in a moment."""


class PacingWaitTooLong(PacingCoordinationUnavailable):
    """The tracker needs a longer pause than one request waits for. The results so far are kept."""

    ends_run = True


class UnknownBudgetAction(BudgetPacingUnsafe):
    """The tracker's cost list doesn't have this action, so it would be refused."""


def _in_our_words(exc: sagegrass.SagegrassError, tracker_name: str, action: str | None) -> PacingCoordinationUnavailable:
    """A Sagegrass error as Oatgrass says it. The original goes to the debug log."""
    logger.get_logger().debug(f"Sagegrass did not allow a call: {exc}")
    name, answer = tracker_name.upper(), exc.answer
    if exc.code == "RT11":
        return PacingWaitTooLong(
            f"{name} needs a pause of {_format_whole_seconds(answer.wait_seconds or 0)} before the next call, "
            "which is too long to wait for."
            + (
                f" WARNING: That is more than a day, so {name} may have sent a wrong figure. Contact {name}'s staff."
                if (answer.wait_seconds or 0) > 86_400 else ""
            )
        )
    if exc.code == "RT51":
        return CostListUnavailable(
            f"{name}: no calls sent, because its list of API call costs could not be read. "
            f"{name} may be down, or the url for {name} in your config file may be wrong. If the url is right, try again in about ten minutes."
        )
    if exc.code == "RX51":
        kind = UnknownBudgetAction if answer.reason == "not_listed" else BudgetPacingUnsafe
        return kind(f"{name}: not sent, because {answer.reason_text}.")
    if exc.code == "RX52":
        return BudgetPacingUnsafe(
            f"{name}: not sent, because {name} did not accept the request for its list of API call costs ({answer.cause}). "
            f"Check the API key and the url in config.toml. If both are right, {name} may be down, or a security page may be in the way."
        )
    if exc.code == "RX62":
        if answer.reason == "no_result_yet":
            return PacingCoordinationUnavailable(f"Oatgrass stopped because {answer.calls} calls went unreported for 60 seconds.")
        return PacingCoordinationUnavailable(f"Oatgrass did not report the result of a call to {name}. This is a bug in Oatgrass.")
    if exc.code == "RX61":
        return PacingCoordinationUnavailable(
            f"Shared rate limiting is unavailable on this computer; cannot continue safely: {answer.reason_text}. "
            "If the file is damaged: stop Oatgrass and every other script that shares it, delete it, wait a minute, and start them again."
        )
    return PacingCoordinationUnavailable(
        "Shared rate limiting is unavailable on this computer; cannot continue safely. (A scan with --debug logs the details.)"
    )


def _limiter(base_url: str, tracker_name: str, min_interval: float | None = None) -> sagegrass.Limiter:
    """This run's Limiter for a tracker. Kept, because it remembers results it could not save yet."""
    profile, own = sagegrass.get_profile(behaves_as(tracker_name)), min_interval or 0.0
    if profile.charged:
        gap = get_budget_min_interval()
        if gap > profile.min_interval:  # what the user has set holds for every session
            profile = dataclasses.replace(profile, min_interval=gap)
        own = 0.0
    # The library has its own pace
    own = get_effective_interval(own) if own > profile.min_interval else 0.0
    slow, unseen = get_slow_mode_concurrent_runs(), get_unseen_tools()
    key = (sagegrass.state_path(), sagegrass.session_id(), base_url, tracker_name.lower(), profile, own, slow, unseen)
    if key not in _limiters:
        _limiters[key] = sagegrass.Limiter(
            profile, base_url, label=tracker_name, min_interval=own, slow=slow, unseen=unseen
        )
    return _limiters[key]


def _whole_seconds(seconds: float) -> int:
    return max(0, int(round(float(seconds))))


def _format_whole_seconds(seconds: float) -> str:
    whole_seconds = _whole_seconds(seconds)
    noun = "second" if whole_seconds == 1 else "seconds"
    return f"{whole_seconds} {noun}"


def _format_pacing_subject(tracker_name: str, action: str | None) -> str:
    if action:
        return f"{tracker_name.upper()} {action}"
    return f"{tracker_name.upper()} API"


def _format_pacing_status(
    *,
    tracker_name: str,
    action: str | None,
    wait_seconds: float,
    active_participant_count: int,
    wait_total_seconds: float | None = None,
    budget_cost: int | None = None,
    budget_balance: int | None = None,
    budget_reserve: int = 0,
) -> str:
    subject = _format_pacing_subject(tracker_name, action)
    detail = (
        f"{active_participant_count} sessions sharing"
        if active_participant_count != 1
        else "1 session"
    )
    if budget_cost is not None and budget_balance is not None:
        needs = f"needs {budget_cost}" + (f"; {budget_reserve} kept free" if budget_reserve else "")
        detail = f"budget {budget_balance} ({needs}); {detail}"
    bar = ""
    if wait_total_seconds and wait_total_seconds > 0:
        elapsed_fraction = 1.0 - (max(0.0, wait_seconds) / wait_total_seconds)
        # Narrower than the task line's bar, and "Ns" not "N seconds": this
        # line shares its 80 columns with a lot of other wording.
        bar = f" {format_progress_bar(elapsed_fraction, width=15)}"
    return f"[pacing] {subject} wait: {_whole_seconds(wait_seconds)}s left; {detail}{bar}"


def _note_sessions(tracker_name: str, sessions: int) -> None:
    """Remember how many sessions share the tracker, and say so when that changes."""
    previous = _last_known_participant_count_by_tracker.get(tracker_name.upper())
    _last_known_participant_count_by_tracker[tracker_name.upper()] = sessions
    if previous is None or previous == sessions:
        return
    noun, verb = ("session", "is") if sessions == 1 else ("sessions", "are")
    logger.get_logger().progress(f"[pacing] {sessions} OATGRASS {noun} {verb} sharing {tracker_name.upper()}'s limit.")


# tracker name -> the (T, N) setting this run last saw (None: none), for change notices
_seen_sharing: dict[str, tuple[int, int] | None] = {}
_sharing_warned: set[str] = set()


def _sharing_notices(tracker_name: str, answer: sagegrass.Answer) -> None:
    """Tell the user when the shared --slow/--unseen value is joined, changed or cleared,
    and when more runs share a tracker than it leaves room for."""
    name, log = tracker_name.upper(), logger.get_logger()
    sharing = None if answer.total_tools is None else (answer.total_tools, answer.unseen_tools)
    first = name not in _seen_sharing
    previous = _seen_sharing.get(name)
    _seen_sharing[name] = sharing
    if sharing is None:
        if previous is not None:
            log.warning(f"{name}: {describe_sharing_flags(*previous)} was cleared.")
        return
    mine = sharing == (get_slow_mode_concurrent_runs(), get_unseen_tools())
    flags = describe_sharing_flags(*sharing)
    if first and not mine:
        log.info(f"{name}: {_describe_hold(*sharing)} ({flags}, set by another run).")
    elif previous is not None and previous != sharing:
        who = "this run" if mine else "another run"
        log.warning(f"{name}: {describe_sharing_flags(*previous)} -> {flags}, set by {who}.")
    room = sharing[0] - sharing[1]
    if (answer.sessions or 1) > room and name not in _sharing_warned:
        _sharing_warned.add(name)
        log.warning(f"{name}: {answer.sessions} active Oatgrass sessions, but {flags} leaves room for {room}.")


def _whose(answer: sagegrass.Answer) -> str:
    return "program on this network" if answer.account_or_network == "network" else "tool"


def _notice_text(answer: sagegrass.Answer) -> tuple[str, bool]:
    """(Oatgrass's words for a Sagegrass notice, whether it is a warning)."""
    name = answer.service
    hint = "" if get_slow_mode_concurrent_runs() is not None else " If it keeps running, start Oatgrass with --slow 2."
    if answer.code == "RA21":
        pace = "its usual pace" if answer.share == 1 else f"{answer.share} of its usual pace"
        return f"{name}: no refusals lately. Oatgrass is going back to {pace}.", False
    if answer.code == "RN21":
        return (
            f"{name} refused a call, so Oatgrass is slowing to {answer.share} of its usual pace. "
            f"Another {_whose(answer)} may be using your {answer.account_or_network}.{hint}", True
        )
    if answer.code == "RN22":
        return (
            f"{name} is still refusing calls. Oatgrass has paused it for {_format_whole_seconds(answer.wait_seconds or 0)}. "
            f"Check for another {_whose(answer)} using your {answer.account_or_network}.", True
        )
    if answer.code == "RN31":
        calls = "call" if answer.outside_calls == 1 else "calls"
        if answer.account_or_network == "network":
            return f"{name}: another program on this network is using {name} (at least {answer.outside_calls} {calls} in the last minute).{hint}", True
        seen = f"another tool is using this account's API budget ({answer.outside_calls} {calls} this window)"
        return f"{name}: {seen}. Oatgrass is leaving room for it.{hint}", True
    if answer.code == "RN41":
        flags = describe_sharing_flags(answer.total_tools or 2, answer.unseen_tools or 1)
        return f"{name}: runs disagree on --slow/--unseen; holding the more cautious {flags}.", True
    return str(answer), answer.code.startswith("RN")


def show_notices(answer: sagegrass.Answer) -> None:
    """Show what Sagegrass says is worth telling, once. A display problem never fails a request."""
    for notice in answer.notices:
        try:
            text, warn = _notice_text(notice)
            log = logger.get_logger()
            (log.warning if warn else log.info)(f"{text} ({notice.code})")
        except Exception as exc:  # noqa: BLE001
            logger.get_logger().debug(f"rate limiting notice failed: {type(exc).__name__}")


class _PacingDisplay:
    """Oatgrass's progress text while one request waits for its turn."""

    def __init__(self, tracker_name: str, action: str | None) -> None:
        self.tracker_name = tracker_name
        self.action = action
        self.waited = 0.0
        self.status_started = False
        self.status_total: float | None = None

    def wait(self, step: sagegrass.Answer) -> None:
        log = logger.get_logger()
        name = self.tracker_name.upper()
        subject = f"{name} {self.action or 'request'}"
        if step.reason == "manual":
            activity.paused(name)
            if not getattr(log, "alert_active", False):
                log.status(f"{name} is paused by you. Run 'oatgrass pacing resume' to continue.")
            self.status_started, self.status_total = False, None
            return
        left = step.wait_seconds or 0.0
        if self.waited == 0:
            log.debug(
                f"Rate limiting detail: waiting {left:.3f}s before next {name} API call using shared Sagegrass rate limiting; "
                f"action={self.action or '-'} reason={step.reason} sessions={step.sessions} cost={step.cost} balance={step.balance}"
            )
        activity.pacing(subject, left)
        if not getattr(log, "show_pacing_status", True):
            return
        if self.status_started or self.waited + left > GAZELLE_PACING_STATUS_THRESHOLD_SECONDS:
            if not self.status_started:
                self.status_total = left
            self.status_started = True
            kept = 0
            if step.capacity and step.total_tools:
                kept = step.capacity * (step.unseen_tools or 0) // step.total_tools
            budget = step.reason == "budget"
            log.status(
                _format_pacing_status(
                    tracker_name=self.tracker_name,
                    action=self.action,
                    wait_seconds=left,
                    active_participant_count=step.sessions or 1,
                    wait_total_seconds=self.status_total,
                    budget_cost=step.cost if budget else None,
                    budget_balance=step.balance if budget else None,
                    budget_reserve=kept if budget else 0,
                )
            )

    def done(self) -> None:
        if self.waited <= 0:
            return
        log = logger.get_logger()
        log.debug(
            "Rate limiting detail: shared Sagegrass wait complete; "
            f"tracker={self.tracker_name.upper()} action={self.action or '-'} total_wait={self.waited:.3f}s"
        )
        if self.status_started and not getattr(log, "alert_active", False):
            log.progress(
                f"[paced] waited {_format_whole_seconds(self.waited)} for "
                f"{_format_pacing_subject(self.tracker_name, self.action)}"
            )


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _get_costs(ticket: sagegrass.Ticket, get_costs: Callable[[], Awaitable[tuple[Any, dict]]]) -> sagegrass.Answer:
    from oatgrass.search.resilience import KeyRefused, never_sent

    try:
        cost_list, facts = await get_costs()
    except BaseException as exc:
        # A refused key: it wasn't sent, or the reply said so. Either way the service is fine, so no pause.
        ticket.not_sent() if never_sent(exc) or isinstance(exc, KeyRefused) else ticket.no_reply()
        raise
    return ticket.costs(cost_list, **facts)


async def wait_for_turn(
    base_url: str,
    tracker_name: str,
    action: str | None = None,
    *,
    get_costs: Callable[[], Awaitable[tuple[Any, dict]]] | None = None,
    min_interval: float | None = None,
) -> sagegrass.Ticket:
    """Wait until one request may go, and return its ticket. Send at once, inside ``with ticket:``, then ``observe()``.

    ``get_costs`` sends this tracker's request for its cost list and returns (parsed JSON, what ``Ticket.costs()``
    needs to know about the reply). ``min_interval``: Oatgrass's own spacing, used only when slower than the library's.
    Raises, with nothing sent, a PacingCoordinationUnavailable, or whatever ``get_costs`` raised.
    """
    limiter = _limiter(base_url, tracker_name, min_interval)
    display = _PacingDisplay(tracker_name, action)

    def begin() -> sagegrass.Ticket:
        return limiter.begin(action or "request", max_wait=MAX_WAIT_SECONDS, priority="high" if _high_priority else "normal")

    ticket, paused, step = begin(), False, None
    try:
        while True:
            try:
                step = await _get_costs(ticket, get_costs) if step is not None and step.code == "RD02" else ticket.next()
            except sagegrass.TryLater as exc:
                # A pause made by hand is waited out, however long, and doesn't use up the time limit.
                if exc.code != "RT12" and not (exc.code == "RT11" and paused):
                    raise
                ticket, paused, step = begin(), exc.code == "RT12", None
                continue
            show_notices(step)
            _note_sessions(tracker_name, step.sessions or 1)
            _sharing_notices(tracker_name, step)
            if step.code == "RD01":
                break
            if step.code == "RD02":
                if get_costs is None:
                    ticket.not_sent()
                    raise BudgetPacingUnsafe(f"{tracker_name.upper()} charges for calls, and Oatgrass can't ask it for the prices.")
                continue
            if step.code != "RD03":
                raise PacingCoordinationUnavailable(f"Unexpected answer from Sagegrass: {step.code}")
            paused = step.reason == "manual"
            display.wait(step)
            await _sleep(step.ask_again_seconds or 0.5)
            display.waited += step.ask_again_seconds or 0.5
    except sagegrass.SagegrassError as exc:
        raise _in_our_words(exc, tracker_name, action) from exc
    except BaseException as exc:
        # Out of the line, so nobody waits for this call
        ticket.__exit__(type(exc), exc, exc.__traceback__)
        raise
    display.done()
    # A new ticket after a pause by hand starts at 0
    ticket.waited_seconds = max(ticket.waited_seconds, display.waited)
    if ticket.cost is not None and step.capacity and step.window_seconds:
        _budget_estimate_inputs[(tracker_name.upper(), action or "")] = (ticket.cost, step.capacity, step.window_seconds)
        run_ledger.record_budget_rate(tracker_name, step.capacity, step.window_seconds)
    return ticket


def _reset_gazelle_rate_limits_for_tests() -> None:
    """Forget everything this process knows about pacing, and start a new shared file."""
    _last_known_participant_count_by_tracker.clear()
    _budget_estimate_inputs.clear()
    _limiters.clear()
    sagegrass.limiter._told.clear()
    sagegrass.state_path().unlink(missing_ok=True)
    set_slow_mode_concurrent_runs(None)
    set_high_priority(False)


DISCOGS_BASE_URL = "https://api.discogs.com"
