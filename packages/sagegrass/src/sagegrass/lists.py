"""The cost list of a service that charges by cost: when it is needed, and who gets it.

One list per exact host, shared by every session. ``sagegrass-protocol-v1-definition.md`` ("Cost lists") is the contract.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Mapping

GOOD_FOR_SECONDS = 3600.0
FETCH_SECONDS = 60.0  # how long one session may take to get it
RETRY_SECONDS = 5.0  # after a request that failed in passing
FAILURES_BEFORE_REST = 3
# After that many replies in a row without a cost list. The service may be down, so nobody keeps asking
REST_SECONDS = 600.0
JUST_FETCHED_SECONDS = 60.0  # a new list isn't fetched again for an action it lacks ...
MISSING_SECONDS = 3600.0  # ... and otherwise once an hour


@dataclass(frozen=True)
class Found:
    """``what``: "price", "get" (this call may get the list), "wait", "missing" or "unavailable"."""

    what: str
    cost: int | None = None  # of the action, or of the request for the list
    wait_seconds: float = 0.0
    in_doubt: bool = False  # the price may have gone up


def _read(text: str | None) -> dict[str, int]:
    try:
        costs = json.loads(text) if text else {}
    except ValueError:
        return {}
    if not isinstance(costs, dict):
        return {}
    return {name: cost for name, cost in costs.items() if type(cost) is int and cost >= 0}


def look_up(conn: sqlite3.Connection, now: float, service: str, host: str, action: str, list_action: str, attempt: str) -> Found:
    """The price of ``action``, or what to do to learn it. ``list_action``: the entry that prices the list itself."""
    row = conn.execute(
        "SELECT costs, expires, fetch_attempt, fetch_until, failures, ask_after, missing_after FROM cost_lists"
        " WHERE service = ? AND host = ?", (service, host),
    ).fetchone() or (None, None, None, None, 0, None, None)
    text, expires, fetcher, fetch_until, failures, ask_after, missing_after = row
    costs = _read(text)
    price, fresh = costs.get(action.strip().lower()), bool(costs) and expires is not None and expires > now
    if fresh and price is not None:
        return Found("price", price)
    if fetcher is not None and fetcher != attempt and fetch_until is not None and fetch_until > now:
        return Found("wait", wait_seconds=fetch_until - now)
    if ask_after is not None and ask_after > now:
        if price is not None:
            # The last good list stays in use. Without an expiry, a refusal has put its prices in doubt
            return Found("price", price, in_doubt=expires is None)
        if costs:
            return Found("missing")
        return Found("unavailable") if failures >= FAILURES_BEFORE_REST else Found("wait", wait_seconds=ask_after - now)
    if fresh and missing_after is not None and missing_after > now:
        return Found("missing")
    return Found("get", costs.get(list_action))


def claim(conn: sqlite3.Connection, now: float, service: str, host: str, attempt: str) -> None:
    """This attempt gets the list."""
    conn.execute(
        """
        INSERT INTO cost_lists (service, host, fetch_attempt, fetch_until) VALUES (?, ?, ?, ?)
        ON CONFLICT (service, host) DO UPDATE SET fetch_attempt = excluded.fetch_attempt, fetch_until = excluded.fetch_until
        """,
        (service, host, attempt, now + FETCH_SECONDS),
    )


def store(conn: sqlite3.Connection, now: float, service: str, host: str, costs: Mapping[str, int]) -> None:
    """Keep a new list. One that was fetched while the last was still good was fetched for an action that isn't on it."""
    conn.execute(
        """
        INSERT INTO cost_lists (service, host, costs, expires, missing_after) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (service, host) DO UPDATE SET costs = excluded.costs, expires = excluded.expires, fetch_attempt = NULL,
            fetch_until = NULL, failures = 0, ask_after = NULL,
            missing_after = CASE WHEN fetch_attempt IS NOT NULL AND expires > ? THEN ? ELSE max(coalesce(missing_after, 0), excluded.missing_after) END
        """,
        (service, host, json.dumps(dict(sorted(costs.items()))), now + GOOD_FOR_SECONDS, now + JUST_FETCHED_SECONDS, now, now + MISSING_SECONDS),
    )


def expire(conn: sqlite3.Connection, service: str) -> None:
    """A call was refused. A price may have gone up, so the next call that needs one gets the list first."""
    conn.execute("UPDATE cost_lists SET expires = NULL WHERE service = ?", (service,))


def failed(conn: sqlite3.Connection, now: float, attempt: str, *, answered: bool, login_refused: bool = False) -> int:
    """The attempt brought no list. ``answered``: with a reply other than a refusal, such as HTTP 503, which counts towards a rest.
    ``login_refused``: that says nothing about the list, so another session may ask for it at once.

    Returns how many such replies came in a row. Does nothing if the attempt wasn't getting a list.
    """
    row = conn.execute("SELECT service, host, failures FROM cost_lists WHERE fetch_attempt = ?", (attempt,)).fetchone()
    if row is None:
        return 0
    if login_refused:
        conn.execute("UPDATE cost_lists SET fetch_attempt = NULL, fetch_until = NULL WHERE service = ? AND host = ?", row[:2])
        return row[2]
    failures = row[2] + int(answered)
    rest = answered and failures >= FAILURES_BEFORE_REST
    conn.execute(
        "UPDATE cost_lists SET fetch_attempt = NULL, fetch_until = NULL, failures = ?, ask_after = ? WHERE service = ? AND host = ?",
        (failures, now + (REST_SECONDS if rest else RETRY_SECONDS), row[0], row[1]),
    )
    return failures


def usable(conn: sqlite3.Connection, service: str, host: str) -> bool:
    """Whether any good list was ever stored."""
    row = conn.execute("SELECT costs FROM cost_lists WHERE service = ? AND host = ?", (service, host)).fetchone()
    return bool(row and _read(row[0]))
