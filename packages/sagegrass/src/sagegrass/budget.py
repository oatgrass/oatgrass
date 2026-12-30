"""Pure helpers for cost-budget API pacing (such as the one OPS uses).

A budgeted server exposes ``ajax.php?action=endpoint`` (a cost catalog) and
puts ``total``, ``balance`` and ``ttl`` in each response's ``info`` object.
Nothing here does I/O or reads a clock on its own; callers pass ``now``.

Observed behaviour this module encodes (from probing the OPS beta budget):

- ``balance`` is what remains *after* the call that returned it.
- ``ttl`` is whole seconds (rounded up) until the window renews. In the first reply of a window it is the
  window's length, or a second or so less.
- The capacity and the length are settings of the server, which may change them. They are only ever learned
  from its replies; no number here stands for either.
- A call that brings the balance to exactly zero succeeds; the next is refused.
- A refused call (HTTP 429) is charged: the balance goes negative and ``info``
  counts it in ``overshoot`` (verified 2026-12-03; earlier beta runs did not
  charge refusals).
- Aliases are charged the canonical endpoint's cost.
- Some legacy actions (``top10``) return no ``info`` at all.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

# Added to a computed wait so we resume just after renewal, not on it (``ttl``
# is rounded up to whole seconds, but our clock and the server's differ).
RENEWAL_MARGIN_SECONDS = 1.0
# ``ttl`` is rounded up to whole seconds, so it overstates by up to this much.
TTL_ROUNDING_SECONDS = 1.0
# Observations whose window ended this far (or more) before the stored window
# started belong to an earlier window and must not touch current state.
WINDOW_TOLERANCE_SECONDS = 2.0
# Two sums of the same times may differ by a rounding error, never by this much.
CLOCK_ROUNDING_SECONDS = 0.001


@dataclass(frozen=True)
class Observation:
    """What one response's ``info`` object says about the budget."""

    balance: int
    ttl: float
    total: int | None = None


def _as_whole(value: Any) -> int | None:
    """A price. Rounding 0.9 down to 0 would make a call look free, so a part of a unit is no price."""
    number = _as_number(value)
    return int(number) if number is not None and number.is_integer() else None


def parse_catalog(payload: object) -> dict[str, int] | None:
    """Flatten an ``action=endpoint`` response into ``{name_or_alias: cost}``.

    Returns None unless the payload really is a cost catalog: a successful
    response whose ``response`` is a non-empty list of objects with an
    ``endpoint`` and a ``cost`` that is a whole number. Servers without the scheme answer an
    unknown action with HTTP 200 and ``status: "failure"`` and an empty
    ``response``, so only the shape counts, never the HTTP status.
    """
    if not isinstance(payload, Mapping):
        return None
    status = payload.get("status")
    if isinstance(status, str) and status.strip().lower() != "success":
        return None
    items = payload.get("response")
    if not isinstance(items, list) or not items:
        return None
    costs: dict[str, int] = {}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        name = item.get("endpoint")
        cost = _as_whole(item.get("cost"))
        if not isinstance(name, str) or not name.strip() or cost is None or cost < 0:
            continue
        aliases = item.get("alias")
        names = [name]
        if isinstance(aliases, list):
            names.extend(a for a in aliases if isinstance(a, str))
        elif isinstance(aliases, str) and aliases:
            names.append(aliases)
        for candidate in names:
            costs[candidate.strip().lower()] = cost
    return costs or None


def parse_info(info: object) -> Observation | None:
    """Read ``balance``/``ttl``/``total`` from an ``info`` object, or None."""
    if not isinstance(info, Mapping):
        return None
    balance = _as_int(info.get("balance"))
    ttl = _as_number(info.get("ttl"))
    if balance is None or ttl is None or not math.isfinite(ttl) or ttl < 0:
        return None
    return Observation(balance=balance, ttl=ttl, total=_as_int(info.get("total")))


def capacity_seen(observation: Observation, cost: int | None) -> int | None:
    """What a successful, charged call proves about the window's capacity.

    ``balance`` is what remained after the call, so ``balance + cost`` is what
    the window held just before it, and no window holds more than its capacity:
    the result is a lower bound. When the call was the first charged call of
    its window (``total == 1``) it is the capacity itself. None when the cost is
    unknown or the figure is not positive.
    """
    if cost is None:
        return None
    seen = int(observation.balance) + int(cost)
    return seen if seen > 0 else None


def length_seen(stored: float | None, observation: Observation, waited: float, *, began: bool) -> float | None:
    """The window's length, after a reply that took ``waited`` seconds. None: not known yet.

    A window is at least as long as any ``ttl``. ``began``: this call began the window, some time between
    sending and the reply, so the length is also at most ``ttl + waited``, give or take the rounding.
    That is how a window that the server has made shorter is noticed.
    """
    if began:
        longest = observation.ttl + max(0.0, waited)
        if stored is None or stored > longest + TTL_ROUNDING_SECONDS:
            return longest
    return None if stored is None else max(stored, observation.ttl)


def headroom_reserve(capacity: int | None, unseen: int, total: int) -> int:
    """Units to leave unspent for tools outside Sagegrass: ``unseen/total`` of the window.

    Measured against the server's own balance, so it holds whether the other
    tools know about budgets or not. Unknown capacity or nothing declared: nothing.
    """
    if capacity is None or unseen <= 0 or total <= unseen:
        return 0
    return capacity * unseen // total


def merge_observation(
    *,
    stored_balance: int,
    stored_window_ends: float,
    observation: Observation,
    now: float,
    sent_at: float | None = None,
    length: float | None = None,
    shorter: bool = False,
) -> tuple[int, float] | None:
    """Fold one response into the stored state; None means "ignore it".

    ``stored_balance`` already has in-flight reservations deducted, so within
    a window the lower of the two is the safe figure: a late response must not
    raise a balance that a newer local reservation lowered. That holds for a
    refusal (HTTP 429) too: a refused call is charged like any other.

    The server answered some time between ``sent_at`` and ``now``, and ``ttl`` is
    rounded up, so its window ends after ``sent_at + ttl - 1`` and by ``now + ttl``.
    Only the first figure proves a new window: a slow reply pushes the second one
    past the stored end by itself, and would give back units already reserved.
    The tolerance is for a call held for its spacing: OPS starts a window at its first
    call, up to that much after Sagegrass renewed the balance and deducted others.
    When in doubt the lower balance and the later end are kept. Without
    ``sent_at`` the call is taken as sent just now.

    ``length`` is the window's length as known before this reply; without it, no reply is taken for an old
    one. ``shorter``: this reply showed that windows are now shorter, so the stored end was a wrong guess.
    """
    observed_end = now + observation.ttl
    earliest_end = (now if sent_at is None else min(float(sent_at), now)) + observation.ttl - TTL_ROUNDING_SECONDS
    if length is not None and observed_end <= stored_window_ends - length + WINDOW_TOLERANCE_SECONDS:
        return None  # a response from an earlier window arriving late
    if earliest_end > stored_window_ends + WINDOW_TOLERANCE_SECONDS:
        return observation.balance, observed_end  # a new window
    ends = observed_end if shorter else max(stored_window_ends, observed_end)
    return min(stored_balance, observation.balance), ends


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _as_int(value: Any) -> int | None:
    number = _as_number(value)
    if number is None or number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number)
