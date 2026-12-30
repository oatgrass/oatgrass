"""The steps, through the public API: every way a call can go, and that an error means nothing was sent."""

from __future__ import annotations

import contextlib
import math
import os
import sqlite3
import subprocess
import sys
from fractions import Fraction

import pytest

import sagegrass
from sagegrass import limiter as limiter_module

URL = "https://ops.example"
CATALOG = {
    "status": "success",
    "response": [{"endpoint": "endpoint", "cost": 1000}, {"endpoint": "browse", "cost": 10000, "alias": ["search"]}, {"endpoint": "huge", "cost": 70000}],
}


def info(balance=50000, ttl=60, total=1) -> dict:
    return {"balance": balance, "ttl": ttl, "total": total}


class World:
    """Several sessions on one file and one fake clock."""

    def __init__(self, path) -> None:
        self.path, self.time = path, 100.0

    def limiter(self, service="red", session="a", **options) -> sagegrass.Limiter:
        state = sagegrass.State(self.path, session=session, tool="test/1", clock=lambda: self.time)
        return sagegrass.Limiter(service, f"https://{getattr(service, 'name', service)}.example", state=state, **options)

    def go(self, ticket: sagegrass.Ticket, catalog=CATALOG) -> sagegrass.Answer:
        """The recipe's loop on this clock. The cost list always comes at once."""
        step = ticket.next()
        while step.code != "RD01":
            if step.code == "RD02":
                step = ticket.costs(catalog, status=200, info=info(59000))
            else:
                assert step.code == "RD03"
                self.time += step.ask_again_seconds
                step = ticket.next()
        return step

    def call(self, limiter, action="browse", status=200, **facts) -> sagegrass.Answer:
        with limiter.begin(action, max_wait=None) as ticket:
            self.go(ticket)
            return ticket.observe(status=status, **facts)

    def rows(self, table) -> list[dict]:
        with sqlite3.connect(self.path) as raw:
            raw.row_factory = sqlite3.Row
            return [dict(row) for row in raw.execute(f"SELECT * FROM {table}")]


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    monkeypatch.setattr(limiter_module, "_told", {})
    monkeypatch.setattr(limiter_module, "_unsaved", [])
    return World(tmp_path / "s.sqlite3")


def raises(code: str):
    return pytest.raises(sagegrass.SagegrassError, match=f"^{code}: ")


def test_a_call_on_red(world) -> None:
    with world.limiter().begin("browse") as ticket:
        assert ticket.next().code == "RD01"
        assert ticket.observe(status=404).code == "RA00"
    later = world.limiter().begin("browse").next()
    assert (later.code, later.reason, later.wait_seconds, later.ask_again_seconds, later.sessions) == ("RD03", "limit", 2.0, 2.0, 1)


def test_a_call_on_ops_gets_the_list_first(world) -> None:
    ticket = world.limiter("ops").begin("Search")
    assert ticket.next().code == "RD02"
    step = ticket.costs(CATALOG, status=200, info=info(59000))
    assert (step.code, step.reason, step.balance) == ("RD03", "limit", 59000)
    world.time += 2.05
    step = ticket.next()
    assert (step.code, step.cost, step.balance, ticket.waited_seconds) == ("RD01", 10000, 49000, pytest.approx(2.05))
    assert ticket.observe(status=200, info=info(49000, 59, 2)).balance == 49000


def test_one_step_at_a_time(world) -> None:
    ticket = world.limiter("ops").begin("browse")
    with pytest.raises(ValueError, match="not been told"):
        ticket.observe(status=200)
    ticket.next()
    with pytest.raises(ValueError, match="cost list"):
        ticket.next()
    ticket.costs(CATALOG, status=200)
    world.go(ticket)
    with pytest.raises(ValueError, match="new ticket"):
        ticket.next()
    for wrong in (lambda l: l.begin(""), lambda l: l.begin("browse", priority="urgent")):
        with pytest.raises(ValueError):
            wrong(world.limiter())


# ---------------------------------------------------------------- results


def test_a_refusal_pauses_everyone(world) -> None:
    answer = world.call(world.limiter(), status=429, retry_after="7")
    assert (answer.code, answer.wait_seconds) == ("RT21", 8.0)
    assert [(n.code, n.share, n.refusals) for n in answer.notices] == [("RN21", Fraction(1, 2), 1)]
    other = world.limiter(session="b").begin("browse").next()
    assert (other.code, other.reason, other.wait_seconds) == ("RD03", "refusal", 8.0)
    assert [n.code for n in other.notices] == ["RN21"]
    assert world.limiter(session="b").begin("browse").next().notices == ()  # told once


@pytest.mark.parametrize("nonsense", ["Wed, 21 Oct 2026 07:28:00 GMT", "nan", "inf", "-5", "", None])
def test_an_unreadable_retry_after_means_a_whole_window(world, nonsense) -> None:
    assert world.call(world.limiter(), status=429, retry_after=nonsense).wait_seconds == 11.0


def test_the_status_first_and_the_figures_later_count_once(world) -> None:
    limiter = world.limiter("ops")
    with limiter.begin("browse") as ticket:
        world.go(ticket)
        first = ticket.observe(status=429)
        again = ticket.observe(status=429, info=info(-1000, 30, 9))
    assert (first.code, again.code, again.balance) == ("RT21", "RT21", -1000)
    with world.limiter("red").begin("browse") as ticket:
        world.go(ticket)
        ticket.observe(status=429)
        ticket.observe(status=429)
    assert {row["service"]: (row["burst"], row["refusals"]) for row in world.rows("services")} == {"ops": (0, 0), "red": (1, 1)}


def two_calls_after_a_slow_reply(world, ending) -> None:
    """A slow reply puts our end of the window 6 s late, so the service charges the next two calls to its new window."""
    prices = [{"endpoint": "endpoint", "cost": 0}, {"endpoint": "browse", "cost": 20000}, {"endpoint": "huge", "cost": 30000}]
    with world.limiter("ops").begin("browse") as ticket:
        assert ticket.next().code == "RD02"
        ticket.costs({"status": "success", "response": prices}, status=200, info=info(60000))
        world.go(ticket)
        starts = world.time
        world.time += 6
        ticket.observe(status=200, info=info(40000, total=2))
    tickets = [world.limiter("ops", session).begin("browse") for session in "ab"]
    for i, ticket in enumerate(tickets):
        world.time = starts + 60.5 + 2.05 * i
        assert ticket.next().code == "RD01"
    for ticket in tickets:
        ticket.no_reply() if ending == "lost" else ticket.observe(status=200)
    world.time = starts + 67  # our window is over too


@pytest.mark.parametrize("ending", ["lost", "no figures"])
def test_calls_that_ended_without_figures_may_be_charged_to_the_next_window(world, ending) -> None:
    two_calls_after_a_slow_reply(world, ending)
    first = world.limiter("ops").begin("browse").next()
    assert (first.code, first.balance) == ("RD01", 0)  # the service's window holds three such calls
    world.time += 2.05
    second = world.limiter("ops", "b").begin("browse").next()
    assert (second.code, second.reason) == ("RD03", "budget")


@pytest.mark.parametrize("ending", ["lost", "no figures"])
def test_a_call_that_does_not_fit_waits_until_those_are_a_minute_old(world, ending) -> None:
    two_calls_after_a_slow_reply(world, ending)
    asked, ticket = world.time, world.limiter("ops").begin("huge")
    step = ticket.next()
    assert (step.code, step.reason, step.balance, step.wait_seconds) == ("RD03", "budget", 20000, pytest.approx(56.55))
    assert world.go(ticket).code == "RD01"
    assert 56 < world.time - asked < 58


def test_what_is_stored_when_figures_are_missing(world) -> None:
    ops, red = world.limiter("ops"), world.limiter("red")

    def outcomes(*reports, limiter=ops) -> str:
        with limiter.begin("browse", max_wait=None) as ticket:
            world.go(ticket)
            for facts in reports:
                ticket.observe(**{"status": 200, **facts})
        return max((row for row in world.rows("attempts") if row["sent"]), key=lambda row: row["sent"])["outcome"]

    assert outcomes({"info": info()}) == "accepted"
    assert outcomes({}) == outcomes({"info": {"total": 3}}) == outcomes({"status": 500}, {}) == "no_figures"
    assert outcomes({"status": 500}, {"status": 500, "info": info(20000, 50, 3)}, {"status": 500}) == "accepted"
    assert outcomes({"info": info(60000, total=0)}) == outcomes({}, {"info": info(60000, total=0)}, {}) == "not_counted"
    assert outcomes({"status": 429}) == "refused_no_figures"
    assert outcomes({"status": 429}, {"status": 429, "info": info()}) == "refused"
    assert outcomes({"status": 429}, {"status": 200}) == "refused_no_figures"
    assert outcomes({"status": 429, "info": info()}, {"status": 429}) == "refused"
    world.time += 100
    assert outcomes({}, limiter=red) == "accepted"  # it has no figures to give


def test_an_exception_in_the_block_is_a_lost_reply_and_carries_on(world) -> None:
    with pytest.raises(TimeoutError, match="mine"):
        with world.limiter().begin("browse") as ticket:
            ticket.next()
            raise TimeoutError("mine")
    assert world.rows("attempts")[0]["outcome"] == "no_reply"
    assert world.limiter().begin("browse").next().wait_seconds == 11.0


def test_a_call_that_never_left_pauses_nothing(world) -> None:
    with pytest.raises(ConnectionError):
        with world.limiter().begin("browse") as ticket:
            ticket.next()
            ticket.not_sent()
            raise ConnectionError
    assert world.limiter().begin("browse").next().wait_seconds == 2.0


def test_leaving_before_rd01_counts_nothing(world) -> None:
    world.call(world.limiter())
    with world.limiter().begin("browse") as ticket:
        assert ticket.next().code == "RD03"
    assert len(world.rows("attempts")) == 1


def test_a_block_that_ends_without_a_report(world) -> None:
    with raises("RX62") as stopped:
        with world.limiter().begin("browse") as ticket:
            ticket.next()
    assert "made 1 call to RED without reporting the result." in str(stopped.value)
    with raises("RX62"):
        with world.limiter("ops").begin("browse") as ticket:
            assert ticket.next().code == "RD02"


def test_three_missing_reports_stop_only_that_session(world) -> None:
    for _ in range(3):
        world.go(world.limiter().begin("browse", max_wait=None))
        world.time += 2
    world.time += 60
    with raises("RX62") as stopped:
        world.limiter().begin("browse").next()
    assert stopped.value.answer.calls == 3
    assert stopped.value.answer.reason == "no_result_yet"
    assert "timeout shorter than 60 seconds" in str(stopped.value)
    assert isinstance(stopped.value, sagegrass.Stop)
    assert world.limiter(session="b").begin("browse").next().code == "RD03"  # its turn will come


def test_a_report_that_comes_after_its_row_is_gone_still_ends_the_block(world) -> None:
    tickets = [world.limiter().begin("browse", max_wait=None) for _ in range(3)]
    for ticket in tickets:
        world.go(ticket)
    world.time += 61
    with raises("RX62"):
        world.limiter().begin("browse").next()
    world.time += 700
    with raises("RX62"):
        world.limiter().begin("browse").next()
    assert world.rows("attempts") == []
    tickets[0].observe(status=200)
    assert world.limiter().begin("browse").next().code == "RD01"


@pytest.mark.parametrize("service", ["red", "ops"])
def test_a_refusal_counts_even_if_the_file_was_deleted_meanwhile(world, service) -> None:
    ticket = world.limiter(service).begin("browse", max_wait=None)
    world.go(ticket)
    world.path.unlink()
    answer = ticket.observe(status=429, retry_after=300)
    assert (answer.code, answer.wait_seconds) == ("RT21", 301.0)
    world.time += 5
    waiting = world.limiter(service, session="b").begin("browse", max_wait=None).next()
    assert (waiting.code, waiting.reason, waiting.wait_seconds) == ("RD03", "refusal", 296.0)


def test_a_budget_that_renews_after_years_is_waited_for_with_a_warning(world) -> None:
    world.call(world.limiter("ops"), info=info(5000, 1_800_000_000, 2))
    world.time += 3000
    waiting = world.limiter("ops").begin("browse", max_wait=None).next()
    assert (waiting.code, waiting.reason) == ("RD03", "budget")
    assert "WARNING: That is more than a day" in waiting.text and "Contact OPS's staff." in waiting.text
    with raises("RT11") as stopped:
        world.limiter("ops").begin("browse").next()
    assert "Contact OPS's staff." in str(stopped.value)


def test_a_session_declares_its_limits_again_after_a_long_rest(world) -> None:
    careful = sagegrass.Profile("red", 10.0, sagegrass.Rule(10, 10.0))
    a, b = world.limiter(careful), world.limiter(session="b")
    world.call(a)
    world.time += 1801
    assert world.call(b).code == "RA00"
    assert len(world.rows("limits")) == 1
    world.time += 3
    assert a.begin("browse").next().wait_seconds == pytest.approx(7.0)


def test_a_lost_call_cannot_shorten_a_refusal_pause(world) -> None:
    world.go(world.limiter().begin("browse"))
    world.call(world.limiter(session="b"), status=429, retry_after=100)
    world.time = 160
    step = world.limiter(session="b").begin("browse", max_wait=None).next()
    assert (step.reason, step.wait_seconds) == ("refusal", 43.0)
    assert world.rows("attempts")[0]["outcome"] == "no_reply"


def test_a_reported_timeout_uses_the_rest_of_the_budget_window(world) -> None:
    limiter = world.limiter("ops")
    ticket = limiter.begin("browse")
    world.go(ticket)
    world.time = 120
    ticket.no_reply()
    assert limiter.begin("browse", max_wait=None).next().wait_seconds == 41.0


def test_timeouts_are_reports(world) -> None:
    for _ in range(4):
        with world.limiter().begin("browse", max_wait=None) as ticket:
            world.go(ticket)
            ticket.no_reply()
        world.time += 70


def test_a_result_that_cannot_be_saved_waits_for_the_next_ticket(world, monkeypatch) -> None:
    limiter = world.limiter()
    ticket = limiter.begin("browse")
    ticket.next()
    whole = limiter.state.path
    limiter.state.path = whole.parent  # a folder: it can't be opened as a file
    assert ticket.observe(status=429, retry_after=9).code == "RT21"  # doesn't raise
    with raises("RX61"):
        limiter.begin("browse").next()
    limiter.state.path = whole
    world.time += 4
    # 9 + 1, less the 4 that passed
    assert limiter.begin("browse").next().wait_seconds == pytest.approx(6.0)


def _broken(limiter) -> None:
    limiter.state.path = limiter.state.path.parent  # a folder: it can't be opened as a file


@pytest.mark.parametrize("nothing_said", [None, 0])
def test_a_refusal_without_a_time_that_is_saved_late_still_pauses_for_a_whole_window(world, nothing_said) -> None:
    limiter = world.limiter()
    whole, ticket = limiter.state.path, limiter.begin("browse")
    ticket.next()
    _broken(limiter)
    ticket.observe(status=429, retry_after=nothing_said)
    limiter.state.path = whole
    world.time += 1.4
    assert limiter.begin("browse").next().wait_seconds == pytest.approx(11.0)


def test_an_unsaved_refusal_reaches_the_others_at_the_scripts_next_step(world) -> None:
    red, ops, other = world.limiter(), world.limiter("ops"), world.limiter(session="b")
    whole, ticket = red.state.path, red.begin("browse")
    ticket.next()
    _broken(red)
    answer = ticket.observe(status=429)
    assert (answer.code, answer.wait_seconds, answer.reason) == ("RT21", 11.0, "not_shared")
    assert "other scripts don't know about this yet" in answer.text
    red.state.path = whole
    assert other.begin("browse").next().reason == "limit"  # as the answer said
    ops.begin("browse").next()  # any step of the same script will do, also for another service
    assert other.begin("browse").next().reason == "refusal"


def test_a_refused_cost_list_that_could_not_be_saved_is_not_forgotten(world) -> None:
    ops, other = world.limiter("ops"), world.limiter("ops", session="b")
    whole = ops.state.path
    with raises("RX61"), ops.begin("browse") as ticket:
        assert ticket.next().code == "RD02"
        _broken(ops)
        try:
            ticket.costs(None, status=429, retry_after=100)
        finally:
            ops.state.path = whole  # so leaving the block saves it
    waits = other.begin("browse").next()
    assert (waits.code, waits.reason, waits.wait_seconds) == ("RD03", "refusal", pytest.approx(101.0))


def test_a_refusal_that_another_thread_could_not_save_is_not_forgotten(world) -> None:
    """It comes in between the other thread's save and its clean-up."""
    limiter = world.limiter()
    whole, refused = limiter.state.path, limiter.begin("browse")
    refused.next()
    world.time += 2
    real = limiter.state.transaction

    @contextlib.contextmanager
    def transaction():
        with real() as decision:
            yield decision
        limiter.state.transaction = real
        _broken(limiter)
        refused.observe(status=429, retry_after=100)
        limiter.state.path = whole

    limiter.state.transaction = transaction
    with limiter.begin("browse") as ticket:
        assert ticket.next().code == "RD01"
        ticket.observe(status=200)
    assert world.limiter(session="b").begin("browse").next().wait_seconds == pytest.approx(101.0)


def test_an_unsaved_refusal_is_saved_when_the_script_ends(tmp_path) -> None:
    code = """
import sys, sagegrass
limiter = sagegrass.Limiter("red", "https://red.example")
ticket, path = limiter.begin("browse"), limiter.state.path
ticket.next()
limiter.state.path = path.parent
ticket.observe(status=429, retry_after=100)
limiter.state.path = path
"""
    env = {**os.environ, sagegrass.PATH_VARIABLE: str(tmp_path / "s.sqlite3")}
    subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=60)
    status = sagegrass.status(state=sagegrass.State(tmp_path / "s.sqlite3"))
    assert [(s.name, s.pause_reason) for s in status.services] == [("red", "refusal")]


# ---------------------------------------------------------------- the cost list


@pytest.mark.parametrize(
    "catalog, status, cause",
    [
        ({"status": "failure"}, 200, "the reply was not a cost list"),
        (None, 503, "HTTP 503"),
        (CATALOG, 500, "HTTP 500"),
        (None, 429, "refused"),
    ],
)
def test_no_cost_list_means_no_call(world, catalog, status, cause) -> None:
    ticket = world.limiter("ops").begin("browse")
    ticket.next()
    with raises("RT51") as stopped:
        ticket.costs(catalog, status=status)
    assert cause in stopped.value.answer.cause
    assert "browse" not in [row["action"] for row in world.rows("attempts")]


def _charged_ops(world, balance: int) -> sagegrass.Limiter:
    """OPS an hour after its list was fetched, with ``balance`` units left and 60 s to go."""
    limiter = world.limiter("ops")
    world.call(limiter, info=info())
    world.time += 3600
    with sqlite3.connect(world.path) as raw:
        raw.execute("UPDATE budgets SET balance = ?, window_ends = ?", (balance, world.time + 60))
    return limiter


def test_a_refresh_of_the_list_that_fails_is_tried_again(world) -> None:
    ticket = _charged_ops(world, 1500).begin("browse")
    assert ticket.next().code == "RD02"
    step = ticket.costs(None, status=503)  # the old list stays in use, but the budget is used up
    while step.code == "RD03":
        world.time += step.ask_again_seconds
        step = ticket.next()
    assert step.code == "RD02"
    assert ticket.costs(CATALOG, status=200, info=info(59000)).code == "RD03"
    assert world.go(ticket).code == "RD01"
    assert [row["action"] for row in world.rows("attempts")].count("cost list") == 2


@pytest.mark.parametrize(
    "status, reply", [(200, {"status": "failure", "error": "invalid token", "info": info(60000, 60, 0)}), (200, {"status": "failure", "info": {"total": 0}}), (401, None), (403, None), (302, None)]
)
def test_a_refused_login_ends_the_ticket_and_nothing_else(world, status, reply) -> None:
    """OPS answers a wrong key with HTTP 200, and with the figures of a budget that nobody uses."""
    for _ in range(3):
        ticket = world.limiter("ops", "bad key").begin("browse", max_wait=None)
        with raises("RX52") as stopped:
            assert ticket.next().code == "RD02"
            ticket.costs(reply, status=status)
        assert isinstance(stopped.value, sagegrass.Stop) and "Check the API key and the address." in str(stopped.value)
        world.time += 62
    assert world.rows("cost_lists")[0]["failures"] == 0
    assert world.limiter("ops", "good").begin("browse").next().code == "RD02"


def test_a_refused_login_is_not_used_with_an_old_list(world) -> None:
    ticket = _charged_ops(world, 40000).begin("browse")
    ticket.next()
    with raises("RX52"):
        ticket.costs(None, status=401)
    assert [row["action"] for row in world.rows("attempts")] == ["cost list"]


def test_after_a_refusal_the_prices_are_fetched_again(world) -> None:
    limiter = world.limiter("ops")
    world.call(limiter, info=info())
    world.call(limiter, status=429, retry_after=30, info=info(-1, 30, 2))
    ticket = limiter.begin("browse")
    world.time += 61
    assert ticket.next().code == "RD02"


def test_a_renamed_list_request_is_not_repeated_for_ever(world) -> None:
    for _ in range(3):
        with raises("RT51") as stopped, world.limiter("ops").begin("browse", max_wait=None) as ticket:
            world.go(ticket, catalog={"status": "failure"})
        world.time += 6
    assert "may have renamed" in str(stopped.value)
    before = len(world.rows("attempts"))
    with raises("RT51"):
        world.limiter("ops").begin("browse").next()
    assert len(world.rows("attempts")) == before
    assert "endpoint" not in str(stopped.value)  # it never suggests what to send


def test_actions_that_can_never_go(world) -> None:
    limiter = world.limiter("ops")
    world.call(limiter, info=info())
    with raises("RX51") as stopped:
        world.go(limiter.begin("huge", max_wait=None))
    assert (stopped.value.answer.reason, stopped.value.answer.cost) == ("costs_too_much", 70000)
    with raises("RX51") as stopped:
        limiter.begin("typo").next()
    assert stopped.value.answer.reason == "not_listed"


def test_a_list_that_nobody_asked_for_is_not_taken(world) -> None:
    ticket = world.limiter("ops").begin("browse")
    with pytest.raises(ValueError, match="not been told to get the cost list"):
        ticket.costs(CATALOG, status=200)
    assert world.go(ticket).cost == 10000


def test_a_service_that_is_down_is_left_alone(world) -> None:
    """Three tries, then ten minutes of rest for every script."""
    asked = []
    while world.time < 100 + 1200:
        ticket = world.limiter("ops").begin("browse", max_wait=None)
        with pytest.raises(sagegrass.TryLater) as later:
            while (step := ticket.next()).code == "RD03":
                world.time += step.ask_again_seconds
            asked.append(world.time)
            ticket.costs(None, status=503)
        assert later.value.code == "RT51"
        world.time += 1
    assert 3 <= len(asked) <= 5 and all(later - earlier >= 600 for earlier, later in zip(asked[2:], asked[3:]))


# ---------------------------------------------------------------- waiting


def test_max_wait_counts_the_whole_ticket(world) -> None:
    world.call(world.limiter(), status=429, retry_after=8)
    ticket = world.limiter().begin("browse", max_wait=10)
    assert ticket.next().wait_seconds == 9.0
    world.time += 5
    world.call_refused = world.limiter(session="b")
    ticket.next()
    with sqlite3.connect(world.path) as raw:
        raw.execute("UPDATE services SET pause_until = 120")
    with raises("RT11") as stopped:
        ticket.next()
    assert (stopped.value.answer.wait_seconds, stopped.value.answer.max_wait) == (15.0, 10.0)
    assert isinstance(stopped.value, sagegrass.TryLater)
    assert [row for row in world.rows("attempts") if row["sent"] is None] == []


def test_a_pause_by_hand(world) -> None:
    limiter, ticket = world.limiter(), world.limiter().begin("browse", max_wait=5)
    assert sagegrass.pause(state=limiter.state) and not sagegrass.pause(state=limiter.state)
    step = ticket.next()
    assert (step.code, step.reason, step.wait_seconds, step.ask_again_seconds) == ("RD03", "manual", None, 2.0)
    assert step.text == "You paused RED. Ask again in 2 seconds."
    world.time += 5
    with raises("RT12") as stopped:
        ticket.next()
    assert "import sagegrass; sagegrass.resume('red')" in str(stopped.value)
    patient = limiter.begin("browse", max_wait=None)
    world.time += 99999
    assert patient.next().reason == "manual"
    assert sagegrass.resume("red", state=limiter.state)
    assert patient.next().code == "RD01"
    # The others stay paused
    assert world.limiter("ops", session="b").begin("browse").next().reason == "manual"


def test_the_text_of_a_pause_says_how_to_end_it_whatever_the_script_calls_the_site(world) -> None:
    limiter = world.limiter(label="Mine")
    sagegrass.pause("mine", service="red", state=limiter.state)
    with raises("RT12") as stopped:
        limiter.begin("browse", max_wait=0).next()
    command = str(stopped.value).split("import sagegrass; ")[1].split('"')[0]
    assert eval(command.replace(")", ", state=limiter.state)")) is True
    assert limiter.begin("browse").next().code == "RD01"


def test_a_damaged_file_says_what_to_do(world) -> None:
    limiter = world.limiter()
    limiter.state.path.write_bytes(b"not a database, but long enough to be taken for a file of another kind" * 20)
    with raises("RX61") as stopped:
        limiter.begin("browse").next()
    text = str(stopped.value)
    assert str(limiter.state.path) in text and "stop all scripts that use Sagegrass, delete it, wait a minute" in text


def _damage(world, sql: str) -> None:
    with contextlib.closing(sqlite3.connect(world.path)) as raw, raw:
        raw.execute(sql)


@pytest.mark.parametrize(
    "table, change",
    [
        ("clock", "written = 'ABC'"),
        ("services", "pause_until = 'ABC'"),
        ("services", "refusals = -1"),
        ("budgets", "balance = 'ABC'"),
        ("budgets", "window_ends = 9e999"),
        ("budgets", "capacity = NULL, capacity_exact = 1"),
        ("limits", "requests = 2.5"),
        ("limits", "label = x'00'"),
        ("sharing", "total_tools = 1, unseen_tools = 1"),
    ],
)
def test_an_impossible_value_in_the_file_stops_every_session(world, table, change) -> None:
    first, second = world.limiter("ops", slow=4), world.limiter("ops", session="b")
    out, waiting = first.begin("browse", max_wait=None), second.begin("browse", max_wait=None)
    world.go(out)
    waiting.next()
    _damage(world, "INSERT OR IGNORE INTO services (service, domain) VALUES ('ops', 'ops.example')")
    _damage(world, f"UPDATE {table} SET {change}")
    before = world.path.read_bytes()
    state = first.state
    for step in (
        waiting.next, first.begin("browse").next, lambda: sagegrass.status(state=state), lambda: sagegrass.pause("ops", state=state),
        lambda: sagegrass.resume("ops", state=state), lambda: sagegrass.reset(state=state),
    ):
        with raises("RX61") as stopped:
            step()
        assert f"impossible value in {table}." in str(stopped.value) and "delete it, wait a minute" in str(stopped.value)
    # A result is never lost, and reporting it never raises
    answer = out.observe(status=429, retry_after=30)
    assert (answer.code, answer.wait_seconds, answer.reason) == ("RT21", 31.0, "not_shared")
    assert world.path.read_bytes() == before, "nobody repairs the file"
    world.path.unlink()
    assert first.begin("browse", max_wait=None).next().reason == "refusal"
    assert second.begin("browse", max_wait=None).next().reason == "refusal"
    assert limiter_module._unsaved == []


def test_unusual_values_are_not_damage(world) -> None:
    """A balance below zero, a fraction of a unit, whole numbers for times, and what a later version may add."""
    limiter = world.limiter("ops")
    world.call(limiter, info=info(-5000))
    _damage(world, "UPDATE budgets SET balance = -5000.5, capacity = 60000, window_ends = 120")
    _damage(world, "UPDATE attempts SET outcome = 'new', cost = NULL")
    _damage(world, "INSERT INTO meta VALUES ('fork.note', x'00')")
    _damage(world, "ALTER TABLE budgets ADD COLUMN extra")
    _damage(world, "UPDATE budgets SET extra = 'ABC'")
    assert limiter.begin("browse", max_wait=None).next().code == "RD03"


def test_a_script_ends_quietly_beside_a_damaged_file(tmp_path) -> None:
    path = tmp_path / "s.sqlite3"
    code = """
import sqlite3, sagegrass
limiter = sagegrass.Limiter("red", "https://red.example")
ticket = limiter.begin("browse")
ticket.next()
raw = sqlite3.connect(limiter.state.path)
raw.execute("UPDATE clock SET written = 'ABC'")
raw.commit()
raw.close()
ticket.observe(status=429)
"""
    env = {**os.environ, sagegrass.PATH_VARIABLE: str(path)}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stderr) == (0, "")


def test_a_pause_by_hand_stops_the_request_for_the_list_too(world) -> None:
    limiter = world.limiter("ops")
    sagegrass.pause("ops", state=limiter.state)
    assert limiter.begin("browse").next().reason == "manual"


def test_high_priority_goes_first(world) -> None:
    world.call(world.limiter())
    first, urgent = world.limiter().begin("browse"), world.limiter(session="b").begin("browse", priority="high")
    first.next(), urgent.next()
    world.time += 2
    assert (first.next().code, urgent.next().code) == ("RD03", "RD01")


def test_a_script_may_go_slower_but_not_faster(world) -> None:
    slow, fast = world.limiter(min_interval=30), world.limiter(session="b", min_interval=0.1)
    world.call(slow)
    assert slow.begin("browse").next().wait_seconds == 30.0
    assert fast.begin("browse").next().wait_seconds == 2.0  # the other's own pace doesn't bind it


def test_a_scripts_own_gap_may_be_longer_than_the_file_remembers(world) -> None:
    hourly = world.limiter(min_interval=3600)
    world.call(hourly)
    world.time += 700
    world.call(world.limiter(session="b"))  # the file forgets the hourly script's call
    assert hourly.begin("browse", max_wait=None).next().wait_seconds == 2900.0


def test_a_ticket_is_not_told_to_ask_again_after_its_time(world) -> None:
    limiter = world.limiter()
    sagegrass.pause(state=limiter.state)
    ticket = limiter.begin("browse", max_wait=1)
    assert ticket.next().ask_again_seconds == 1.0
    world.time += 1
    with raises("RT12"):
        ticket.next()


# ---------------------------------------------------------------- sharing, outside use, status, reset


def test_the_sharing_setting(world) -> None:
    a = world.limiter(slow=4)
    world.call(a)
    step = world.limiter(session="b").begin("browse").next()
    assert (step.wait_seconds, step.total_tools, step.unseen_tools) == (8.0, 4, 3)
    step = world.limiter(session="b", slow=2).begin("browse").next()
    assert [n.code for n in step.notices] == ["RN41"]
    assert step.unseen_tools == 3
    for bad in ({"slow": 0}, {"slow": 1, "unseen": 1}, {"slow": 3, "unseen": 3}, {"slow": 3, "unseen": 0}):
        with pytest.raises(ValueError):
            world.limiter(**bad)


def test_one_tool_in_all_shares_with_nobody(world) -> None:
    world.call(world.limiter(slow=1))
    step = world.limiter(unseen=0).begin("browse").next()
    assert (step.wait_seconds, step.total_tools) == (2.0, None)


def test_calls_that_sagegrass_did_not_make(world) -> None:
    limiter, notices = world.limiter("ops"), []
    world.call(limiter)
    for _ in range(3):
        world.time += 61
        notices.append([(n.code, n.outside_calls) for n in world.call(limiter, info=info(20000, 60, 5)).notices])
    assert notices == [[], [("RN31", 4)], []]  # in two windows, and said once


def test_discogs_counts_by_network(world) -> None:
    limiter, notices = world.limiter("discogs"), []
    for _ in range(2):
        world.time += 61
        notices += world.call(limiter, info={"used": "9"}).notices
    assert [str(n) for n in notices] == ["RN31: DISCOGS counted 7 more calls than Sagegrass recorded. Another tool may be using your network."]


def test_our_own_calls_that_discogs_still_counts_are_not_somebody_elses(world) -> None:
    """Seen live: with nothing else running, Discogs counted a call of ours that was 71 s old."""
    limiter, sent, notices = world.limiter("discogs"), [], []
    for gap in (0, 3, 3, 3, 71, 3, 3, 3, 71, 3, 3, 3):
        world.time += gap
        sent.append(world.time)
        used = sum(t > world.time - 80 for t in sent)
        notices += world.call(limiter, info={"used": str(used)}).notices
    assert notices == []


def test_status_and_reset(world) -> None:
    limiter = world.limiter(slow=3)
    assert sagegrass.status(state=limiter.state) == sagegrass.Status()
    assert not world.path.exists()  # asking creates nothing
    world.call(limiter, status=429, retry_after=9)
    world.time += 4
    red = sagegrass.status(state=limiter.state).services[0]
    assert (red.name, len(red.sessions), red.share, red.refusals, red.pause_seconds) == ("red", 1, Fraction(1, 2), 1, 6.0)
    assert (red.last_refusal_seconds, red.faster_in_seconds, red.total_tools, red.unseen_tools) == (4.0, 306.0, 3, 2)
    assert [n.code for n in red.notices] == ["RN21"]
    cleared = sagegrass.reset(state=limiter.state)
    assert [(r.name, r.total_tools, r.slowdown, r.pause_seconds, r.sessions) for r in cleared] == [("red", 3, True, 6.0, 1)]
    assert sagegrass.reset(state=limiter.state) == []
    limiter.state.leave()
    red = sagegrass.status(state=limiter.state).services[0]
    # A pause shows with nobody running
    assert (red.sessions, red.pause_seconds, red.total_tools) == ((), 6.0, None)
    world.time += 7
    assert sagegrass.status(state=limiter.state).services == ()


def test_faster_again_is_said_once(world) -> None:
    limiter = world.limiter()
    world.call(limiter, status=429, retry_after=1)
    world.time += 400
    assert [(n.code, n.share) for n in world.call(limiter).notices] == [("RA21", 1)]
    assert "to its usual pace." in sagegrass.Answer("RA21", "RED", share=Fraction(1)).text


def test_paused_services_nobody_uses(world) -> None:
    state = world.limiter().state
    sagegrass.pause("ops", state=state)
    status = sagegrass.status(state=state)
    assert [(s.name, s.paused_by_user) for s in status.services] == [("ops", True)]
    sagegrass.pause(state=state)
    assert sagegrass.status(state=state).all_paused_by_user
    assert sagegrass.status(state=state).resumed == ()
    sagegrass.resume("red", state=state)
    status = sagegrass.status(state=state)
    assert status.all_paused_by_user and status.resumed == ("red",)


def test_every_code_has_a_sentence() -> None:
    answer = dict(service="RED", wait_seconds=1, ask_again_seconds=0.5, share=Fraction(1, 3), outside_calls=1, total_tools=3,
                  unseen_tools=2, max_wait=5, cause="x", calls=2, reason_text="y")
    texts = {code: sagegrass.Answer(code, **answer).text for code in sagegrass.CODES}
    assert all(text[-1] == "." and "None" not in text for text in texts.values()), texts
    assert "1 second," in texts["RT11"]


@pytest.mark.parametrize("units, seconds, cost", [(60000, 60, 10000), (200, 120, 1), (200, 120, 5), (30, 20, 5), (60000, 300, 10000)])
def test_any_size_and_length_of_window_is_learned_and_kept_to(tmp_path, units, seconds, cost) -> None:
    """Both are the server's settings, so nothing here may depend on 60,000 units or 60 seconds."""
    prices = {"status": "success", "response": [{"endpoint": "endpoint", "cost": 0}, {"endpoint": "browse", "cost": cost}]}
    clock, ends, left, total, sent = [1000.0], 0.0, 0, 0, 0
    limiter = sagegrass.Limiter("ops", "https://ops.example", state=sagegrass.State(tmp_path / "s", clock=lambda: clock[0]))

    def serve(price: int) -> dict:
        nonlocal ends, left, total
        if clock[0] >= ends:
            ends, left, total = clock[0] + seconds, units, 0
        left, total = left - price, total + 1
        assert left >= 0, f"over budget at {clock[0]}"
        return {"balance": left, "ttl": math.ceil(ends - clock[0]), "total": total}

    while clock[0] < 1000 + 4 * seconds:
        ticket = limiter.begin("browse", max_wait=None)
        answer = ticket.next()
        while answer.code != "RD01":
            if answer.code == "RD02":
                answer = ticket.costs(prices, status=200, info=serve(0))
            else:
                clock[0] += answer.ask_again_seconds
                answer = ticket.next()
        last, reply, sent = answer, serve(cost), sent + 1
        clock[0] += 0.2
        ticket.observe(status=200, info=reply)
    # The budget or the spacing sets the pace
    assert sent >= 0.8 * 4 * min(units // cost, seconds / 2.05)
    assert last.capacity == units and last.window_seconds == pytest.approx(seconds, abs=1)


@pytest.mark.parametrize("header, date, pause", [
    ("Mon, 28 Dec 2026 12:02:00 GMT", 1798459200, 121.0),  # 12:00:00 by the server
    ("Mon, 28 Dec 2026 12:02:00 GMT", "Mon, 28 Dec 2026 12:00:00 GMT", 121.0),
    ("Mon, 28 Dec 2026 12:02:00 -0000", 1798459200, 121.0),
    ("Mon Dec 28 12:02:00 2026", 1798459200, 121.0),  # an old form, without a time zone
    ("Mon, 28 Dec 2026 11:00:00 GMT", 1798459200, 11.0),  # already over: a whole window
    ("120", "1e300", 121.0),  # a Date that can't be read is never an error
    ("120", None, 121.0),
])
def test_retry_after_may_be_a_date(world, header, date, pause) -> None:
    answer = world.call(world.limiter(), status=429, retry_after=header, date=date)
    assert answer.wait_seconds == pytest.approx(pause)


def test_a_date_without_the_servers_own_counts_from_this_computers_time(world, monkeypatch) -> None:
    monkeypatch.setattr(limiter_module.time, "time", lambda: 1798459200 - 30)
    answer = world.call(world.limiter(), status=429, retry_after="Mon, 28 Dec 2026 12:02:00 GMT")
    assert answer.wait_seconds == pytest.approx(151.0)
