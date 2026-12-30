"""A second client of Sagegrass protocol v1.0, written from ``sagegrass-protocol-v1-definition.md`` and not from the Sagegrass library.

It exists to test the text: if this passes the vectors, the text says enough. It has no error wording, no
notices and no waiting loop, so use the library instead for real calls. It imports nothing from ``sagegrass``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

SPEC = Path(__file__).resolve().parents[1] / "src/sagegrass/docs/sagegrass-protocol-v1-definition.md"
KNOWN_MINOR = 0


class Refused(Exception):
    """The file can't be used, so nothing may be sent."""


class Never(Exception):
    """This call may never be sent."""


def _schema() -> str:
    return re.search(r"```sql\n(.*?)```", SPEC.read_text(encoding="utf-8"), re.S)[1]


def _tables(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


class Client:
    """One session, at one moment. ``with Client(...) as c`` is one transaction."""

    def __init__(self, path, session: str, now: float, protocol: str = "1.0", library=("second-client", "1")) -> None:
        self.path, self.session, self.now, self.protocol, self.library = path, session, now, protocol, library

    # ---- the file, the clock and the sessions

    def __enter__(self) -> "Client":
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._open()
        except BaseException:
            self.db.rollback()
            self.db.close()
            raise
        return self

    def __exit__(self, kind, _exc, _trace) -> None:
        if kind in (None, Never):  # "never" is an answer: what was learned on the way is kept
            self.run("INSERT INTO clock (id, written) VALUES (1, ?) ON CONFLICT (id) DO UPDATE SET written = excluded.written", self.now)
            self.db.commit()
        else:
            self.db.rollback()
        self.db.close()

    def run(self, sql: str, *values):
        return self.db.execute(sql, values)

    def one(self, sql: str, *values):
        return self.db.execute(sql, values).fetchone()

    def _open(self) -> None:
        wanted = set(re.findall(r"CREATE TABLE (\w+)", _schema()))
        if not _tables(self.db):
            for statement in _schema().split(";"):
                if statement.strip():
                    self.run(statement)
            self.run("INSERT INTO meta (key, value) VALUES ('api_id', 'sagegrass/v1')")
        if not wanted <= _tables(self.db):
            raise Refused("a table is missing")
        api = self.one("SELECT value FROM meta WHERE key = 'api_id'")
        if api is None or api["value"] != "sagegrass/v1":
            raise Refused("another protocol")
        written = self.one("SELECT written FROM clock")
        if written is not None and written["written"] > self.now + 5:
            self._after_restart(written["written"])
        self.run("DELETE FROM limits WHERE session IN (SELECT id FROM sessions WHERE seen < ?)", self.now - 1800)
        self.run("DELETE FROM attempts WHERE sent IS NULL AND session IN (SELECT id FROM sessions WHERE seen < ?)", self.now - 1800)
        self.run("DELETE FROM sessions WHERE seen < ?", self.now - 1800)

    def _after_restart(self, written: float) -> None:
        owed: dict[tuple[str, str], float] = {}
        for table, column in (("attempts", "counts_until"), ("services", "pause_until"), ("budgets", "window_ends")):
            for row in self.run(f"SELECT service, domain, max({column}) AS until FROM {table} GROUP BY service, domain"):
                key = (row["service"], row["domain"])
                owed[key] = max(owed.get(key, 0.0), (row["until"] or 0.0) - written)
        for table in set(re.findall(r"CREATE TABLE (\w+)", _schema())) - {"meta", "clock", "cost_lists"}:
            self.run(f"DELETE FROM {table}")
        self.run("UPDATE cost_lists SET expires = NULL, fetch_attempt = NULL, fetch_until = NULL, failures = 0, ask_after = NULL, missing_after = NULL")
        for (service, domain), seconds in owed.items():
            if seconds > 0:
                self.run("INSERT INTO services (service, domain, pause_until, pause_reason) VALUES (?, ?, ?, 'restart')", service, domain, self.now + seconds)

    def join(self) -> None:
        self.run(
            "INSERT INTO sessions (id, tool, library, library_version, protocol, started, seen) VALUES (?, 'second', ?, ?, ?, ?, ?)"
            " ON CONFLICT (id) DO UPDATE SET seen = excluded.seen", self.session, *self.library, self.protocol, self.now, self.now)

    def _still_used(self, session: str) -> None:
        self.run("UPDATE sharing SET last_live = ? WHERE EXISTS (SELECT 1 FROM limits WHERE session = ? AND service = sharing.service AND domain = sharing.domain)",
                 self.now, session)

    def leave(self) -> None:
        self._still_used(self.session)
        self.run("DELETE FROM limits WHERE session = ?", self.session)
        self.run("DELETE FROM attempts WHERE session = ? AND sent IS NULL", self.session)
        self.run("DELETE FROM sessions WHERE id = ?", self.session)

    def agreed_protocol(self) -> str:
        minors = []
        for row in self.run("SELECT protocol FROM sessions"):
            match = re.fullmatch(r"1\.(\d+)", row["protocol"])
            if match is None:
                raise Refused("a running session follows another protocol")
            minors.append(int(match[1]))
        return f"1.{min(minors, default=KNOWN_MINOR)}"

    # ---- limits and the user's settings

    def limits(self, at, spacing, requests=None, seconds=None, charged=False, slows_down=False) -> None:
        self.join()
        if self.sharing(at)[0] == 1:  # none, or it has run out
            self.run("DELETE FROM sharing WHERE service = ? AND domain = ?", *at)
        self.run(
            "INSERT INTO limits (session, service, domain, label, profile_version, spacing) VALUES (?, ?, ?, ?, '1', 0) ON CONFLICT DO NOTHING",
            self.session, *at, at[0])
        self.run(
            "UPDATE limits SET spacing = ?, requests = ?, seconds = ?, charged = ?, slows_down = ?"
            " WHERE session = ? AND service = ? AND domain = ?",
            spacing, requests, seconds, int(charged), int(slows_down), self.session, *at)
        self._still_used(self.session)

    def common_limits(self, at):
        rows = self.run("SELECT * FROM limits WHERE service = ? AND domain = ?", *at).fetchall()
        if not rows:
            return None
        charged = any(row["charged"] for row in rows)
        return {
            "spacing": max(row["spacing"] for row in rows),
            "windows": [list(window) for window in sorted({(row["requests"], row["seconds"]) for row in rows if row["requests"] is not None})],
            "charged": charged,
            "slows_down": any(row["slows_down"] for row in rows),
        }

    def set_paused(self, paused: bool, name: str = "*", service: str | None = None) -> bool:
        entries = {row["name"]: row["paused"] for row in self.run("SELECT name, paused FROM pauses")}
        if name == "*":
            changed = entries != ({"*": 1} if paused else {})
            self.run("DELETE FROM pauses")
        elif self.is_paused(service or name, name) == paused:
            return False
        else:
            changed = True
            self.run("DELETE FROM pauses WHERE name = ?", name)
        if paused or self.is_paused(service or name, name):
            self.run("INSERT INTO pauses (name, paused) VALUES (?, ?)", name, int(paused))
        if not self.one("SELECT 1 FROM pauses WHERE paused"):
            self.run("DELETE FROM pauses")
        if changed and not paused:
            self.run("UPDATE services SET quiet_since = max(quiet_since, ?) WHERE quiet_since IS NOT NULL", self.now)
        return changed

    def is_paused(self, service: str, label: str | None = None) -> bool:
        entries = {row["name"]: row["paused"] for row in self.run("SELECT name, paused FROM pauses")}
        return bool(next((entries[name] for name in (label or service, service, "*") if name in entries), 0))

    def sharing(self, at):
        """T and N, or 1 and 0."""
        row = self.one("SELECT * FROM sharing WHERE service = ? AND domain = ?", *at)
        live = self.one("SELECT 1 FROM limits WHERE service = ? AND domain = ?", *at)
        if row is None or (live is None and row["last_live"] < self.now - 60):
            return 1, 0, 0
        return row["total_tools"], row["unseen_tools"], row["disagreement"]

    def set_sharing(self, at, total: int, unseen: int) -> list:
        row, disagree = self.one("SELECT * FROM sharing WHERE service = ? AND domain = ?", *at), 0
        if row and row["set_by"] != self.session and self.now - row["set_at"] < 5 and (row["total_tools"], row["unseen_tools"]) != (total, unseen):
            disagree = 1
            if row["unseen_tools"] * total > unseen * row["total_tools"]:
                total, unseen = row["total_tools"], row["unseen_tools"]
        self.run(
            "INSERT INTO sharing (service, domain, total_tools, unseen_tools, set_by, set_at, last_live, disagreement) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT DO UPDATE SET total_tools = excluded.total_tools, unseen_tools = excluded.unseen_tools, set_by = excluded.set_by,"
            " set_at = excluded.set_at, last_live = excluded.last_live, disagreement = excluded.disagreement",
            *at, total, unseen, self.session, self.now, self.now, disagree)
        return [total, unseen, bool(disagree)]

    def reset(self, at) -> list:
        service = self._service(at)
        shared = self.run("DELETE FROM sharing WHERE service = ? AND domain = ?", *at).rowcount > 0
        self._set("services", at, refusals=0, last_burst=None, quiet_since=None, quiet_needed=None, burst=service["burst"] + 1)
        return [shared, service["refusals"] > 0]

    # ---- permission to send

    def _service(self, at) -> dict:
        row = self.one("SELECT * FROM services WHERE service = ? AND domain = ?", *at)
        return dict(row) if row else {**dict.fromkeys(("pause_until", "pause_reason", "last_burst", "quiet_since", "quiet_needed",
                                                       "trial_attempt", "trial_until")), "burst": 0, "refusals": 0}

    def _set(self, table: str, at, **values) -> None:
        key = "host" if table == "cost_lists" else "domain"
        self.run(f"INSERT INTO {table} (service, {key}) VALUES (?, ?) ON CONFLICT DO NOTHING", *at)
        names = ", ".join(f"{name} = ?" for name in values)
        self.run(f"UPDATE {table} SET {names} WHERE service = ? AND {key} = ?", *values.values(), *at)

    def _housekeeping(self) -> None:
        self.join()
        self.agreed_protocol()
        self.run("DELETE FROM attempts WHERE coalesce(sent, asked) < ? AND coalesce(counts_until, 0) <= ?", self.now - 600, self.now)
        silent = self.run("SELECT * FROM attempts WHERE sent <= ? AND outcome IS NULL", self.now - 60).fetchall()
        for row in silent:
            self.run("UPDATE attempts SET outcome = 'no_reply' WHERE id = ?", row["id"])
            self.run("UPDATE sessions SET unreported = unreported + 1 WHERE id = ?", row["session"])
            self.run("UPDATE budgets SET first_attempt = NULL, first_until = NULL WHERE first_attempt = ?", row["id"])
            self.costs_failed(row["id"], False)
            scope = (row["service"], row["domain"])
            if self._service(scope)["trial_attempt"] == row["id"]:
                self._set("services", scope, trial_attempt=None, trial_until=self.now)
            self._pause(scope, max(self._no_reply_pause(scope), self._pause_window(scope) + 1), "no_reply")

    def _held(self, at, *attempts: str):
        """A pause made by hand, or the service's own."""
        if self.is_paused(at[0]):
            for attempt in attempts:  # passed over, and keeps its place
                self.run("UPDATE attempts SET asked = ? WHERE id = ? AND sent IS NULL", self.now - 5, attempt)
            return _wait(None, "manual")
        service = self._service(at)
        if (service["pause_until"] or 0) > self.now:
            return _wait(service["pause_until"] - self.now, "refusal" if service["pause_reason"] == "refusal" else "limit")
        return None

    def ask(self, at, attempt: str, action: str, cost: int | None = None, head_start: float = 0, arrived: float | None = None) -> dict:
        self._housekeeping()
        if self.one("SELECT 1 FROM attempts WHERE id = ? AND sent IS NOT NULL", attempt):
            raise Never("already_sent")
        limits = self.common_limits(at)
        self.run(  # 1
            "INSERT INTO attempts (id, session, service, domain, action, arrived, head_start, asked, cost) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (id) DO UPDATE SET asked = excluded.asked, cost = excluded.cost",
            attempt, self.session, *at, action, self.now if arrived is None else arrived, min(max(head_start, 0), 60), self.now, cost)
        if held := self._held(at, attempt):  # 2 and 3
            return held
        service = self._service(at)
        trial = service["trial_until"]
        if trial is not None and service["trial_attempt"] is not None and trial > self.now:  # 4
            return _wait(trial - self.now, "trial", other=True)
        total, unseen, _ = self.sharing(at)
        self.run("UPDATE sharing SET last_live = ? WHERE service = ? AND domain = ?", self.now, *at)
        budget = Budget(self, at, total, unseen) if limits["charged"] else None
        if budget and budget.exact and cost is not None and cost > budget.capacity:  # 5
            raise Never("costs_too_much")

        ids = self._line(at, budget)  # 6
        if attempt not in ids:
            return {**budget.wait(cost), "cost": cost}

        step = min(service["refusals"], 3)  # the smaller of the two shares applies
        share_above, share_below = min((total - unseen, total), (1, 1 + step), key=lambda s: s[0] / s[1])
        slower = share_below / share_above
        spacing = limits["spacing"] * slower
        last = self.one("SELECT max(sent) AS at FROM attempts WHERE service = ? AND domain = ?", *at)["at"]
        opens = self.now if last is None else last + spacing  # 7
        for requests, seconds in limits["windows"]:
            room = max(1, requests * share_above // share_below)
            calls = self.run("SELECT sent, reported, outcome FROM attempts WHERE service = ? AND domain = ? AND sent IS NOT NULL", *at).fetchall()
            leaves = sorted((self.now if call["outcome"] is None else call["reported"] or call["sent"]) + seconds for call in calls)
            if len(leaves) >= room:
                opens = max(opens, leaves[-room])
        ahead = ids.index(attempt)
        if ahead or opens > self.now + 1e-9:
            return {**_wait(max(0.0, opens - self.now) + ahead * spacing, "limit"), "cost": cost, "balance": budget.balance if budget else None}
        if budget and not budget.allows(cost):
            return {**budget.wait(cost), "cost": cost}

        # 8
        longest = max([60, spacing, 0 if budget is None else budget.length + 2 if budget.length else 62, *(seconds for _requests, seconds in limits["windows"])])
        self.run("UPDATE attempts SET sent = ?, counts_until = ?, burst = ? WHERE id = ?", self.now, self.now + longest, service["burst"], attempt)
        if trial is not None:
            self._set("services", at, trial_attempt=attempt, trial_until=self.now + 60)
        return {"go": True, "balance": budget.spend(attempt, cost) if budget else None, "cost": cost}

    def _line(self, at, budget) -> list[str]:
        everything = self.run("SELECT *, min(max(head_start, 0), 60) AS head FROM attempts WHERE service = ? AND domain = ?", *at).fetchall()

        def place(row) -> tuple:
            return row["arrived"] - row["head"], row["id"]

        turns = []
        for session in {row["session"] for row in everything}:
            own = sorted((row for row in everything if row["session"] == session), key=place)
            waiting = [row for row in own if row["sent"] is None and row["asked"] > self.now - 5]
            if budget:
                waiting = [row for row in waiting if budget.allows(row["cost"]) or budget.keeps_its_place(row["cost"])]
            for number, row in enumerate(waiting):
                ahead = [other["sent"] for other in own if other["sent"] is not None and place(other) < place(row)]
                turns.append((number, max([row["arrived"], *ahead]) - row["head"], row["id"]))
        return [attempt for _number, _turn, attempt in sorted(turns)]

    def next(self, at, host: str, action: str, attempt: str, list_attempt: str, head_start: float = 0) -> dict:
        self._housekeeping()
        if self.one("SELECT unreported FROM sessions WHERE id = ?", self.session)["unreported"] >= 3:
            raise Never("unreported")
        self.run(  # its place is kept, and it is passed over until it can stand in line
            "INSERT INTO attempts (id, session, service, domain, action, arrived, head_start, asked) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (id) DO UPDATE SET asked = excluded.asked", attempt, self.session, *at, action, self.now, min(max(head_start, 0), 60), self.now - 5)
        held = self._held(at, attempt, list_attempt)
        if held and held["reason"] == "manual":
            return held
        if not self.common_limits(at)["charged"]:
            return {**self.ask(at, attempt, action, None, head_start), "what": "call"}
        found, value = self._price(at[0], host, action, list_attempt)
        if found == "doubt":
            total, unseen, _ = self.sharing(at)
            budget = Budget(self, at, total, unseen)
            if budget.capacity is None or value <= budget.capacity - budget.reserve:
                value = None
            found = "price"
        if held and found != "price":
            return held
        if found == "get":
            arrived = self.one("SELECT arrived FROM attempts WHERE id = ?", attempt)["arrived"]
            answer = self.ask(at, list_attempt, "cost list", value, head_start, arrived)
            if answer["go"]:
                self._set("cost_lists", (at[0], host), fetch_attempt=list_attempt, fetch_until=self.now + 60)
            return {**answer, "what": "list"}
        self.run("DELETE FROM attempts WHERE id = ? AND sent IS NULL", list_attempt)
        if found == "wait":
            return _wait(value, "costs", other=True)
        if found != "price":
            raise Never(found)
        return {**self.ask(at, attempt, action, value, head_start), "what": "call"}

    # ---- the cost list

    def _price(self, service: str, host: str, action: str, list_attempt: str):
        self.run("INSERT INTO cost_lists (service, host) VALUES (?, ?) ON CONFLICT DO NOTHING", service, host)
        row = self.one("SELECT * FROM cost_lists WHERE service = ? AND host = ?", service, host)
        costs = json.loads(row["costs"]) if row["costs"] else None
        fetching = row["fetch_until"] is not None and row["fetch_until"] > self.now and row["fetch_attempt"] != list_attempt
        resting = (row["ask_after"] or 0) > self.now
        good = costs is not None and (row["expires"] or 0) > self.now
        if costs is not None and (good or resting):
            if action in costs:
                return "doubt" if row["expires"] is None else "price", costs[action]
            if resting or (row["missing_after"] or 0) > self.now:
                return "not_listed", None
        elif resting:
            return ("no_cost_list", None) if row["failures"] >= 3 else ("wait", row["ask_after"] - self.now)
        if fetching:
            return "wait", row["fetch_until"] - self.now
        return "get", (costs or {}).get("endpoint")

    def store_costs(self, service: str, host: str, costs: dict) -> None:
        self.run("INSERT INTO cost_lists (service, host) VALUES (?, ?) ON CONFLICT DO NOTHING", service, host)
        before = self.one("SELECT * FROM cost_lists WHERE service = ? AND host = ?", service, host)
        because_unlisted = before["fetch_attempt"] is not None and (before["expires"] or 0) > self.now
        missing = max(before["missing_after"] or 0, self.now + (3600 if because_unlisted else 60))
        self._set("cost_lists", (service, host), costs=json.dumps(costs, sort_keys=True), expires=self.now + 3600, fetch_attempt=None,
                  fetch_until=None, failures=0, ask_after=None, missing_after=missing)

    def costs_failed(self, attempt: str, answered: bool, login_refused: bool = False) -> None:
        row = self.one("SELECT * FROM cost_lists WHERE fetch_attempt = ?", attempt)
        if row is None:
            return
        if login_refused:
            self._set("cost_lists", (row["service"], row["host"]), fetch_attempt=None, fetch_until=None)
            return
        failures = row["failures"] + (1 if answered else 0)
        self._set("cost_lists", (row["service"], row["host"]), fetch_attempt=None, fetch_until=None, failures=failures,
                  ask_after=self.now + (600 if answered and failures >= 3 else 5))

    # ---- results

    def _window_length(self, at) -> float:
        row = self.one("SELECT window_length FROM budgets WHERE service = ? AND domain = ?", *at)
        return 60.0 if row is None or row["window_length"] is None else row["window_length"]

    def _pause_window(self, at) -> float:
        limits = self.common_limits(at)
        if limits is None or limits["charged"]:
            return self._window_length(at)
        return max((seconds for _, seconds in limits["windows"]), default=10.0)

    def _no_reply_pause(self, at) -> float:
        limits = self.common_limits(at)
        if limits is None or limits["charged"]:
            row = self.one("SELECT window_ends FROM budgets WHERE service = ? AND domain = ?", *at)
            if row and row["window_ends"] is not None and row["window_ends"] > self.now:
                return row["window_ends"] - self.now + 1
        return self._pause_window(at) + 1

    def _pause(self, at, seconds: float, reason: str) -> None:
        service, end = self._service(at), self.now + min(seconds, 86400)
        if end > (service["pause_until"] or 0):
            self._set("services", at, pause_until=end, pause_reason=reason)
            if service["quiet_since"] is not None:
                self._set("services", at, quiet_since=max(service["quiet_since"], end))

    def report(self, attempt: str, outcome: str, retry_after=None, info=None, date=None, cost=None, scope=None) -> float | None:
        self.join()
        self.run("UPDATE sessions SET unreported = 0 WHERE id = ?", self.session)
        row = self.one("SELECT * FROM attempts WHERE id = ? AND sent IS NOT NULL", attempt)
        if row is None:
            if outcome != "refused" or scope is None:
                return 0.0
            limits = self.common_limits(scope)
            if limits is None or limits["charged"]:
                self.run("UPDATE cost_lists SET expires = NULL WHERE service = ?", scope[0])
            self._pause(scope, (retry_after if retry_after and retry_after > 0 else self._pause_window(scope)) + 1, "refusal")
            return max(0.0, (self._service(scope)["pause_until"] or 0) - self.now)
        at = (row["service"], row["domain"])
        limits = self.common_limits(at)
        charged = limits is None or limits["charged"]
        if cost is not None:
            self.run("UPDATE attempts SET cost = ? WHERE id = ?", cost, attempt)
        first = row["reported"] is None
        # The request window uses the first report. Every report can extend retention for a restart.
        # The latest report holds, but one that says less about the charge never replaces one that said more
        before, shows_little = row["outcome"], bool(limits and charged and (not info or info.get("total") == 0))
        if outcome == "refused" or (outcome == "accepted" and before in ("refused", "refused_no_figures")):
            ended = "refused_no_figures" if shows_little and before not in ("accepted", "refused") else "refused"
        elif outcome == "accepted" and shows_little:
            ended = "not_counted" if info else "no_figures"
            if before == "accepted" or (not info and before == "not_counted"):
                ended = before
        else:
            ended = outcome
        window = self._window_length(at) + 2 if charged else self._pause_window(at)
        self.run("UPDATE attempts SET reported = coalesce(reported, ?), outcome = ?, counts_until = max(counts_until, ?) WHERE id = ?",
                 self.now, ended, self.now + window, attempt)
        if charged:
            if info:
                Budget(self, at, *self.sharing(at)[:2]).learn(self.one("SELECT * FROM attempts WHERE id = ?", attempt), outcome, info, date)
            self.run("UPDATE budgets SET first_attempt = NULL, first_until = NULL WHERE first_attempt = ?", attempt)
        service = self._service(at)
        trial = service["trial_attempt"] == attempt
        if outcome == "refused":
            if charged:
                self.run("UPDATE cost_lists SET expires = NULL WHERE service = ?", at[0])
            longest = self._pause_window(at)
            seconds = (retry_after if retry_after and retry_after > 0 else longest) + 1
            if limits and limits["slows_down"] and row["burst"] == service["burst"]:
                refusals = service["refusals"] + 1
                again = service["last_burst"] is not None and self.now - service["last_burst"] < 3600
                if refusals > 3:
                    seconds = max(seconds, 60.0 * (1, 2, 4, 8, 15)[min(refusals - 4, 4)])
                self._set("services", at, burst=service["burst"] + 1, refusals=refusals, last_burst=self.now, quiet_since=max(self.now, service["pause_until"] or 0),
                          quiet_needed=3600.0 if again else 300.0, trial_attempt=None, trial_until=self.now if refusals > 3 else None)
            self._pause(at, seconds, "refusal")
        elif outcome == "no_reply":
            if first:
                self._pause(at, self._no_reply_pause(at), "no_reply")
            if trial:
                self._set("services", at, trial_attempt=None, trial_until=self.now)
        elif outcome == "not_sent" and trial:
            self._set("services", at, trial_attempt=None, trial_until=self.now)
        elif outcome == "accepted" and trial and self.now < service["trial_until"]:
            self._set("services", at, trial_attempt=None, trial_until=None, refusals=min(service["refusals"], 3), quiet_since=self.now)
        elif outcome == "accepted" and first and service["refusals"] and service["trial_until"] is None and row["burst"] == service["burst"]:
            if self.now - service["quiet_since"] >= service["quiet_needed"]:
                self._set("services", at, refusals=service["refusals"] - 1, quiet_since=self.now)
        return max(0.0, (self._service(at)["pause_until"] or 0) - self.now)


def _wait(seconds: float | None, reason: str, other: bool = False) -> dict:
    again = 0.5 if other else 2.0 if seconds is None else min(2.0, max(0.05, seconds))
    return {"go": False, "wait_seconds": seconds, "ask_again_seconds": again, "reason": reason}


class Budget:
    """The balance as a decision sees it, by "The budget"."""

    def __init__(self, client: Client, at, total: int, unseen: int) -> None:
        self.client, self.at = client, at
        client.run("INSERT INTO budgets (service, domain) VALUES (?, ?) ON CONFLICT DO NOTHING", *at)
        self.row = client.one("SELECT * FROM budgets WHERE service = ? AND domain = ?", *at)
        self.length = self.row["window_length"]
        coming = self._on_their_way()
        self.alone = not coming
        self.capacity, self.exact = self.row["capacity"], bool(self.row["capacity_exact"])
        self.reserve = (self.capacity or 0) * unseen // total
        self.over_at = self._over_at()
        over = self.over_at is None or client.now >= self.over_at
        self.fresh = over
        self.balance = self.row["balance"]
        if over and self.balance is not None:
            self.balance = None if self.capacity is None or self.length is None else self.capacity - sum(row["cost"] or 0 for row in coming)
        self.known = self.balance is not None
        self.first_out = (self.row["first_until"] or 0) > client.now
        self.costly_after = self.row["costly_after"] or 0

    def _over_at(self) -> float | None:
        ends = self.row["window_ends"]
        if ends is None or self.length is None:
            return None if ends is None else ends + 1
        late = [ends + 1]
        for row in self.client.run("SELECT sent, reported, outcome FROM attempts WHERE service = ? AND domain = ? AND outcome IS NOT NULL AND sent IS NOT NULL", *self.at):
            began_it = abs(row["sent"] - (ends - self.length)) < 0.001
            if began_it and row["outcome"] not in ("accepted", "refused", "not_sent", "not_counted"):
                late.append((row["sent"] if row["reported"] is None else row["reported"]) + self.length + 2)
        return max(late)

    def _still_counts(self) -> float:
        """After a report without figures."""
        return 62 if self.length is None else self.length + 1

    def _another_may_have_begun_it(self, attempt) -> bool:
        others = self.client.run(
            "SELECT outcome, coalesce(reported, sent) AS seen FROM attempts WHERE service = ? AND domain = ? AND sent IS NOT NULL AND id != ?", *self.at, attempt["id"])
        since = attempt["sent"] - self._still_counts()
        return any(row["outcome"] is None or (row["outcome"] not in ("accepted", "refused", "not_sent") and row["seen"] > since) for row in others)

    def _on_their_way(self, but: str = "") -> list:
        return self.client.run(
            "SELECT cost, coalesce(reported, sent) AS seen, outcome FROM attempts WHERE service = ? AND domain = ? AND sent IS NOT NULL AND id != ?"
            " AND (outcome IS NULL OR outcome NOT IN ('accepted', 'refused', 'not_sent', 'not_counted') AND coalesce(reported, sent) > ?)",
            *self.at, but, self.client.now - self._still_counts()).fetchall()

    def _shows_the_capacity(self, cost) -> bool:
        return cost is None or (self.capacity is not None and not self.exact and cost > self.capacity)

    def _is_costly(self, cost) -> bool:
        return self.reserve > 0 and cost > self.capacity - self.reserve

    def allows(self, cost) -> bool:
        if self.first_out:
            return False
        if not self.known:
            return self.alone
        if self._shows_the_capacity(cost):
            return self.fresh and self.alone
        if self._is_costly(cost):
            return self.fresh and self.balance >= cost and self.client.now >= self.costly_after
        return self.balance - cost >= self.reserve

    def keeps_its_place(self, cost) -> bool:
        """The call would qualify once the outstanding charges clear."""
        if self.alone or not self.fresh or self.first_out or not self.known:
            return False
        if self._shows_the_capacity(cost):
            return True
        if self._is_costly(cost):
            return self.client.now >= self.costly_after and self.capacity >= cost
        return self.capacity - cost >= self.reserve

    def wait(self, cost) -> dict:
        now, balance = self.client.now, {"balance": self.balance}
        if self.first_out:
            return {**_wait(self.row["first_until"] - now, "budget", other=True), **balance}
        if self.fresh and (coming := self._on_their_way()):
            if any(row["outcome"] is None for row in coming):
                return {**_wait(60.0, "budget", other=True), **balance}
            return {**_wait(max(row["seen"] for row in coming) + self._still_counts() - now, "budget"), **balance}
        ends = now if self.fresh else self.over_at
        if self.known and cost is not None and self._is_costly(cost):
            ends = max(ends, self.costly_after)
        return {**_wait(max(0.0, ends - now), "budget"), **balance}

    def spend(self, attempt: str, cost):
        now, values = self.client.now, {}
        ends = now + (self.length or 0) if self.fresh else self.row["window_ends"]
        if self.known and cost is not None and self._is_costly(cost):
            values["costly_after"] = ends + (self.length or 0)
        if not self.known or self._shows_the_capacity(cost):
            self.balance = ends = None
            values.update(first_attempt=attempt, first_until=now + 30)
        else:
            self.balance -= cost
            values.update(first_attempt=None, first_until=None)
        self.client._set("budgets", self.at, balance=self.balance, window_ends=ends, **values)
        return self.balance

    def learn(self, attempt, outcome: str, info: dict, date) -> None:
        now, row, values = self.client.now, self.row, {"observed": self.client.now}
        balance, ttl, cost = info["balance"], info["ttl"], attempt["cost"]
        if info.get("total") == 0:
            return
        ends, another = row["window_ends"], self._another_may_have_begun_it(attempt)
        new = ends is not None and attempt["sent"] + ttl - 1 > ends + 2
        latest = self.client.one("SELECT max(sent) AS sent FROM attempts WHERE service = ? AND domain = ?", *self.at)["sent"]
        if outcome != "refused" and cost is not None and balance + cost > 0 and attempt["sent"] == latest:
            # 1
            higher = balance + cost > (self.capacity or 0)
            sent_before = ends is not None and self.length is not None and attempt["sent"] < ends - self.length - 0.001
            if self.capacity is not None and (sent_before or ((new or another) and higher)):
                # Its cost and the balance may be from two windows, or the balance may hold what was left of the last one
                pass
            elif info.get("total") == 1:
                values.update(capacity=balance + cost, capacity_exact=1)
            elif not self.exact and higher:
                values.update(capacity=balance + cost)
        before, longest = self.length, ttl + now - attempt["sent"]  # 6
        if info.get("total") == 1 and (before is None or before > longest + 1) and not another:
            self.length = longest
        elif before is not None:
            self.length = max(before, ttl)
        values["window_length"] = self.length
        others = sum(r["cost"] or 0 for r in self._on_their_way(but=attempt["id"]))
        if new and self.length is not None and now + ttl - self.length < ends - 2:
            # 3, another account's
            values.update(balance=min(balance, row["balance"]), window_ends=max(ends, now + ttl))
        elif row["balance"] is None or ends is None or new:  # 2 and 3
            values.update(balance=balance - others, window_ends=now + ttl)
        elif before is None or now + ttl > ends - before + 2:  # 5; 4 is an old window
            held = min(balance, row["balance"])
            shorter = before is not None and self.length < before
            values.update(balance=held, window_ends=now + ttl if shorter else max(ends, now + ttl))
        values["window_id"] = None if date is None else round(date + ttl)
        self.client._set("budgets", self.at, **values)
