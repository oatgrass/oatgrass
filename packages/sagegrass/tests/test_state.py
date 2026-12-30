"""The shared file of Sagegrass protocol v1.0: the language-neutral vectors, and what only this library can test."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

import sagegrass
from sagegrass import budget, identity, lists, state as st, turns

PACKAGE = Path(__file__).resolve().parents[1]
VECTORS = sorted((PACKAGE / "vectors" / "v1").glob("*.json"))


def _state(path: Path, now: float, step: dict) -> st.State:
    library = step.get("library")
    return st.State(
        path, session=step["client"], tool="TEST/1.0", library=tuple(library) if library else None,
        protocol=step.get("protocol", st.PROTOCOL), clock=lambda: now,
    )


def _do(path: Path, step: dict):
    state, what = _state(path, step["at"], step), step["do"]
    if what == "leave":
        return state.leave()
    with state.transaction() as (conn, now):
        try:
            return _decide(state, conn, now, step, what)
        except turns.Never as never:
            # An answer like any other: what it learned on the way is saved
            return {"never": never.reason}
        except ValueError as misuse:
            return {"never": str(misuse)}


def _decide(state: st.State, conn, now: float, step: dict, what: str):
    if what == "join":
        return state.join(conn, now)
    if what == "sql":
        for statement in step["sql"]:
            conn.execute(statement)
        return None
    if what == "agreed_protocol":
        return f"{st.PROTOCOL_MAJOR}.{state.agreed_minor(conn)}"
    if what in ("pause", "resume"):
        return state.set_paused(conn, now, what == "pause", step.get("name", st.EVERY_SERVICE), service=step.get("service"))
    if what == "is_paused":
        return state.is_paused(conn, step["service"], step.get("label"))
    if what == "report":
        state.join(conn, now)  # Limiter refreshes the session before saving a report.
        seen = budget.Observation(**step["info"]) if "info" in step else None
        if "cost" in step:
            conn.execute("UPDATE attempts SET cost = ? WHERE id = ?", (step["cost"], step["attempt"]))
        pause = turns.report(
            state, conn, now, step["attempt"], step["outcome"], seen=seen, date=step.get("date"), retry_after=step.get("retry_after"),
            scope=st.Scope(**step["scope"]) if "scope" in step else None,
        )
        return pytest.approx(pause, abs=1e-3) if "expect" in step else None
    if what == "costs_failed":
        return lists.failed(conn, now, step["attempt"], answered=step["answered"], login_refused=step.get("login_refused", False))
    scope = st.Scope(**step["scope"])
    if what == "sharing":
        shared = turns.set_sharing(state, conn, now, scope, step["total"], step["unseen"])
        return [shared.total, shared.unseen, shared.disagreement]
    if what == "reset":
        return list(turns.reset(conn, scope))
    if what == "store_costs":
        return lists.store(conn, now, scope.service, step["host"], step["costs"])
    if what in ("ask", "next"):
        if what == "next":
            answer = turns.next_step(state, conn, now, turns.Call(
                step["attempt"], step["list_attempt"], scope, step["host"], step["action"], head_start=step.get("head_start", 0)
            ))
        else:
            answer = turns.ask(
                state, conn, now, step["attempt"], scope, step["action"], cost=step.get("cost"), head_start=step.get("head_start", 0)
            )
        return {
            key: pytest.approx(want) if isinstance(want := step.get("expect", {}).get(key), float) and got is not None
            and got == pytest.approx(want, abs=1e-3) else got
            for key, got in asdict(answer).items() if key in step.get("expect", {})
        }
    if what == "limits":
        return state.declare_limits(conn, now, scope, st.Limits(**step["limits"]))
    if what == "common_limits":
        common = state.common_limits(conn, scope)
        return None if common is None else {
            **asdict(common), "windows": [list(w) for w in common.windows]
        }
    raise AssertionError(f"unknown step {what!r}")


@pytest.mark.parametrize("vector", VECTORS, ids=lambda p: p.stem)
def test_vector(vector: Path, tmp_path: Path) -> None:
    case, path = json.loads(vector.read_text(encoding="utf-8")), tmp_path / "v.sqlite3"
    if "start" in case:
        with _state(path, 0.0, {"client": "setup"}).transaction() as (conn, _now):
            conn.execute("DELETE FROM clock")
            for statement in case["start"]["sql"]:
                conn.execute(statement)
        with sqlite3.connect(path) as raw:
            if not any("INTO clock" in s for s in case["start"]["sql"]):
                raw.execute("DELETE FROM clock")
    for step in case["steps"]:
        if step.get("error") is True:
            with pytest.raises(sagegrass.SagegrassError):
                _do(path, step)
        elif "error" in step:
            assert _do(path, step)["never"].startswith(step["error"].replace("already_sent", "this attempt was already sent")), step
        else:
            got = _do(path, step)
            if "expect" in step:
                assert got == step["expect"], step
    for table, expected in case.get("rows", {}).items():
        with sqlite3.connect(path) as raw:
            raw.row_factory = sqlite3.Row
            rows = [dict(row) for row in raw.execute(f"SELECT * FROM {table} ORDER BY 1, 2" if table != "later" else "SELECT * FROM later")]
        assert len(rows) == len(expected), (table, rows)
        for row, wanted in zip(rows, expected):
            assert {key: row[key] for key in wanted} == wanted, table


def test_there_are_vectors() -> None:
    assert len(VECTORS) >= 11


def test_the_text_and_the_library_name_the_same_tables() -> None:
    """sagegrass-protocol-v1-definition.md is the authority. Every column there is in the file, and the other way round."""
    text = (PACKAGE / "src/sagegrass/docs/sagegrass-protocol-v1-definition.md").read_text(encoding="utf-8")
    described: dict[str, list[str]] = {}
    for section in re.split(r"^##+ ", text, flags=re.M)[1:]:
        name = re.match(r"`(\w+)`", section)
        if name:
            described[name[1]] = re.findall(r"^\| `(\w+)` \|", section, flags=re.M)
    with sqlite3.connect(":memory:") as conn:
        actual = {}
        for table, columns in st.SCHEMA.items():
            conn.execute(f"CREATE TABLE {table} ({columns})")
            actual[table] = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    assert described == actual


def test_the_path(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv(st.PATH_VARIABLE, raising=False)
    assert st.state_path().name == "sagegrass-v1.sqlite3"
    monkeypatch.setenv(st.PATH_VARIABLE, str(tmp_path / "mine.sqlite3"))
    assert st.state_path() == (tmp_path / "mine.sqlite3").resolve()


def test_on_windows_only_temp_counts(monkeypatch) -> None:
    monkeypatch.setattr(identity.platform, "system", lambda: "Windows")
    monkeypatch.setenv("TMPDIR", "/elsewhere")
    monkeypatch.setenv("TEMP", "/the-temp-folder")
    assert identity.temp_root() == Path("/the-temp-folder")


def test_on_windows_only_username_names_the_folder(monkeypatch) -> None:
    monkeypatch.delattr(identity.os, "getuid", raising=False)
    for other in ("LOGNAME", "USER", "LNAME"):
        monkeypatch.setenv(other, "root")
    monkeypatch.setenv("USERNAME", "José Smith")
    assert identity.user_key() == "Jos__Smith"
    monkeypatch.delenv("USERNAME")
    with pytest.raises(sagegrass.SagegrassError, match="USERNAME"):
        identity.user_key()


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX permissions")
def test_the_default_folder_is_private(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv(st.PATH_VARIABLE, raising=False)
    monkeypatch.setattr(st, "temp_root", lambda: tmp_path)
    folder = st.state_path().parent
    folder.mkdir(mode=0o755)
    st.State(clock=lambda: 1.0).leave()
    assert folder.stat().st_mode & 0o777 == 0o700
    (tmp_path / "elsewhere").mkdir()
    st.state_path().unlink()
    folder.rmdir()
    folder.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(sagegrass.SagegrassError):
        st.State(clock=lambda: 1.0).leave()


@pytest.mark.parametrize(
    "url, domain",
    [
        ("https://www.red.example/ajax.php", "red.example"),
        ("https://beta.red.example", "red.example"),
        ("http://box.my-net.ts.net:7001", "my-net.ts.net"),
        ("http://127.0.0.1:8080", "127.0.0.1"),
        ("http://192.168.0.1", "192.168.0.1"),
        ("http://[::1]:80/", "::1"),
        ("http://box", "box"),
    ],
)
def test_server_domain(url, domain) -> None:
    assert st.server_domain(url) == domain


def test_a_failed_decision_saves_nothing(tmp_path) -> None:
    state = st.State(tmp_path / "s.sqlite3", clock=lambda: 1.0)
    with pytest.raises(KeyError):
        with state.transaction() as (conn, now):
            state.set_paused(conn, now, True)
            raise KeyError("a bug in the caller")
    with state.transaction() as (conn, _now):
        assert not state.is_paused(conn, "red")


def test_a_file_that_is_not_a_database_is_refused_and_left_alone(tmp_path) -> None:
    path = tmp_path / "s.sqlite3"
    path.write_text("not a database, but somebody's notes " * 20, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(sagegrass.SagegrassError):
        st.State(path).leave()
    assert path.read_bytes() == before


def test_a_database_of_something_else_is_refused(tmp_path) -> None:
    path = tmp_path / "s.sqlite3"
    with sqlite3.connect(path) as raw:
        raw.execute("CREATE TABLE participants (id TEXT)")
    with pytest.raises(sagegrass.SagegrassError, match="not a Sagegrass protocol v1 file"):
        st.State(path).leave()


def test_a_file_deleted_while_in_use_is_made_again(tmp_path) -> None:
    state = st.State(tmp_path / "s.sqlite3", clock=lambda: 1.0)
    state.leave()
    state.path.unlink()
    with state.transaction() as (conn, now):
        state.join(conn, now)


def test_the_clock_is_not_the_date(monkeypatch) -> None:
    monkeypatch.setattr(st.time, "time", lambda: pytest.fail("the date was read"))
    first = st.boot_clock()
    assert st.boot_clock() >= first


def test_windows_uses_the_named_clock_on_every_python(monkeypatch) -> None:
    """Python 3.13 changed what time.monotonic() reads there."""
    import ctypes
    from types import SimpleNamespace

    ticks = lambda: 123456  # noqa: E731
    monkeypatch.setattr(st.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=SimpleNamespace(GetTickCount64=ticks)), raising=False)
    assert st.boot_clock() == 123.456


def test_many_processes_can_create_the_file_at_once(tmp_path) -> None:
    code = (
        "import sys; from sagegrass.state import State, Scope, Limits\n"
        "s = State(sys.argv[1])\n"
        "for _ in range(20):\n"
        "    with s.transaction() as (c, now):\n"
        "        s.declare_limits(c, now, Scope('red', 'red.example'), Limits(2.0, 10, 10.0))\n"
        "        c.execute(\"INSERT INTO meta (key, value) VALUES ('n', '1') ON CONFLICT (key) DO UPDATE SET value = value + 1\")\n"
    )
    path = tmp_path / "s.sqlite3"
    runs = [subprocess.Popen([sys.executable, "-c", code, str(path)], stderr=subprocess.PIPE, text=True) for _ in range(6)]
    assert [(run.communicate()[1], run.returncode) for run in runs] == [("", 0)] * 6
    with sqlite3.connect(path) as raw:
        assert raw.execute("SELECT count(DISTINCT id) FROM sessions").fetchone()[0] == 6
        assert int(raw.execute("SELECT value FROM meta WHERE key = 'n'").fetchone()[0]) == 120


def test_the_text_and_the_library_give_the_same_limits() -> None:
    text = (PACKAGE / "src/sagegrass/docs/sagegrass-protocol-v1-definition.md").read_text(encoding="utf-8")
    rows = [[cell.strip() for cell in line.split("|")[1:-1]] for line in text.split("## Known services")[1].split("## ")[0].splitlines()
            if line.startswith("| `")]
    described = {
        row[0].strip("`"): (float(row[1]), row[2], row[3] == "yes", row[4] == "yes") for row in rows
    }
    assert described == {
        name: (p.min_interval, f"{p.default_rule.requests} in {p.default_rule.seconds:.0f}", p.charged, p.slows_down)
        for name, p in sagegrass.profiles.PROFILES.items()
    }
