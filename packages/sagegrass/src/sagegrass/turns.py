"""Who may send, and when: the waiting list, the budget and the slowdown of Sagegrass protocol v1.0.

Every function works inside one ``State.transaction()`` and takes its ``(conn, now)``. A decision reads
the whole situation and records the result at once, so two sessions can never both take one opening.
``sagegrass-protocol-v1-definition.md`` ("Permission to send" to "Slowdown and recovery") is the contract.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from fractions import Fraction

from . import budget as _budget, lists
from .state import MAX_HEAD_START_SECONDS, SHARING_GRACE_SECONDS, CommonLimits, Scope, State

# A waiting attempt that has not asked for this long is passed over until it asks again.
CHECK_IN_SECONDS = 5.0
# The longest a script may sleep before it asks again, so that it sees changes and keeps its turn.
ASK_AGAIN_SECONDS = 2.0
SHORTEST_SLEEP_SECONDS = 0.05
# The deadline for reporting a call is independent of the service's window.
IN_FLIGHT_SECONDS = 60.0
# How long a call without figures counts while the service hasn't shown how long its window is. It is longer than a minute, because windows of
# a minute are common, and a call that arrives in the very second when one ends can get what was left of it too.
UNKNOWN_WINDOW_SECONDS = 62.0
# How long the one call allowed while the budget is unknown keeps the others waiting.
FIRST_CALL_SECONDS = 30.0
FIRST_CALL_POLL_SECONDS = 0.5
# Rows are kept this long after sending, so that a late report still finds its call.
KEEP_SECONDS = 600.0
# Calls in a row that a session may leave without a report.
UNREPORTED_LIMIT = 3

# Two different settings this close together are a disagreement: the more cautious one holds.
SHARING_DISAGREE_SECONDS = 5.0

# Slowing down after refusals: 1/2, 1/3 and 1/4 of the usual pace, then long pauses.
SLOWEST_STEP = 3
QUIET_SECONDS = 300.0  # without a refusal, before going one step faster ...
LONG_QUIET_SECONDS = 3600.0  # ... or this, if the burst before was less than an hour earlier
FIRST_LONG_PAUSE_SECONDS, LONGEST_PAUSE_SECONDS = 60.0, 900.0
# No pause is longer, whatever Retry-After says. A day is the longest that rate limiters commonly ask for; a larger number is
# more likely a mistake, and if it isn't, the next call is refused and pauses the service again.
DAY_SECONDS = 86400.0
TRIAL_SECONDS = 60.0  # how long one trial call keeps the others waiting

LIST_ACTION = "cost list"  # how a request for the cost list is named in ``attempts``

# Outcomes that say whether the current window holds the charge. After any other, the call counts as on its way for one window more.
_CHARGE_KNOWN = "('accepted', 'refused', 'not_sent', 'not_counted')"

_HEAD_START = f"min(max(head_start, 0), {MAX_HEAD_START_SECONDS})"


class Never(Exception):
    """Asking again won't help. ``reason``: costs_too_much, not_listed, no_cost_list or unreported."""

    def __init__(self, reason: str, **facts) -> None:
        super().__init__(reason)
        self.reason = reason
        self.facts = facts


@dataclass(frozen=True)
class Turn:
    """``go``: send now. Otherwise sleep for ``ask_again_seconds`` and ask again."""

    go: bool
    wait_seconds: float | None = 0.0  # expected, for display; None when only the user can end it
    ask_again_seconds: float = 0.0
    reason: str | None = None  # "limit", "budget", "refusal", "trial", "costs" or "manual"
    balance: int | None = None
    cost: int | None = None
    what: str = "call"  # or "list": send the request for the cost list, not the call itself


@dataclass(frozen=True)
class Shared:
    """What the user said about tools outside Sagegrass."""

    total: int = 1
    unseen: int = 0
    disagreement: bool = False
    set_by: str | None = None  # a session's id; None: no setting

    @property
    def factor(self) -> float:
        return self.total / (self.total - self.unseen)


@dataclass(frozen=True)
class _Budget:
    """The budget as it stands now: a window that has ended is already renewed here."""

    known: bool = False  # there is a balance to deduct from
    balance: int = 0
    capacity: int | None = None
    exact: bool = False
    window_ends: float = 0.0
    fresh: bool = False  # nothing has been sent in this window yet
    reserve: int = 0
    length: float | None = None  # of a window; None until the service has shown it
    alone: bool = True  # no outstanding calls, even ones with no known price
    over_at: float = 0.0  # when the window is over
    # When the last call on its way stops counting, if none can still get a report
    settled: float = 0.0
    costly_after: float = 0.0
    first_until: float = 0.0  # another call is out to learn the budget, until then at most

    def affords(self, cost: int) -> bool:
        """An ordinary call: not costly, and not dearer than a whole window, as far as we know."""
        return self.capacity is None or cost <= self.capacity - self.reserve

    def costly(self, cost: int | None) -> bool:
        return cost is not None and self.capacity is not None and self.reserve > 0 and cost > self.capacity - self.reserve

    def teaches(self, cost: int | None) -> bool:
        """Of unknown price, or dearer than the most we have seen, which may not be all: it must go first and alone."""
        return cost is None or (self.capacity is not None and not self.exact and cost > self.capacity)

    def allows(self, cost: int | None, now: float) -> bool:
        if now < self.first_until:
            return False
        if not self.known:
            return self.alone
        if self.teaches(cost):
            return self.alone and self.fresh
        if self.costly(cost):
            return self.fresh and now >= self.costly_after and self.balance >= cost
        return self.balance - cost >= self.reserve

    def holds(self, cost: int | None, now: float) -> bool:
        """Keep the turn if only outstanding charges prevent this call from starting a window."""
        if not self.fresh or self.alone or now < self.first_until:
            return False
        return self.teaches(cost) or (cost <= self.capacity and (not self.costly(cost) or now >= self.costly_after))


@dataclass(frozen=True)
class Call:
    """One ticket, as the rules see it. Getting the cost list is an attempt of its own."""

    attempt: str
    list_attempt: str
    scope: Scope
    host: str
    action: str
    list_action: str = "endpoint"  # the entry of the cost list that prices the request for it
    head_start: float = 0.0
    label: str | None = None
    not_before: float = 0.0  # the script's own pace, if slower


def next_step(state: State, conn: sqlite3.Connection, now: float, call: Call) -> Turn:
    """What this ticket should do now. Raises Never if asking again won't help."""
    scope = call.scope
    limits = _common(state, conn, now, scope)
    unreported = conn.execute("SELECT unreported FROM sessions WHERE id = ?", (state.session,)).fetchone()[0]
    if unreported >= UNREPORTED_LIMIT:
        raise Never("unreported", calls=unreported)
    held = _held(state, conn, now, scope, call.label)
    # Its place is noted at once, and it is passed over until its price is known and it may stand in line.
    arrived = _check_in(state, conn, now, call.attempt, scope, call.action, None, call.head_start, now)
    _step_aside(conn, now, call.attempt)
    if held and held.reason == "manual":
        _step_aside(conn, now, call.list_attempt)
        return held
    if call.not_before > now:
        return _wait(call.not_before - now, "limit")
    options = {"head_start": call.head_start, "label": call.label, "arrived": arrived}
    cost = None
    if limits.charged:
        found = lists.look_up(conn, now, scope.service, call.host, call.action, call.list_action, call.list_attempt)
        if held and found.what != "price":
            return held
        if found.what == "get":
            turn = ask(state, conn, now, call.list_attempt, scope, LIST_ACTION, cost=found.cost, **options)
            if turn.go:
                lists.claim(conn, now, scope.service, call.host, call.list_attempt)
            return replace(turn, what="list")
        withdraw(conn, call.list_attempt)
        if found.what == "wait":
            return Turn(False, found.wait_seconds, FIRST_CALL_POLL_SECONDS, "costs")
        if found.what != "price":
            raise Never("not_listed" if found.what == "missing" else "no_cost_list")
        cost = found.cost
        if found.in_doubt and _budget_now(conn, now, scope, sharing(conn, now, scope)).affords(cost):
            cost = None  # as a call of unknown price, it goes alone at the start of a window
    return ask(state, conn, now, call.attempt, scope, call.action, cost=cost, **options)


def _common(state: State, conn, now: float, scope: Scope) -> CommonLimits:
    state.join(conn, now)
    state.agreed_minor(conn)  # refuses a file in use by another protocol
    limits = state.common_limits(conn, scope)
    if limits is None:
        raise ValueError("declare the service's limits before asking")
    conn.execute("DELETE FROM attempts WHERE coalesce(sent, asked) < ? AND coalesce(counts_until, 0) <= ?", (now - KEEP_SECONDS, now))
    _give_up_on_reports(state, conn, now)
    return limits


def _held(state: State, conn, now: float, scope: Scope, label: str | None) -> Turn | None:
    """The user's pause, or the service's own."""
    if state.is_paused(conn, scope.service, label):
        return Turn(False, None, ASK_AGAIN_SECONDS, "manual")
    service = read_service(conn, scope)
    if service.pause_until > now:
        return _wait(service.pause_until - now, "refusal" if service.pause_reason == "refusal" else "limit")
    return None


def _step_aside(conn, now: float, attempt: str) -> None:
    """Leave the line, but keep the place for later."""
    conn.execute("UPDATE attempts SET asked = ? WHERE id = ? AND sent IS NULL", (now - CHECK_IN_SECONDS, attempt))


def ask(
    state: State,
    conn: sqlite3.Connection,
    now: float,
    attempt: str,
    scope: Scope,
    action: str,
    *,
    cost: int | None = None,
    head_start: float = 0.0,
    label: str | None = None,
    arrived: float | None = None,
) -> Turn:
    """May this attempt be sent now? If so, it is recorded as sent.

    The session must have declared its limits for the scope. ``cost`` None on a service that charges:
    the price isn't known, so it goes alone. Raises Never("costs_too_much") for an action that costs more
    than a whole window is known to hold.
    """
    limits = _common(state, conn, now, scope)
    _check_in(state, conn, now, attempt, scope, action, cost, head_start, now if arrived is None else arrived)
    if held := _held(state, conn, now, scope, label):
        if held.reason == "manual":
            # Others may pass; in the service's own pause, the line stays as it is
            _step_aside(conn, now, attempt)
        return held
    service = read_service(conn, scope)
    if service.trial_until is not None and service.trial_attempt is not None and service.trial_until > now:
        return replace(_wait(service.trial_until - now, "trial"), ask_again_seconds=FIRST_CALL_POLL_SECONDS)

    shared = sharing(conn, now, scope)
    budget = _budget_now(conn, now, scope, shared) if limits.charged else None
    if budget is not None and budget.exact and cost is not None and cost > budget.capacity:
        raise Never("costs_too_much", cost=int(cost), capacity=int(budget.capacity))

    line = _line(conn, now, scope, budget)
    balance = budget.balance if budget is not None and budget.known else None
    if attempt not in line:
        return replace(_wait_for_budget(budget, now, cost, balance), cost=cost)
    slower = max(shared.factor, 1.0 + min(service.refusals, SLOWEST_STEP))
    spacing = limits.spacing * slower
    opens = _opens(conn, now, scope, limits, spacing, slower)
    position = line.index(attempt)
    if opens > now or position > 0:
        return replace(_wait(max(0.0, opens - now) + position * spacing, "limit", balance), cost=cost)
    if budget is not None and not budget.allows(cost, now):
        return replace(_wait_for_budget(budget, now, cost, balance), cost=cost)

    longest = max([seconds for _requests, seconds in limits.windows] + [spacing, IN_FLIGHT_SECONDS, _budget_needs(budget.length) if budget else 0.0])
    conn.execute(
        "UPDATE attempts SET sent = ?, counts_until = ?, burst = ? WHERE id = ?", (now, now + longest, service.burst, attempt)
    )
    if service.trial_until is not None:
        # The first call after a long pause: the others wait for its result
        _write_service(conn, scope, trial_attempt=attempt, trial_until=now + TRIAL_SECONDS)
    if budget is not None:
        balance = _spend(conn, now, scope, budget, attempt, cost)
    return Turn(True, balance=balance, cost=cost)


def _line(conn, now: float, scope: Scope, budget: _Budget | None) -> list[str]:
    """The attempts that could go, in order. Sessions take turns: the first call of each, then the second of each, and so on.

    A session's turn comes when it has gone without a call for longest. Its calls that overtook an older one of
    its own don't count for that one, so a dear call can't be put off for ever by cheap calls beside it.
    """
    rank: dict[str, int] = {}
    # When the session last sent a call that stood ahead of the row at hand
    last: dict[str, float] = {}
    line = []
    for attempt, session, cost, arrived, head_start, sent in conn.execute(
        f"SELECT id, session, cost, arrived, {_HEAD_START}, sent FROM attempts WHERE service = ? AND domain = ?"
        f" AND (sent IS NOT NULL OR asked > ?) ORDER BY arrived - {_HEAD_START}, id",
        (scope.service, scope.domain, now - CHECK_IN_SECONDS),
    ):
        if sent is not None:
            last[session] = max(sent, last.get(session, sent))
        elif budget is None or budget.allows(cost, now) or budget.holds(cost, now):
            line.append((rank.get(session, 0), max(arrived, last.get(session, arrived)) - head_start, attempt))
            rank[session] = rank.get(session, 0) + 1
    return [attempt for _rank, _turn, attempt in sorted(line)]


def withdraw(conn: sqlite3.Connection, attempt: str) -> None:
    """Give up an attempt that was not sent. One that was sent still counts."""
    conn.execute("DELETE FROM attempts WHERE id = ? AND sent IS NULL", (attempt,))


def _wait(seconds: float, reason: str, balance: int | None = None) -> Turn:
    return Turn(False, seconds, min(ASK_AGAIN_SECONDS, max(SHORTEST_SLEEP_SECONDS, seconds)), reason, balance)


def _wait_for_budget(budget: _Budget, now: float, cost: int | None, balance: int | None) -> Turn:
    if now < budget.first_until:
        return Turn(False, budget.first_until - now, FIRST_CALL_POLL_SECONDS, "budget", balance)
    if not budget.alone and (not budget.known or budget.fresh):
        if budget.settled > now:
            return _wait(budget.settled - now, "budget", balance)
        return Turn(False, IN_FLIGHT_SECONDS, FIRST_CALL_POLL_SECONDS, "budget", balance)
    ends = now if budget.fresh else budget.over_at
    return _wait(max(0.0, ends - now, budget.costly_after - now if budget.costly(cost) else 0.0), "budget", balance)


def _check_in(state, conn, now, attempt, scope, action, cost, head_start, arrived) -> float:
    """Returns when it first asked, which is when it took its place."""
    row = conn.execute("SELECT sent, arrived FROM attempts WHERE id = ?", (attempt,)).fetchone()
    if row is not None and row[0] is not None:
        raise ValueError("this attempt was already sent; a retry is a new attempt")
    conn.execute(
        """
        INSERT INTO attempts (id, session, service, domain, action, arrived, head_start, asked, cost)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (id) DO UPDATE SET asked = excluded.asked, cost = excluded.cost
        """,
        (attempt, state.session, scope.service, scope.domain, action.strip().lower(), arrived,
         min(max(float(head_start), 0.0), MAX_HEAD_START_SECONDS), now, cost),
    )
    return arrived if row is None else row[1]


# ---------------------------------------------------------------- spacing and windows


def _opens(conn, now, scope, limits, spacing, slower) -> float:
    """When the next call may start, whoever makes it."""
    key = (scope.service, scope.domain)
    last = conn.execute("SELECT max(sent) FROM attempts WHERE service = ? AND domain = ?", key).fetchone()[0]
    opens = now if last is None else last + spacing
    for requests, seconds in limits.windows:
        # 22 of 25 must not become 21 by rounding. Never round up: together with the other tools that would go over the limit
        share = max(1, int(requests / slower + 1e-9))
        # The service may have counted a call as late as its report.
        nth = conn.execute(
            "SELECT CASE WHEN outcome IS NULL THEN ? ELSE coalesce(reported, sent) END AS counted FROM attempts"
            " WHERE service = ? AND domain = ? AND sent IS NOT NULL AND counted > ? ORDER BY counted DESC LIMIT 1 OFFSET ?",
            (now, *key, now - seconds, share - 1),
        ).fetchone()
        if nth is not None:
            opens = max(opens, nth[0] + seconds)
    return opens


# ---------------------------------------------------------------- the budget


def window_length(conn, scope) -> float | None:
    """The length of the service's budget window, as its replies have shown it."""
    row = conn.execute("SELECT window_length FROM budgets WHERE service = ? AND domain = ?", (scope.service, scope.domain)).fetchone()
    return None if row is None else row[0]


@dataclass(frozen=True)
class _OnTheirWay:
    """Calls that the service may still charge, or may have charged without our knowing."""

    cost: int
    calls: int
    settled: float  # zero while a report is pending, otherwise when the last charge stops counting


def _counts_for(length: float | None) -> float:
    """How long after its report a call without figures may still be charged to the current window.

    The service counts in whole seconds, so one of its windows can last up to a second longer than another has shown.
    """
    return UNKNOWN_WINDOW_SECONDS if length is None else length + _budget.TTL_ROUNDING_SECONDS


def _budget_needs(length: float | None) -> float:
    """How long a call's row may be needed on a service that charges, at most: see ``_over_at``."""
    return UNKNOWN_WINDOW_SECONDS if length is None else _counts_for(length) + _budget.RENEWAL_MARGIN_SECONDS


def _in_flight(conn, now, scope, length: float | None, *, but: str = "") -> _OnTheirWay:
    """Without an outcome, or ended without figures so lately that the current window may hold their charge.

    The service may have charged a call as late as its report, so its time counts from there.
    """
    counts = _counts_for(length)
    return _OnTheirWay(*conn.execute(
        "SELECT coalesce(sum(cost), 0), count(*),"
        " CASE WHEN count(*) = count(outcome) THEN coalesce(max(coalesce(reported, sent)) + ?, 0) ELSE 0 END"
        " FROM attempts WHERE service = ? AND domain = ? AND id != ? AND sent IS NOT NULL"
        f" AND (outcome IS NULL OR (outcome NOT IN {_CHARGE_KNOWN} AND coalesce(reported, sent) > ?))",
        (counts, scope.service, scope.domain, but, now - counts),
    ).fetchone())


def _over_at(conn, scope, ends: float, length: float | None) -> float:
    """When the window is over: a second after its end.

    If its first call ended without figures, the service may have begun the window as late as that call's report. A call that arrives in the
    very second when a window ends gets what was left of it too, and we must not take that for the capacity.
    """
    over = ends + _budget.RENEWAL_MARGIN_SECONDS
    if length is None:
        return over
    first = conn.execute(
        "SELECT max(coalesce(reported, sent)) FROM attempts WHERE service = ? AND domain = ? AND abs(sent - ?) < ? AND outcome IS NOT NULL"
        f" AND outcome NOT IN {_CHARGE_KNOWN}",
        (scope.service, scope.domain, ends - length, _budget.CLOCK_ROUNDING_SECONDS),
    ).fetchone()[0]
    return over if first is None else max(over, first + _counts_for(length) + _budget.RENEWAL_MARGIN_SECONDS)


def _budget_now(conn, now, scope, shared: Shared) -> _Budget:
    row = conn.execute(
        "SELECT balance, capacity, capacity_exact, window_ends, window_length, costly_after, first_until FROM budgets"
        " WHERE service = ? AND domain = ?",
        (scope.service, scope.domain),
    ).fetchone()
    balance, capacity, exact, ends, length, costly_after, first_until = row or (None, None, 0, None, None, None, None)
    coming = _in_flight(conn, now, scope, length)
    over_at = 0.0 if ends is None else _over_at(conn, scope, ends, length)
    common = dict(
        capacity=capacity, exact=bool(exact), length=length, alone=coming.calls == 0,
        over_at=over_at, settled=coming.settled, costly_after=costly_after or 0.0, first_until=first_until or 0.0,
        reserve=_budget.headroom_reserve(capacity, shared.unseen, shared.total),
    )
    over = ends is not None and now >= over_at
    if balance is None or ends is None or (over and (capacity is None or length is None)):
        return _Budget(**common)
    if over:  # the new window may be charged for all calls that are on their way
        return _Budget(known=True, balance=capacity - coming.cost, window_ends=now + length, fresh=True, **common)
    return _Budget(known=True, balance=balance, window_ends=ends, **common)


def _spend(conn, now, scope, budget: _Budget, attempt: str, cost: int | None) -> int | None:
    alone = not budget.known or budget.teaches(cost)  # its reply will say what the budget is
    costly_after = budget.costly_after
    if budget.known and budget.costly(cost):
        costly_after = budget.window_ends + (budget.length or 0.0)
    balance = None if alone else budget.balance - cost
    conn.execute(
        """
        INSERT INTO budgets (service, domain, balance, window_ends, first_attempt, first_until, costly_after)
        VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (service, domain) DO UPDATE SET
            balance = excluded.balance, window_ends = excluded.window_ends, first_attempt = excluded.first_attempt,
            first_until = excluded.first_until, costly_after = excluded.costly_after
        """,
        (scope.service, scope.domain, balance, None if alone else budget.window_ends,
         attempt if alone else None, now + FIRST_CALL_SECONDS if alone else None, costly_after or None),
    )
    return balance


def report(
    state: State,
    conn: sqlite3.Connection,
    now: float,
    attempt: str,
    outcome: str,
    *,
    scope: Scope | None = None,
    retry_after: float | None = None,
    seen: _budget.Observation | None = None,
    date: float | None = None,
) -> float:
    """Record how a call ended, and what its reply said. Returns the seconds of the pause now in force.

    ``outcome``: "accepted", "refused", "no_reply", or "not_sent" for a call that never left the computer.
    ``date``: the reply's ``Date``, in seconds; it is only stored for now. A second report adds figures but doesn't
    count again. On a service that charges by cost, "accepted" is stored as "no_figures" if no report gave ``seen``, and as
    "not_counted" if its ``total`` is 0; "refused" is stored as "refused_no_figures" if no report gave figures that counted.
    ``scope``: whose call it was. A refusal needs it if the call's row is gone, such as after someone deleted the file.
    """
    if outcome not in ("accepted", "refused", "no_reply", "not_sent"):
        raise ValueError(f"unknown outcome {outcome!r}")
    conn.execute("UPDATE sessions SET unreported = 0 WHERE id = ?", (state.session,))
    row = conn.execute(
        "SELECT service, domain, cost, sent, burst, reported, outcome FROM attempts WHERE id = ? AND sent IS NOT NULL", (attempt,)
    ).fetchone()
    if row is None:
        if outcome != "refused" or scope is None:
            return 0.0  # so late that its row is gone: the window it could speak of is long over
        # Or the file was deleted while the call was out. A refusal still means that nobody may call.
        _refused(conn, now, scope, state.common_limits(conn, scope), retry_after, new_burst=False)
        return max(0.0, read_service(conn, scope).pause_until - now)
    scope, cost, sent, burst, first = Scope(row[0], row[1]), row[2], row[3], row[4], row[5] is None
    limits, stored = state.common_limits(conn, scope), outcome
    charged, counted = limits is not None and limits.charged, seen is not None and seen.total != 0
    if outcome == "refused" or (outcome == "accepted" and row[6] in ("refused", "refused_no_figures")):
        # Once refused, always refused. It is charged too, perhaps to the next window
        stored = "refused_no_figures" if charged and not counted and row[6] not in ("accepted", "refused") else "refused"
    elif outcome == "accepted" and charged and not counted:
        # An earlier report may have said more
        known = ("accepted", "not_counted") if seen is None else ("accepted",)
        stored = row[6] if row[6] in known else "no_figures" if seen is None else "not_counted"
    needed = _window(conn, scope, limits)
    if limits is None or limits.charged:
        needed = max(needed, _budget_needs(window_length(conn, scope)))
    conn.execute(
        "UPDATE attempts SET reported = coalesce(reported, ?), outcome = ?, counts_until = max(counts_until, ?) WHERE id = ?",
        (now, stored, now + needed, attempt),
    )
    if seen is not None:  # before a pause, whose length may depend on what this reply shows
        _learn(conn, now, scope, attempt, cost, sent, seen, refused=outcome == "refused", date=date)
    on_trial = _let_others_go(conn, now, scope, attempt, passed=outcome == "accepted")
    if outcome == "refused":
        _refused(conn, now, scope, limits, retry_after, new_burst=burst == read_service(conn, scope).burst)
    elif outcome == "no_reply" and first:
        _pause_for_no_reply(conn, now, scope, limits, lost=False)
    elif outcome == "accepted" and first and not on_trial:
        _recover(conn, now, scope, burst)
    return max(0.0, read_service(conn, scope).pause_until - now)


def _let_others_go(conn, now: float, scope: Scope, attempt: str, *, passed: bool) -> bool:
    """Nobody needs to wait for this call any longer. Returns whether it was the trial call."""
    conn.execute(
        "UPDATE budgets SET first_attempt = NULL, first_until = NULL WHERE service = ? AND domain = ? AND first_attempt = ?",
        (scope.service, scope.domain, attempt),
    )
    service = read_service(conn, scope)
    if service.trial_attempt != attempt:
        return False
    if passed and now < service.trial_until:
        _write_service(conn, scope, trial_attempt=None, trial_until=None, quiet_since=now, refusals=min(service.refusals, SLOWEST_STEP))
    else:
        _write_service(conn, scope, trial_attempt=None, trial_until=now)  # another call may try
    return True


def _give_up_on_reports(state: State, conn, now: float) -> None:
    """Count each lost call once against its session and pause its scope."""
    overdue = conn.execute(
        "SELECT id, session, service, domain FROM attempts WHERE sent <= ? AND outcome IS NULL",
        (now - IN_FLIGHT_SECONDS,),
    ).fetchall()
    for attempt, session, service, domain in overdue:
        scope = Scope(service, domain)
        conn.execute("UPDATE attempts SET outcome = 'no_reply' WHERE id = ?", (attempt,))
        conn.execute("UPDATE sessions SET unreported = unreported + 1 WHERE id = ?", (session,))
        _let_others_go(conn, now, scope, attempt, passed=False)
        lists.failed(conn, now, attempt, answered=False)
        _pause_for_no_reply(conn, now, scope, state.common_limits(conn, scope), lost=True)


# ---------------------------------------------------------------- refusals and the slowdown


@dataclass(frozen=True)
class Service:
    """The row of ``services``, with usable defaults."""

    pause_until: float = 0.0
    pause_reason: str | None = None
    burst: int = 0
    refusals: int = 0
    last_burst: float | None = None
    quiet_since: float | None = None
    quiet_needed: float | None = None
    trial_attempt: str | None = None
    trial_until: float | None = None  # not None: the next call is a trial

    @property
    def share(self) -> Fraction:
        """Of Sagegrass's usual pace."""
        return Fraction(1, 1 + min(self.refusals, SLOWEST_STEP))


_SERVICE_COLUMNS = tuple(Service.__dataclass_fields__)


def read_service(conn: sqlite3.Connection, scope: Scope) -> Service:
    row = conn.execute(
        f"SELECT {', '.join(_SERVICE_COLUMNS)} FROM services WHERE service = ? AND domain = ?", (scope.service, scope.domain)
    ).fetchone()
    return Service() if row is None else Service(row[0] or 0.0, *row[1:])


def _write_service(conn: sqlite3.Connection, scope: Scope, **values) -> None:
    conn.execute("INSERT INTO services (service, domain) VALUES (?, ?) ON CONFLICT DO NOTHING", (scope.service, scope.domain))
    conn.execute(
        f"UPDATE services SET {', '.join(f'{name} = ?' for name in values)} WHERE service = ? AND domain = ?",
        (*values.values(), scope.service, scope.domain),
    )


def _pause(conn, now: float, scope: Scope, seconds: float, reason: str) -> None:
    """A pause only ever gets longer. Paused time is not quiet time."""
    service, seconds = read_service(conn, scope), min(seconds, DAY_SECONDS)
    if now + seconds <= service.pause_until:
        return
    quiet = {} if service.quiet_since is None else {"quiet_since": max(service.quiet_since, now + seconds)}
    _write_service(conn, scope, pause_until=now + seconds, pause_reason=reason, **quiet)


def _window(conn, scope: Scope, limits: CommonLimits | None) -> float:
    """How long the service's window lasts, or our own time limit if it hasn't shown us."""
    if limits is None or limits.charged:
        return window_length(conn, scope) or IN_FLIGHT_SECONDS
    return limits.longest_window


def _pause_for_no_reply(conn, now: float, scope: Scope, limits: CommonLimits | None, *, lost: bool) -> None:
    """It may have been refused, so nothing goes out until the window it was in must have ended.

    ``lost``: nobody reported it, so nobody knows when it was charged, and that may have been to a window that began later.
    """
    left = _window(conn, scope, limits)
    if limits is None or limits.charged:
        row = conn.execute(
            "SELECT window_ends FROM budgets WHERE service = ? AND domain = ?", (scope.service, scope.domain)
        ).fetchone()
        if row and row[0] is not None and row[0] > now:
            left = max(left, row[0] - now) if lost else row[0] - now
    _pause(conn, now, scope, left + _budget.RENEWAL_MARGIN_SECONDS, "no_reply")


def _refused(conn, now: float, scope: Scope, limits: CommonLimits | None, retry_after: float | None, *, new_burst: bool) -> None:
    seconds = (retry_after if retry_after and retry_after > 0 else _window(conn, scope, limits)) + _budget.RENEWAL_MARGIN_SECONDS
    if new_burst and limits is not None and limits.slows_down:
        # One sent before the last burst can only lengthen the pause
        service = read_service(conn, scope)
        soon = service.last_burst is not None and now - service.last_burst < LONG_QUIET_SECONDS
        refusals = service.refusals + 1
        values = dict(burst=service.burst + 1, last_burst=now, refusals=refusals, quiet_since=max(now, service.pause_until),
                      quiet_needed=LONG_QUIET_SECONDS if soon else QUIET_SECONDS, trial_attempt=None, trial_until=None)
        if refusals > SLOWEST_STEP:
            doublings = min(refusals - SLOWEST_STEP - 1, 10)
            seconds = max(seconds, min(FIRST_LONG_PAUSE_SECONDS * 2**doublings, LONGEST_PAUSE_SECONDS))
            values["trial_until"] = now
        _write_service(conn, scope, **values)
    if limits is None or limits.charged:
        lists.expire(conn, scope.service)
    _pause(conn, now, scope, seconds, "refusal")


def _recover(conn, now: float, scope: Scope, burst: int | None) -> None:
    """An accepted call, sent since the last refusal, after enough quiet time: go one step faster."""
    service = read_service(conn, scope)
    if service.refusals == 0 or burst != service.burst or service.trial_until is not None:
        return
    if now - (service.quiet_since or 0.0) >= (service.quiet_needed or QUIET_SECONDS):
        _write_service(conn, scope, refusals=min(service.refusals, SLOWEST_STEP) - 1, quiet_since=now)


def reset(conn: sqlite3.Connection, scope: Scope) -> tuple[bool, bool]:
    """Forget the sharing setting and the slowdown. Returns which of the two there was.

    A pause, a trial call that is due, the record of calls and the budget all stay.
    """
    key = (scope.service, scope.domain)
    shared = conn.execute("DELETE FROM sharing WHERE service = ? AND domain = ?", key).rowcount > 0
    service = read_service(conn, scope)
    # Calls sent before now belong to an older burst.
    _write_service(conn, scope, burst=service.burst + 1, refusals=0, last_burst=None, quiet_since=None, quiet_needed=None)
    return shared, service.refusals > 0


def _may_have_begun_it(conn, scope, attempt: str, sent: float, length: float | None) -> bool:
    """Whether another call may have begun the window that this one is the first to be charged to.

    OPS reads the figures when it writes a reply. If the window of that call has ended meanwhile, that begins the next one, with ``total`` 0.
    """
    return conn.execute(
        "SELECT 1 FROM attempts WHERE service = ? AND domain = ? AND id != ? AND sent IS NOT NULL AND (outcome IS NULL"
        " OR (outcome NOT IN ('accepted', 'refused', 'not_sent') AND coalesce(reported, sent) > ?)) LIMIT 1",
        (scope.service, scope.domain, attempt, sent - _counts_for(length)),
    ).fetchone() is not None


def _learn(conn, now, scope, attempt, cost, sent, seen, *, refused, date) -> None:
    row = conn.execute(
        "SELECT balance, window_ends, capacity, capacity_exact, window_length FROM budgets WHERE service = ? AND domain = ?",
        (scope.service, scope.domain),
    ).fetchone() or (None, None, None, 0, None)
    balance, ends, capacity, exact, known_length = row
    if seen.total == 0:
        # A charged call is in its own count, so this one wasn't charged here. Its login was refused, or its own window is over
        return
    # A window that we didn't start. If it began in the very second when the last one ended, OPS has added what was left in that one.
    new_window = ends is not None and sent + seen.ttl - _budget.TTL_ROUNDING_SECONDS > ends + _budget.WINDOW_TOLERANCE_SECONDS
    # Reported after another call has begun our next window. The call may have been charged before that, so its figures and its price don't go together.
    sent_before = ends is not None and known_length is not None and sent < ends - known_length - _budget.CLOCK_ROUNDING_SECONDS
    # It may be in a window that the reply to an earlier call began. That window may be old already, and may hold what was left of the last one.
    begun_before = _may_have_begun_it(conn, scope, attempt, sent, known_length)
    # A later call may have opened a new window even if our estimate of its start is early.
    # The reply can then show that call's balance, which doesn't go with this one's price.
    overtaken = conn.execute(
        "SELECT 1 FROM attempts WHERE service = ? AND domain = ? AND sent > ? LIMIT 1",
        (scope.service, scope.domain, sent),
    ).fetchone()
    proved = None if refused or overtaken else _budget.capacity_seen(seen, cost)
    if proved is not None and (capacity is None or not (sent_before or ((new_window or begun_before) and proved > capacity))):
        if seen.total == 1:
            capacity, exact = proved, 1
        elif capacity is None or (proved > capacity and not exact):
            capacity, exact = proved, 0  # more than we thought, but perhaps not all
    length = _budget.length_seen(known_length, seen, now - sent, began=seen.total == 1 and not begun_before)
    others = _in_flight(conn, now, scope, length, but=attempt).cost
    if balance is None or ends is None:
        balance, ends = seen.balance - others, now + seen.ttl
    elif new_window and length is not None and now + seen.ttl - length < ends - _budget.WINDOW_TOLERANCE_SECONDS:
        # It began before ours was over: another account's
        balance, ends = min(balance, seen.balance), max(ends, now + seen.ttl)
    else:
        merged = _budget.merge_observation(
            stored_balance=balance, stored_window_ends=ends, observation=seen, now=now, sent_at=sent,
            length=known_length, shorter=known_length is not None and length < known_length,
        )
        if merged is not None:
            balance, ends = merged[0] - (others if new_window else 0), merged[1]
    conn.execute(
        """
        INSERT INTO budgets (service, domain, balance, capacity, capacity_exact, window_ends, window_length, window_id, observed)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (service, domain) DO UPDATE SET
            balance = excluded.balance, capacity = excluded.capacity, capacity_exact = excluded.capacity_exact,
            window_ends = excluded.window_ends, window_length = excluded.window_length, window_id = excluded.window_id, observed = excluded.observed
        """,
        (scope.service, scope.domain, balance, capacity, exact, ends, length, None if date is None else round(date + seen.ttl), now),
    )


# ---------------------------------------------------------------- tools outside Sagegrass


def sharing(conn: sqlite3.Connection, now: float, scope: Scope) -> Shared:
    """The setting in force. It lasts while a session uses the service, and 60 s after the last."""
    key = (scope.service, scope.domain)
    row = conn.execute(
        "SELECT total_tools, unseen_tools, disagreement, set_by, last_live FROM sharing WHERE service = ? AND domain = ?", key
    ).fetchone()
    if row is None:
        return Shared()
    if conn.execute("SELECT 1 FROM limits WHERE service = ? AND domain = ? LIMIT 1", key).fetchone():
        conn.execute("UPDATE sharing SET last_live = ? WHERE service = ? AND domain = ?", (now, *key))
    elif now - row[4] > SHARING_GRACE_SECONDS:
        conn.execute("DELETE FROM sharing WHERE service = ? AND domain = ?", key)
        return Shared()
    return Shared(row[0], row[1], bool(row[2]), row[3])


def validate_sharing(total: int, unseen: int) -> tuple[int, int]:
    """Check a ``--slow T`` / ``--unseen N`` pair: T >= 2 and 1 <= N <= T - 1."""
    total, unseen = int(total), int(unseen)
    if total < 2:
        raise ValueError("the total number of tools must be at least 2")
    if not 1 <= unseen <= total - 1:
        raise ValueError(f"tools outside Sagegrass must be between 1 and {total - 1} when {total} share the account")
    return total, unseen


def set_sharing(state: State, conn: sqlite3.Connection, now: float, scope: Scope, total: int, unseen: int) -> Shared:
    """The latest setting wins, unless two sessions differ within 5 s: then the more cautious one holds."""
    total, unseen = validate_sharing(total, unseen)
    before = sharing(conn, now, scope)
    key = (scope.service, scope.domain)
    row = conn.execute("SELECT set_by, set_at FROM sharing WHERE service = ? AND domain = ?", key).fetchone()
    disagree = (
        row is not None
        and row[0] != state.session
        and (before.total, before.unseen) != (total, unseen)
        and now - row[1] < SHARING_DISAGREE_SECONDS
    )
    if disagree and before.unseen / before.total > unseen / total:
        total, unseen = before.total, before.unseen
    conn.execute(
        """
        INSERT INTO sharing (service, domain, total_tools, unseen_tools, set_by, set_at, last_live, disagreement)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (service, domain) DO UPDATE SET
            total_tools = excluded.total_tools, unseen_tools = excluded.unseen_tools, set_by = excluded.set_by,
            set_at = excluded.set_at, last_live = excluded.last_live, disagreement = excluded.disagreement
        """,
        (*key, total, unseen, state.session, now, now, int(disagree)),
    )
    return Shared(total, unseen, disagree, state.session)
