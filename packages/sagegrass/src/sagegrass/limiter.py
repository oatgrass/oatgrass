"""The steps: a script asks what to do, does it, and reports back.

``limiter.begin(action)`` opens a ticket for one attempt. ``ticket.next()`` and ``ticket.costs()`` say what
to do now, and ``ticket.observe()`` reports the result. Sagegrass runs none of the script's code, never sleeps,
and never sees the request, the login or the reply's content.
"""

from __future__ import annotations

import atexit
import logging
import math
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager, suppress
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterator, Mapping

from . import budget as _budget, lists, turns
from .codes import Answer, SagegrassError, Stop, error
from .identity import exact_host
from .profiles import Profile, get_profile
from .state import Scope, State

DEFAULT_MAX_WAIT_SECONDS = 300.0
HIGH_PRIORITY_SECONDS = 60.0
_PRIORITIES = {"normal": 0.0, "high": HIGH_PRIORITY_SECONDS}

LOGGER_NAME = "sagegrass"
_log = logging.getLogger(LOGGER_NAME)

# Files this process has used, so that it can leave them when it ends.
_used: set[Path] = set()
# What this process has already told its user, by (file, service, domain).
_told: dict[tuple, dict[str, Any]] = {}
# Reports of this process that could not be saved yet, each with its Limiter. One leaves the list only when it is saved.
_unsaved: list[tuple["Limiter", dict[str, Any]]] = []
OUTSIDE_WINDOWS_TO_REPORT = 2


def _leave_at_exit() -> None:
    # The last chance to tell the other scripts
    for limiter in {limiter for limiter, _report in _unsaved}:
        with suppress(SagegrassError), limiter._transaction():
            pass
    for path in _used:
        try:
            if path.exists():
                State(path).leave()
        except SagegrassError:
            continue


def _start_clean_after_fork() -> None:
    _used.clear()
    _told.clear()
    _unsaved.clear()  # the parent saves them


atexit.register(_leave_at_exit)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_start_clean_after_fork)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _http_date(value: Any) -> float | None:
    """An HTTP date in seconds. One without a time zone is in GMT, as HTTP says."""
    try:
        moment = parsedate_to_datetime(value)
        return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _seconds_to_wait(retry_after: Any, date: float | None) -> float | None:
    """``Retry-After`` in seconds. HTTP also allows a date: that counts from the reply's own ``Date``, or from this computer's time."""
    until = _http_date(retry_after) if isinstance(retry_after, str) and _number(retry_after) is None else None
    if until is None:
        return _number(retry_after)
    return until - (time.time() if date is None else date)


class Limiter:
    """Paces one script's calls to one service, together with every other script that uses Sagegrass.

    ``service``: "red", "ops", "discogs" or a ``Profile``. ``base_url``: the server. ``label``: the script's
    own name for the site, for messages. ``min_interval``: the script's own pace, if it wants to go slower
    than Sagegrass's. ``slow`` and ``unseen``: the user's ``--slow T`` and ``--unseen N`` (T tools share the
    account, this one included; N of them don't use Sagegrass; N alone means T = N + 1, T alone N = T - 1).
    ``slow=1`` means that nobody else does, so there is nothing to share.
    """

    def __init__(
        self,
        service: str | Profile,
        base_url: str,
        *,
        label: str | None = None,
        min_interval: float | None = None,
        slow: int | None = None,
        unseen: int | None = None,
        state: State | None = None,
    ) -> None:
        self.profile = get_profile(service)
        self.label = (label or self.profile.name).strip().lower()
        self.scope = Scope.of(self.profile.name, base_url)
        self.host = exact_host(base_url)
        self.min_interval = float(min_interval or 0.0)
        if slow is None and unseen is not None:
            slow = int(unseen) + 1
        alone = slow is None or (int(slow) == 1 and not unseen)
        self.sharing = None if alone else turns.validate_sharing(slow, int(slow) - 1 if unseen is None else unseen)
        self.state = state or State()

    def begin(self, action: str, *, max_wait: float | None = DEFAULT_MAX_WAIT_SECONDS, priority: str = "normal") -> "Ticket":
        """A ticket for one attempt at ``action``. Nothing is reserved until ``next()`` answers RD01.

        ``max_wait``: seconds this ticket may wait in all; None: no limit. ``priority="high"``: ahead of calls
        that have waited less than a minute.
        """
        if not isinstance(action, str) or not action.strip():
            raise ValueError("name the action, such as 'browse'")
        if priority not in _PRIORITIES:
            raise ValueError(f"priority must be one of {', '.join(sorted(_PRIORITIES))}")
        return Ticket(self, action.strip().lower(), None if max_wait is None else max(0.0, float(max_wait)), _PRIORITIES[priority])

    # ------------------------------------------------------------ shared with Ticket

    def _answer(self, code: str, **fields: Any) -> Answer:
        return Answer(code, self.label.upper(), account_or_network=self.profile.counted_per, **fields)

    def _how_to_resume(self) -> str:
        name, service = self.label, self.profile.name
        return f"sagegrass.resume({name!r})" if name == service else f"sagegrass.resume({name!r}, service={service!r})"

    def _memory(self) -> dict[str, Any]:
        return _told.setdefault((self.state.path, self.state.session, self.scope), {"marks": []})

    @contextmanager
    def _transaction(self) -> Iterator[tuple[sqlite3.Connection, float]]:
        """One decision. It also saves this process's reports that had to wait, and forgets those that it has saved."""
        with self.state.transaction() as (conn, now):
            self._join(conn, now)
            waiting = [entry for entry in _unsaved if (entry[0].state.path, entry[0].state.session) == (self.state.path, self.state.session)]
            for limiter, report in waiting:
                limiter._save(conn, now, report)
            yield conn, now
        for entry in waiting:
            with suppress(ValueError):  # another thread has saved it too
                _unsaved.remove(entry)

    def _join(self, conn, now: float) -> None:
        """Say who we are, what limits we know and what the user set."""
        _used.add(self.state.path)
        known = conn.execute(
            "SELECT 1 FROM limits WHERE session = ? AND service = ? AND domain = ?",
            (self.state.session, self.scope.service, self.scope.domain),
        ).fetchone()
        self.state.declare_limits(conn, now, self.scope, self.profile.limits, label=self.label)
        memory = self._memory()
        # Again if the file is new, but not after somebody has reset it.
        if self.sharing is not None and (known is None or memory.get("declared") != self.sharing):
            turns.set_sharing(self.state, conn, now, self.scope, *self.sharing)
            memory["declared"] = self.sharing

    def _save(self, conn, now: float, report: dict[str, Any]) -> float:
        """Write a report, allowing for the time since it was made."""
        facts = dict(report)
        age = max(0.0, now - facts.pop("made"))
        seen, retry_after = facts["seen"], facts["retry_after"]
        if age > 1.0:
            facts["seen"] = None if seen is None or seen.ttl <= age else _budget.Observation(seen.balance, seen.ttl - age, seen.total)
            facts["retry_after"] = max(1.0, retry_after - age) if retry_after and retry_after > 0 else None
        return turns.report(self.state, conn, now, scope=self.scope, **facts)

    def _facts(self, conn, now: float) -> dict[str, Any]:
        """What every answer says about the others."""
        shared = turns.sharing(conn, now, self.scope)
        sessions = conn.execute(
            "SELECT count(*) FROM limits WHERE service = ? AND domain = ?", (self.scope.service, self.scope.domain)
        ).fetchone()[0]
        window = conn.execute(
            "SELECT capacity, window_length FROM budgets WHERE service = ? AND domain = ?", (self.scope.service, self.scope.domain)
        ).fetchone()
        setting = {} if shared.set_by is None else {"total_tools": shared.total, "unseen_tools": shared.unseen}
        return {"sessions": sessions, "capacity": window and window[0], "window_seconds": window and window[1], "share": turns.read_service(conn, self.scope).share, **setting}

    def _notices(self, conn, now: float) -> tuple[Answer, ...]:
        """What changed since this process last heard: refusals, recovery, two settings that differ."""
        memory, notices = self._memory(), []
        service = turns.read_service(conn, self.scope)
        if service.refusals and service.burst != memory.get("burst"):
            code = "RN22" if service.refusals > turns.SLOWEST_STEP else "RN21"
            notices.append(self._answer(code, refusals=service.refusals, share=service.share, wait_seconds=max(0.0, service.pause_until - now)))
        elif service.share > memory.get("share", service.share):
            notices.append(self._answer("RA21", share=service.share))
        memory.update(burst=service.burst, share=service.share)
        shared = turns.sharing(conn, now, self.scope)
        setting = (shared.total, shared.unseen) if shared.disagreement else None
        if setting and setting != memory.get("disagreement"):
            notices.append(self._answer("RN41", total_tools=shared.total, unseen_tools=shared.unseen))
        memory["disagreement"] = setting
        return tuple(notices)

    def _outside_use(self, conn, now: float, info: Any, seen: _budget.Observation | None, sent: float) -> tuple[Answer, ...]:
        """RN31, once: the service counted more calls than Sagegrass's sessions made, in two windows."""
        if seen is not None and seen.total is not None:
            if (window := turns.window_length(conn, self.scope)) is None:
                return ()
            counted, since = seen.total, sent - max(0.0, window - seen.ttl) - _budget.WINDOW_TOLERANCE_SECONDS
        elif isinstance(info, Mapping) and (used := _number(info.get("used"))) is not None:
            counted, window = int(used), self.profile.default_rule.seconds
            # Discogs still counts some calls that are over a minute old (seen at 71 s), so our own from the minute before may be among them.
            since = now - 2 * window
        else:
            return ()
        ours = conn.execute(
            "SELECT count(*) FROM attempts WHERE service = ? AND domain = ? AND sent > ?",
            (self.scope.service, self.scope.domain, since),
        ).fetchone()[0]
        memory = self._memory()
        marks = memory["marks"]
        if counted <= ours:
            return ()
        if not marks or since - marks[-1] >= window * 0.5:
            marks.append(since)
        if len(marks) < OUTSIDE_WINDOWS_TO_REPORT or memory.get("outside"):
            return ()
        memory["outside"] = True
        return (self._answer("RN31", outside_calls=counted - ours),)


class Ticket:
    """One attempt. Use it in a ``with`` block, which reports a failure by itself."""

    def __init__(self, limiter: Limiter, action: str, max_wait: float | None, head_start: float) -> None:
        self.action = action
        self.max_wait = max_wait
        self.cost: int | None = None  # what the call costs, once known
        self.waited_seconds = 0.0  # from the first question to RD01
        self._limiter = limiter
        self._head_start = head_start
        self._attempt, self._list_attempt = str(uuid.uuid4()), str(uuid.uuid4())
        self._began: float | None = None
        self._sent: dict[str, float] = {}  # when RD01 ("call") and RD02 ("list") were given
        self._due: str | None = None  # which of the two has no report yet

    # ------------------------------------------------------------ asking

    def next(self) -> Answer:
        """What to do now: RD01 (send the call), RD02 (get the cost list) or RD03 (wait, then ask again).

        Raises, with nothing sent, if the call can't go.
        """
        if "call" in self._sent:
            raise ValueError("this ticket was already told to send; a new attempt needs a new ticket")
        if self._due == "list":
            raise ValueError("report the cost list with costs() first")
        limiter = self._limiter
        with limiter._transaction() as (conn, now):
            if self._began is None:
                self._began = now
            answer = self._decide(conn, now)
        if not answer.code.startswith("RD"):
            raise error(answer)
        return answer

    def _decide(self, conn, now: float) -> Answer:
        limiter = self._limiter
        call = turns.Call(
            self._attempt, self._list_attempt, limiter.scope, limiter.host, self.action, head_start=self._head_start,
            list_action=limiter.profile.cost_list_entry, label=limiter.label, not_before=self._own_pace(),
        )
        try:
            turn = turns.next_step(limiter.state, conn, now, call)
        except turns.Never as never:
            self._withdraw(conn)
            return self._why_never(never)
        facts = {**limiter._facts(conn, now), "balance": turn.balance, "cost": turn.cost, "notices": limiter._notices(conn, now)}
        if turn.go:
            self._due = turn.what
            self._sent[turn.what] = limiter._memory()["sent"] = now
            if turn.what == "list":
                return limiter._answer("RD02", **facts)
            self.cost, self.waited_seconds = turn.cost, now - self._began
            return limiter._answer("RD01", **facts)
        waited = now - self._began
        if self.max_wait is not None and waited + (turn.wait_seconds or 0.0) > self.max_wait or (
            turn.reason == "manual" and self.max_wait is not None and waited >= self.max_wait
        ):
            self._withdraw(conn)
            if turn.reason == "manual":
                return limiter._answer("RT12", max_wait=self.max_wait, reason="manual", reason_text=limiter._how_to_resume())
            return limiter._answer("RT11", wait_seconds=turn.wait_seconds, max_wait=self.max_wait, reason=turn.reason)
        ask_again = turn.ask_again_seconds
        if self.max_wait is not None:  # not after its time is up
            ask_again = min(ask_again, max(turns.SHORTEST_SLEEP_SECONDS, self.max_wait - waited))
        return limiter._answer("RD03", wait_seconds=turn.wait_seconds, ask_again_seconds=ask_again, reason=turn.reason, **facts)

    def _own_pace(self) -> float:
        """The file forgets old calls, and this script's own gap may be longer than that."""
        last = self._limiter._memory().get("sent")
        return 0.0 if last is None else last + self._limiter.min_interval

    def _withdraw(self, conn) -> None:
        turns.withdraw(conn, self._attempt)
        turns.withdraw(conn, self._list_attempt)

    def _why_never(self, never: turns.Never) -> Answer:
        limiter = self._limiter
        if never.reason == "unreported":
            return limiter._answer("RX62", calls=never.facts["calls"], reason="no_result_yet")
        if never.reason == "no_cost_list":
            return limiter._answer("RT51", cause=self._rename_hint())
        if never.reason == "not_listed":
            text = f"'{self.action}' is not on its cost list, so it would be refused"
            return limiter._answer("RX51", reason="not_listed", reason_text=text)
        cost, capacity = never.facts["cost"], never.facts["capacity"]
        text = f"'{self.action}' costs {cost:,}, more than a whole window holds ({capacity:,}), so it would always be refused"
        return limiter._answer("RX51", reason="costs_too_much", reason_text=text, cost=cost)

    def _rename_hint(self) -> str:
        name = self._limiter.label.upper()
        return (
            f"the last replies were not a cost list. {name} may be down, the address may be wrong, or {name} may have renamed "
            "the request. Sagegrass asks again within 10 minutes"
        )

    # ------------------------------------------------------------ reporting

    def costs(self, catalog: Any, *, status: int, retry_after: Any = None, info: Any = None, date: str | float | None = None) -> Answer:
        """After RD02, give Sagegrass the cost list (the parsed JSON), or what came instead. Returns the next answer."""
        if "list" not in self._sent:
            raise ValueError("this ticket has not been told to get the cost list")
        limiter, status = self._limiter, int(status)
        costs = _budget.parse_catalog(catalog) if 200 <= status < 300 else None
        info = info if info is not None else _info_of(catalog)
        report = self._report("list", status, retry_after, info, date)
        login_refused = None if costs is not None else _login_refused(status, info)
        failures = 0
        try:
            with limiter._transaction() as (conn, now):
                price = None if costs is None else costs.get(limiter.profile.cost_list_entry)
                if price is not None:
                    conn.execute("UPDATE attempts SET cost = ? WHERE id = ?", (price, self._list_attempt))
                limiter._save(conn, now, report)
                if costs is not None:
                    lists.store(conn, now, limiter.scope.service, limiter.host, costs)
                else:
                    failures = lists.failed(
                        conn, now, self._list_attempt, answered=status != 429, login_refused=login_refused is not None
                    )
                # A login that was just refused isn't used for the call either, even if an older list has its price.
                usable = login_refused is None and lists.usable(conn, limiter.scope.service, limiter.host)
                if not usable:
                    self._withdraw(conn)
        except SagegrassError:
            # The script stops here, but the others must still hear of a refusal
            self._due = None
            _unsaved.append((limiter, report))
            raise
        self._list_attempt = str(uuid.uuid4())  # another request for the list is another attempt
        self._sent.pop("list", None)
        self._due = None
        if usable:
            return self.next()
        if login_refused is not None:
            raise error(limiter._answer("RX52", cause=login_refused))
        if status == 429:
            cause = "the request for it was refused (HTTP 429)"
        elif failures >= lists.FAILURES_BEFORE_REST:
            cause = self._rename_hint()
        elif 200 <= status < 300:
            cause = "the reply was not a cost list"
        else:
            cause = f"the reply was HTTP {status}"
        raise error(limiter._answer("RT51", cause=cause))

    def observe(self, *, status: int, retry_after: Any = None, info: Any = None, date: str | float | None = None) -> Answer:
        """Report the reply: its HTTP status, ``Retry-After`` and ``info``. Returns RA00 or RT21.

        ``info``: the ``info`` object of a Gazelle reply; for Discogs, ``{"used": <X-Discogs-Ratelimit-Used>}``.
        ``date``: the reply's ``Date`` header, or the same in seconds. May be called again when more is known: the
        attempt counts once. Never raises because of the shared file; that shows at the next ticket.
        """
        if "call" not in self._sent:
            raise ValueError("this ticket has not been told to send its call")
        limiter = self._limiter
        report = self._report("call", int(status), retry_after, info, date)
        self._due = None
        balance = None if report["seen"] is None else report["seen"].balance
        pause, notices = self._save_or_keep(report, info)
        if report["outcome"] != "refused":
            return limiter._answer("RA00", balance=balance, notices=notices)
        if pause is not None:
            return limiter._answer("RT21", wait_seconds=pause, balance=balance, notices=notices)
        asked, window = report["retry_after"] or 0.0, limiter.profile.default_rule.seconds
        return limiter._answer("RT21", wait_seconds=(asked if asked > 0 else window) + 1, reason="not_shared", balance=balance)

    def no_reply(self) -> None:
        """Report that no reply came. The call may have been refused, so Sagegrass pauses the service briefly."""
        self._end_without_status("no_reply")

    def not_sent(self) -> None:
        """Report that no connection was made, so the service never saw the request. No pause; the call stays counted."""
        self._end_without_status("not_sent")

    def _end_without_status(self, outcome: str) -> None:
        if self._due is None:
            if not self._sent:
                raise ValueError("this ticket has not been told to send anything")
            return
        what, self._due = self._due, None
        self._save_or_keep({**self._report(what, 0, None, None, None), "outcome": outcome})

    def _report(self, what: str, status: int, retry_after: Any, info: Any, date: Any) -> dict[str, Any]:
        date = _http_date(date) if isinstance(date, str) else _number(date)
        return {
            "attempt": self._attempt if what == "call" else self._list_attempt,
            "outcome": "refused" if status == 429 else "accepted",
            "retry_after": _seconds_to_wait(retry_after, date),
            "seen": _budget.parse_info(info) if self._limiter.profile.charged else None,
            "date": date,
            "made": self._limiter.state.now(),
        }

    def _save_or_keep(self, report: dict[str, Any], info: Any = None) -> tuple[float | None, tuple[Answer, ...]]:
        """The pause now in force (None: the report couldn't be saved, and is kept until it can be), and the notices."""
        limiter = self._limiter
        try:
            with limiter._transaction() as (conn, now):
                pause = limiter._save(conn, now, report)
                if report["outcome"] in ("no_reply", "not_sent"):
                    lists.failed(conn, now, report["attempt"], answered=False)
                notices = limiter._notices(conn, now)
                if report["outcome"] == "accepted":
                    notices += limiter._outside_use(conn, now, info, report["seen"], self._sent.get("call", now))
            return pause, notices
        except SagegrassError as exc:
            _log.debug("could not save a result yet (%s)", exc.code)
            _unsaved.append((limiter, report))
            return None, ()

    # ------------------------------------------------------------ with

    def __enter__(self) -> "Ticket":
        return self

    def __exit__(self, kind, _exc, _trace) -> None:
        """The exception, if any, carries on. It is not examined."""
        if self._due is not None:
            if kind is not None:
                self.no_reply()
                return
            raise Stop(self._limiter._answer("RX62", calls=1, reason="not_reported"))
        if self._began is not None and "call" not in self._sent:
            try:
                with self._limiter._transaction() as (conn, _now):  # it also saves a report that had to wait
                    self._withdraw(conn)
            except SagegrassError:
                return  # it stops asking, so it is passed over anyway


def _login_refused(status: int, info: Any) -> str | None:
    """Why a reply that isn't a cost list is about the login and not about the list, or None."""
    if status in (401, 403):
        return f"HTTP {status}"
    if 300 <= status < 400:
        return f"HTTP {status}, a redirect"
    if isinstance(info, Mapping) and _number(info.get("total")) == 0:
        # OPS answers a wrong key with HTTP 200, and charges nobody. The other figures may be missing
        return "it did not count the request for any account"
    return None


def _info_of(payload: Any) -> Any:
    return payload.get("info") if isinstance(payload, Mapping) else None

