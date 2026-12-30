"""``sagegrass-protocol-v1-definition.md`` says enough to write a client: ``second_client.py``, written from it, passes the same vectors."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest
import second_client
import sagegrass
from second_client import Client, Never, Refused

PACKAGE = Path(__file__).resolve().parents[1]
VECTORS = sorted((PACKAGE / "vectors" / "v1").glob("*.json"))


def _do(c: Client, step: dict):
    at = (step["scope"]["service"], step["scope"]["domain"]) if "scope" in step else None
    match step["do"]:
        case "join":
            return c.join()
        case "leave":
            return c.leave()
        case "sql":
            return [c.run(statement) for statement in step["sql"]]
        case "agreed_protocol":
            return c.agreed_protocol()
        case "limits":
            return c.limits(at, **step["limits"])
        case "common_limits":
            return c.common_limits(at)
        case "pause" | "resume":
            return c.set_paused(step["do"] == "pause", step.get("name", "*"), step.get("service"))
        case "is_paused":
            return c.is_paused(step["service"], step.get("label"))
        case "sharing":
            return c.set_sharing(at, step["total"], step["unseen"])
        case "reset":
            return c.reset(at)
        case "ask":
            return c.ask(at, step["attempt"], step["action"], step.get("cost"), step.get("head_start", 0))
        case "next":
            return c.next(at, step["host"], step["action"], step["attempt"], step["list_attempt"], step.get("head_start", 0))
        case "report":
            return c.report(
                step["attempt"], step["outcome"], step.get("retry_after"), step.get("info"), step.get("date"), step.get("cost"), scope=at
            )
        case "store_costs":
            return c.store_costs(at[0], step["host"], step["costs"])
        case "costs_failed":
            return c.costs_failed(step["attempt"], step["answered"], step.get("login_refused", False))
    raise AssertionError(step["do"])


def _run(path: Path, step: dict):
    with Client(path, step["client"], step["at"], step.get("protocol", "1.0"), step.get("library", ("second-client", "1"))) as client:
        return _do(client, step)


@pytest.mark.parametrize("vector", VECTORS, ids=lambda p: p.stem)
def test_vector(vector: Path, tmp_path: Path) -> None:
    case, path = json.loads(vector.read_text(encoding="utf-8")), tmp_path / "v.sqlite3"
    if "start" in case:
        with Client(path, "setup", 0.0):
            pass
        with sqlite3.connect(path) as raw:
            raw.execute("DELETE FROM clock")
            for statement in case["start"]["sql"]:
                raw.execute(statement)
    for step in case["steps"]:
        if step.get("error") is True:
            with pytest.raises(Refused):
                _run(path, step)
        elif "error" in step:
            with pytest.raises(Never, match=step["error"]):
                _run(path, step)
        else:
            got, wanted = _run(path, step), step.get("expect")
            if isinstance(wanted, dict):
                got = {key: got.get(key) for key in wanted}
                wanted = {key: pytest.approx(value, abs=1e-3) if isinstance(value, float) else value for key, value in wanted.items()}
            if "expect" in step:
                assert got == (pytest.approx(wanted, abs=1e-3) if isinstance(wanted, float) else wanted), step
    for table, expected in case.get("rows", {}).items():
        with sqlite3.connect(path) as raw:
            raw.row_factory = sqlite3.Row
            order = " ORDER BY 1, 2" if len(raw.execute(f"PRAGMA table_info({table})").fetchall()) > 1 else ""
            rows = [dict(row) for row in raw.execute(f"SELECT * FROM {table}{order}")]
        assert [{key: row[key] for key in wanted} for row, wanted in zip(rows, expected)] == expected and len(rows) == len(expected), table


def test_it_is_a_second_client() -> None:
    assert not re.search(r"^\s*(import|from) sagegrass", Path(second_client.__file__).read_text(encoding="utf-8"), re.M)


def test_the_text_and_the_library_make_the_same_file() -> None:
    def columns(statements) -> dict:
        with sqlite3.connect(":memory:") as conn:
            for statement in statements:
                conn.execute(statement)
            names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
            return {name: conn.execute(f"PRAGMA table_info({name})").fetchall() for name in names}

    ours = [f"CREATE TABLE {name} ({body})" for name, body in sagegrass.state.SCHEMA.items()]
    theirs = [statement for statement in second_client._schema().split(";") if statement.strip()]
    assert columns(theirs) == columns(ours)


def test_the_library_and_the_second_client_share_one_file() -> None:
    """Each sees the other's calls, and waits for them."""
    clock = [100.0]
    limiter = sagegrass.Limiter("red", "https://red.example", state=sagegrass.State(clock=lambda: clock[0]))
    with limiter.begin("browse") as ticket:
        assert ticket.next().code == "RD01"
        ticket.observe(status=200)
    clock[0] = 101.0
    with Client(sagegrass.state_path(), "second", 101.0) as other:
        other.limits(("red", "red.example"), spacing=5.0)
        answer = other.ask(("red", "red.example"), "second-1", "browse")
        # Its own longer spacing
        assert (answer["go"], answer["wait_seconds"]) == (False, pytest.approx(4.0))
    clock[0] = 105.0
    with Client(sagegrass.state_path(), "second", 105.0) as other:
        assert other.ask(("red", "red.example"), "second-1", "browse")["go"]
    clock[0] = 106.0
    step = limiter.begin("browse").next()
    assert (step.code, step.sessions) == ("RD03", 2) and step.wait_seconds == pytest.approx(4.0)
