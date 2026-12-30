"""Whole runs on a fake clock, through the real file: no refusals, nobody blocked, nobody forgotten.

The single rules are in the vectors (test_state.py runs them).
"""

from __future__ import annotations

import heapq
import itertools
import json
import random
import sqlite3
import subprocess
import sys
import uuid

import pytest

from sagegrass import budget, state as st, turns

CAPACITY = 60000
LIMITS = {
    "red": st.Limits(2.0, 10, 10.0),
    "ops": st.Limits(2.05, 5, 10.0, charged=True),
}


class Server:
    """OPS's way of charging: a window starts at its first call and lasts 60 s; refused calls are charged."""

    def __init__(self) -> None:
        self.ends, self.balance, self.total, self.refused = -1.0, CAPACITY, 0, 0

    def call(self, t: float, cost: int) -> tuple[bool, budget.Observation]:
        if t >= self.ends:
            self.ends, self.balance, self.total = t + 60, CAPACITY, 0
        self.total += 1
        self.balance -= cost
        self.refused += self.balance < 0
        return self.balance >= 0, budget.Observation(self.balance, -(-(self.ends - t) // 1), self.total)


def simulate(path, service, runs, *, seconds, late=0.0, seed=1, slow=None, bare=0.0):
    """Each run sends its next call as soon as the last is reported. Returns (runs, sends, server).

    ``bare``: how many of the calls after the first lose their reply, or get one without figures.
    """
    rnd, clock, order = random.Random(seed), [1000.0], itertools.count()
    scope, server, sends, events = st.Scope(service, f"{service}.example"), Server(), [], []
    sessions = [st.State(path, session=str(i), tool="T/1", clock=lambda: clock[0]) for i in range(len(runs))]
    for i, (run, session) in enumerate(zip(runs, sessions)):
        run.update(sent=0, worst=0.0, done=None, waiting=None)
        with session.transaction() as (conn, now):
            session.declare_limits(conn, now, scope, LIMITS[service])
            if slow:
                turns.set_sharing(session, conn, now, scope, *slow)
        heapq.heappush(events, (1000 + i / 100, next(order), i, None))
    while events:
        clock[0], _, i, reply = heapq.heappop(events)
        t, run, session = clock[0], runs[i], sessions[i]
        if t > 1000 + seconds:
            break
        if reply is not None:
            attempt, outcome, seen = reply
            with session.transaction() as (conn, now):
                turns.report(session, conn, now, attempt, outcome, seen=seen)
            if run["sent"] >= run.get("calls", 10**9):
                run["done"] = t - 1000
                session.leave()
                continue
        if run["waiting"] is None:
            run["waiting"] = (str(uuid.UUID(int=rnd.getrandbits(128))), rnd.choice(run.get("costs", [10000])), t)
        attempt, cost, since = run["waiting"]
        with session.transaction() as (conn, now):
            answer = turns.ask(
                session, conn, now, attempt, scope, "browse",
                cost=cost if service == "ops" else None, head_start=run.get("head_start", 0),
            )
        run["worst"] = max(run["worst"], t - since)
        if not answer.go:
            heapq.heappush(events, (t + answer.ask_again_seconds + rnd.random() / 100, next(order), i, None))
            continue
        sends.append(t)
        run["sent"], run["waiting"] = run["sent"] + 1, None
        ok, seen = server.call(t + 0.05, cost) if service == "ops" else (True, None)
        delay = rnd.uniform(2, 18) if rnd.random() < late else 0.2
        outcome = "accepted" if ok else "refused"
        if ok and bare and len(sends) > 1 and rnd.random() < bare:
            outcome, seen = rnd.choice(["accepted", "no_reply"]), None
        heapq.heappush(events, (t + delay, next(order), i, (attempt, outcome, seen)))
    return runs, sends, server


@pytest.mark.parametrize("service, longest, head_start", [("red", 5, 0), ("red", 5, 60), ("ops", 62, 0)])
def test_a_long_queue_does_not_hold_up_a_late_script(tmp_path, service, longest, head_start) -> None:
    """300 calls are waiting when a script with ten calls, one after the other, begins."""
    clock, scope, server = [1000.0], st.Scope(service, f"{service}.example"), Server()
    bulk, late = (st.State(tmp_path / "s", session=name, clock=lambda: clock[0]) for name in ("bulk", "late"))

    def ask(session, attempt, cost, head_start=0) -> bool:
        with session.transaction() as (conn, now):
            if not turns.ask(session, conn, now, attempt, scope, "browse", cost=cost, head_start=head_start).go:
                return False
            ok, seen = server.call(now, cost) if service == "ops" else (True, None)
            turns.report(session, conn, now, attempt, "accepted" if ok else "refused", seen=seen)
            return True

    for session in (bulk, late):
        with session.transaction() as (conn, now):
            session.declare_limits(conn, now, scope, LIMITS[service])
    queue = [f"{i:03}" for i in range(300)]
    with bulk.transaction() as (conn, now):  # as if each of them went on asking
        conn.executemany(
            "INSERT INTO attempts (id, session, service, domain, action, arrived, asked, cost) VALUES (?, 'bulk', ?, ?, 'browse', ?, 1e9, 6000)",
            [(attempt, *_key(scope), now) for attempt in queue],
        )
    waits, since, sent = [], None, 0
    while len(waits) < 10 and sent < 200:
        clock[0] += 0.5
        while ask(bulk, queue[sent], 6000):
            sent += 1
        if clock[0] >= 1100:
            since = since or clock[0]
            if ask(late, f"late-{len(waits)}", 1500, head_start):
                waits.append(clock[0] - since)
                since = None
    assert len(waits) == 10 and max(waits) <= longest
    assert server.refused == 0 and sent >= 30  # and the long queue moves on


def _key(scope) -> tuple[str, str]:
    return scope.service, scope.domain


def _scans(n: int) -> list[dict]:
    return [{} for _ in range(n)]


def test_red_keeps_its_spacing_and_window_with_five_runs(tmp_path) -> None:
    runs, sends, _ = simulate(tmp_path / "s", "red", _scans(5), seconds=200)
    assert min(b - a for a, b in zip(sends, sends[1:])) >= 2.0 - 1e-9
    assert len(sends) > 95  # and no opening is wasted
    assert max(run["sent"] for run in runs) - min(run["sent"] for run in runs) <= 1


def test_a_head_start_helps_a_short_search_and_blocks_no_scan(tmp_path) -> None:
    plain, _, _ = simulate(tmp_path / "a", "red", [*_scans(4), {"calls": 30}], seconds=400)
    ahead, _, _ = simulate(tmp_path / "b", "red", [*_scans(4), {"calls": 30, "head_start": 60}], seconds=400)
    assert ahead[4]["done"] < 75 < 290 < plain[4]["done"]
    assert max(run["worst"] for run in ahead[:4]) <= 60 + 10


def test_an_endless_run_with_a_head_start_blocks_no_scan(tmp_path) -> None:
    runs, _, _ = simulate(tmp_path / "s", "red", [*_scans(4), {"head_start": 60}], seconds=400)
    assert max(run["worst"] for run in runs) <= 60 + 10
    assert min(run["sent"] for run in runs) >= 5  # a turn at least every 70 s in 400 s


@pytest.mark.parametrize("late", [0.0, 0.1, 0.3])
def test_ops_never_refuses_a_call(tmp_path, late) -> None:
    runs, sends, server = simulate(
        tmp_path / "s", "ops", [{"costs": [2000, 10000, 10000, 20000]} for _ in range(4)], seconds=1200, late=late
    )
    assert server.refused == 0
    assert len(sends) > 60
    assert max(run["worst"] for run in runs) < 180


@pytest.mark.parametrize("seed", [1, 6])
def test_ops_refuses_nothing_when_replies_are_lost_or_have_no_figures(tmp_path, seed) -> None:
    """Both runs are refused if such calls are forgotten when a window renews."""
    runs, sends, server = simulate(
        tmp_path / "s", "ops", [{"costs": [10000, 20000]} for _ in range(6)], seconds=400, late=0.5, bare=0.5, seed=seed
    )
    assert server.refused == 0
    assert len(sends) > 12 and max(run["worst"] for run in runs) < 300  # and it goes on


def test_costly_and_ordinary_calls_both_get_their_turn_with_slow_4(tmp_path) -> None:
    ordinary, costly = [{"costs": [2000, 10000]} for _ in range(2)], [{"costs": [20000]} for _ in range(2)]
    runs, _, server = simulate(tmp_path / "s", "ops", [*ordinary, *costly], seconds=1500, slow=(4, 3))
    assert server.refused == 0
    assert min(run["sent"] for run in costly) >= 5
    assert min(run["sent"] for run in ordinary) >= 5
    assert max(run["worst"] for run in runs) < 300


def test_a_dead_session_holds_nobody_up(tmp_path) -> None:
    path, now = tmp_path / "s", [100.0]
    scope = st.Scope("red", "red.example")
    dead, live = (st.State(path, session=name, clock=lambda: now[0]) for name in ("dead", "live"))

    def ask(session, attempt):
        with session.transaction() as (conn, t):
            session.declare_limits(conn, t, scope, LIMITS["red"])
            return turns.ask(session, conn, t, attempt, scope, "browse").go

    assert ask(dead, "1") and not ask(dead, "2")  # and it is never heard of again
    now[0] = 102.0
    assert not ask(live, "3")
    now[0] = 105.1
    assert ask(live, "3")


def test_an_attempt_is_sent_once(tmp_path) -> None:
    session, scope = st.State(tmp_path / "s", session="a", clock=lambda: 100.0), st.Scope("red", "red.example")
    with session.transaction() as (conn, now):
        with pytest.raises(ValueError, match="limits"):
            turns.ask(session, conn, now, "1", scope, "browse")
        session.declare_limits(conn, now, scope, LIMITS["red"])
        assert turns.ask(session, conn, now, "1", scope, "browse").go
        with pytest.raises(ValueError, match="already sent"):
            turns.ask(session, conn, now, "1", scope, "browse")
        turns.withdraw(conn, "1")  # too late: it still counts
        assert not turns.ask(session, conn, now, "2", scope, "browse").go


def test_real_processes_never_share_an_opening(tmp_path) -> None:
    """Six processes on the real clock, at 50 ms spacing."""
    code = """
import json, sys, time, uuid
from sagegrass import state as st, turns
s, scope, sent = st.State(sys.argv[1]), st.Scope("x", "x.example"), []
with s.transaction() as (c, now):
    s.declare_limits(c, now, scope, st.Limits(0.05, 12, 1.0))
for _ in range(8):
    attempt = str(uuid.uuid4())
    while True:
        with s.transaction() as (c, now):
            answer = turns.ask(s, c, now, attempt, scope, "browse")
        if answer.go:
            break
        time.sleep(min(answer.ask_again_seconds, 0.05))
    sent.append(now)
    with s.transaction() as (c, now):
        turns.report(s, c, now, attempt, "accepted")
print(json.dumps(sent))
"""
    path = tmp_path / "s.sqlite3"
    runs = [
        subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(6)
    ]
    results = [run.communicate(timeout=60) for run in runs]
    assert [err for _out, err in results] == [""] * 6
    sent = sorted(t for out, _err in results for t in json.loads(out))
    assert len(sent) == 48
    assert min(b - a for a, b in zip(sent, sent[1:])) >= 0.05 - 1e-6
    assert all(sum(1 for t in sent if start <= t < start + 1.0) <= 12 for start in sent)
    with sqlite3.connect(path) as raw:
        assert raw.execute("SELECT count(*) FROM attempts WHERE outcome = 'accepted'").fetchone()[0] == 48
