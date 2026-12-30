"""The budget arithmetic by itself (``sagegrass.budget``)."""

from __future__ import annotations

from typing import Any

import pytest
from sagegrass import budget

COSTS = {
    "endpoint": 1000,
    "index": 20000,
    "browse": 2000,
    "torrent": 4000,
    "add_tag": 2000,
    "top10": 30000,
}


def _catalog_payload(costs: dict[str, int] | None = None) -> dict[str, Any]:
    rows = [{"endpoint": n, "alias": [], "cost": c, "need_token": False} for n, c in (costs or COSTS).items()]
    rows[4]["alias"] = ["addtag"]
    return {"status": "success", "response": rows, "info": {}}


def test_parse_catalog_flattens_aliases_to_canonical_cost() -> None:
    costs = budget.parse_catalog(_catalog_payload())
    assert costs is not None
    assert costs["add_tag"] == costs["addtag"] == 2000
    assert costs["index"] == 20000


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "failure", "error": "failure", "response": [], "info": {"source": "Gazelle", "version": 1}},
        {"status": "success", "response": []},
        {"status": "success", "response": {"a": 1}},
        {"status": "success", "response": [{"endpoint": "x"}]},
        "<html>",
        None,
    ],
)
def test_parse_catalog_rejects_anything_that_is_not_a_catalog(payload: object) -> None:
    assert budget.parse_catalog(payload) is None


def test_a_price_that_is_not_a_whole_number_is_unknown_never_rounded_down() -> None:
    rows = [{"endpoint": "browse", "cost": 0.9}, {"endpoint": "artist", "cost": "3000"}, {"endpoint": "index", "cost": 2000.0}]
    assert budget.parse_catalog({"status": "success", "response": rows}) == {"artist": 3000, "index": 2000}
    assert budget.parse_catalog({"status": "success", "response": rows[:1]}) is None


def test_parse_info_requires_balance_and_ttl() -> None:
    assert budget.parse_info({"balance": 59000, "ttl": 60, "total": 1}) == budget.Observation(59000, 60.0, 1)
    assert budget.parse_info({"total": 1, "ttl": 5}) is None
    assert budget.parse_info({"source": "Gazelle", "version": 1}) is None
    assert budget.parse_info(None) is None


def test_merge_observation_takes_lower_balance_within_window() -> None:
    # A late response (39000) must not raise a balance a newer reservation lowered (19000).
    merged = budget.merge_observation(
        stored_balance=19000, stored_window_ends=160.0, observation=budget.Observation(39000, 60.0), now=100.0
    )
    assert merged is not None and merged[0] == 19000


def test_merge_observation_new_window_replaces_and_old_window_is_ignored() -> None:
    new = budget.merge_observation(
        stored_balance=0, stored_window_ends=160.0, observation=budget.Observation(59000, 60.0), now=161.0
    )
    assert new is not None and new[0] == 59000
    old = budget.merge_observation(
        stored_balance=59000, stored_window_ends=221.0, observation=budget.Observation(100, 1.0), now=161.0, length=60.0
    )
    assert old is None
    unsure = budget.merge_observation(
        stored_balance=59000, stored_window_ends=221.0, observation=budget.Observation(100, 1.0), now=161.0
    )
    assert unsure == (100, 221.0)  # without a length, the lower balance is kept


@pytest.mark.parametrize(
    "stored, ttl, total, waited, expected",
    [
        (None, 23, 9, 0.2, None),  # not a window's first call: it says little
        (None, 120, 1, 0.0, 120),
        (None, 58, 1, 2.5, 60.5),  # the server took a while to answer
        (60, 59, 1, 0.8, 60),  # only rounding
        (60, 120, 1, 0.0, 120),
        (60, 100, 7, 0.0, 100),  # any longer ttl shows it
        (60, 20, 7, 0.0, 60),
        (120, 60, 1, 0.5, 60.5),  # the server made its windows shorter
    ],
)
def test_the_length_of_a_window_comes_from_the_replies(stored, ttl, total, waited, expected) -> None:
    assert budget.length_seen(stored, budget.Observation(0, ttl, total), waited, began=total == 1) == expected


def test_a_ttl_that_is_no_number_of_seconds_gives_no_figures() -> None:
    assert budget.parse_info({"balance": 1, "ttl": float("inf")}) is None
    assert budget.parse_info({"balance": 1, "ttl": 300}).ttl == 300  # as long as the server says


def test_no_reply_raises_the_balance_within_a_window() -> None:
    """The server's figure knows nothing of the calls that are still on their way."""
    merged = budget.merge_observation(
        stored_balance=18000, stored_window_ends=160.0, observation=budget.Observation(53000, 59.0), now=101.0
    )
    assert merged == (18000, 160.0)


def test_headroom_reserve_is_the_outside_tools_share() -> None:
    assert budget.headroom_reserve(60000, 0, 1) == 0  # nothing declared
    assert budget.headroom_reserve(60000, 1, 2) == 30000  # --slow 2
    assert budget.headroom_reserve(60000, 3, 4) == 45000  # --slow 4
    assert budget.headroom_reserve(60000, 3, 8) == 22500  # --slow 8 --unseen 3
    assert budget.headroom_reserve(None, 2, 3) == 0


def test_capacity_seen_is_a_lower_bound_and_exact_on_a_windows_first_call() -> None:
    assert budget.capacity_seen(budget.Observation(balance=58500, ttl=50, total=2), 500) == 59000
    assert budget.capacity_seen(budget.Observation(balance=59500, ttl=60, total=1), 500) == 60000
    assert budget.capacity_seen(budget.Observation(balance=58500, ttl=50, total=2), None) is None
