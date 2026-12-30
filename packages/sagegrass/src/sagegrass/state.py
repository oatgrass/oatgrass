"""The shared file of Sagegrass protocol v1.0: where it is, what is in it, who has it open.

``sagegrass-protocol-v1-definition.md`` is the contract; this module implements its "file" half. The rules that decide
who may send a call come on top of it. Nothing here sleeps, prints or touches the network.
"""

from __future__ import annotations

import ipaddress
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .codes import unusable
from .identity import canonical_host, check_private_folder, client_id, session_id, temp_root, user_key

# The one place that holds the protocol's name.
PROTOCOL_NAME = "sagegrass"
PROTOCOL_MAJOR, PROTOCOL_MINOR = 1, 0
PROTOCOL = f"{PROTOCOL_MAJOR}.{PROTOCOL_MINOR}"
API_ID = f"{PROTOCOL_NAME}/v{PROTOCOL_MAJOR}"
FILENAME = f"{PROTOCOL_NAME}-v{PROTOCOL_MAJOR}.sqlite3"
PATH_VARIABLE = f"{PROTOCOL_NAME.upper()}_PATH"
LIBRARY_NAME = "sagegrass"

LOCK_TIMEOUT_SECONDS = 30.0
# A session that has not used the file for this long is taken for dead.
SESSION_STALE_SECONDS = 1800.0
# The newest time in the file can only be ahead of the clock if the computer restarted.
RESTART_TOLERANCE_SECONDS = 5.0
MAX_HEAD_START_SECONDS = 60.0
# A sharing setting outlives the last session that uses the service by this long.
SHARING_GRACE_SECONDS = 60.0
EVERY_SERVICE = "*"

# Columns are always named in full when read or written, so that a later v1.x can add some.
_SCOPE = "service TEXT NOT NULL, domain TEXT NOT NULL"
SCHEMA: dict[str, str] = {
    "meta": "key TEXT PRIMARY KEY, value TEXT NOT NULL",
    "clock": "id INTEGER PRIMARY KEY CHECK (id = 1), written REAL NOT NULL",
    "sessions": """
        id TEXT PRIMARY KEY, tool TEXT NOT NULL, tool_version TEXT, library TEXT NOT NULL,
        library_version TEXT NOT NULL, protocol TEXT NOT NULL, pid INTEGER,
        started REAL NOT NULL, seen REAL NOT NULL, unreported INTEGER NOT NULL DEFAULT 0""",
    "limits": f"""
        session TEXT NOT NULL, {_SCOPE}, label TEXT NOT NULL, profile_version TEXT NOT NULL,
        spacing REAL NOT NULL, requests INTEGER, seconds REAL, charged INTEGER NOT NULL DEFAULT 0,
        slows_down INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (session, service, domain)""",
    "attempts": f"""
        id TEXT PRIMARY KEY, session TEXT NOT NULL, {_SCOPE}, action TEXT NOT NULL,
        arrived REAL NOT NULL, head_start REAL NOT NULL DEFAULT 0, asked REAL NOT NULL,
        cost INTEGER, burst INTEGER, sent REAL, counts_until REAL, reported REAL, outcome TEXT""",
    "services": f"""
        {_SCOPE}, pause_until REAL, pause_reason TEXT, burst INTEGER NOT NULL DEFAULT 0,
        refusals INTEGER NOT NULL DEFAULT 0, last_burst REAL, quiet_since REAL,
        quiet_needed REAL, trial_attempt TEXT, trial_until REAL,
        PRIMARY KEY (service, domain)""",
    "budgets": f"""
        {_SCOPE}, balance INTEGER, capacity INTEGER, capacity_exact INTEGER NOT NULL DEFAULT 0,
        window_ends REAL, window_id INTEGER, observed REAL, first_attempt TEXT, first_until REAL,
        costly_after REAL, window_length REAL, PRIMARY KEY (service, domain)""",
    "cost_lists": """
        service TEXT NOT NULL, host TEXT NOT NULL, costs TEXT, expires REAL, fetch_attempt TEXT,
        fetch_until REAL, failures INTEGER NOT NULL DEFAULT 0, ask_after REAL, missing_after REAL,
        PRIMARY KEY (service, host)""",
    "sharing": f"""
        {_SCOPE}, total_tools INTEGER NOT NULL, unseen_tools INTEGER NOT NULL, set_by TEXT NOT NULL,
        set_at REAL NOT NULL, last_live REAL NOT NULL, disagreement INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (service, domain)""",
    "pauses": "name TEXT PRIMARY KEY, paused INTEGER NOT NULL",
}
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS attempts_by_service ON attempts (service, domain, sent)",
)
# Counted in the server's units, so another library may have stored a fraction. That does no harm
_UNITS = {"balance", "capacity", "cost", "window_id"}


def _impossible(table: str) -> dict[str, str]:
    """For each column of ``table``, the condition that no participant can have written. SQLite itself stores any type in any column."""
    found = {}
    for name, kind in re.findall(r"(\w+) (TEXT|REAL|INTEGER)\b", SCHEMA[table]):
        if kind == "TEXT":
            found[name] = f"typeof({name}) = 'blob'"
        elif kind == "REAL" or name in _UNITS:
            # In SQLite, text sorts after every number, so this finds text as well as infinity. NULL passes
            found[name] = f"{name} NOT BETWEEN -1e300 AND 1e300"
        else:
            found[name] = f"typeof({name}) NOT IN ('integer', 'null') OR {name} NOT BETWEEN -1e15 AND 1e15"
    if table == "sharing":
        found["unseen_tools"] += " OR unseen_tools < 0 OR unseen_tools >= total_tools"
    if table == "services":
        found["refusals"] += " OR refusals < 0"
    if table == "budgets":
        found["capacity_exact"] += " OR capacity_exact AND capacity IS NULL"
    return found


# Others may keep anything of their own in ``meta``, so it isn't checked.
_CHECKS = {table: _impossible(table) for table in SCHEMA if table != "meta"}


def boot_clock() -> float:
    """Seconds on the clock that every participant shares. It starts at boot and never follows the date.

    On Windows, Python 3.13 changed the clock behind ``time.monotonic()``, so two scripts could
    disagree. The protocol names GetTickCount64 there, whatever the Python.
    """
    if sys.platform == "win32":
        import ctypes

        ticks = ctypes.windll.kernel32.GetTickCount64
        ticks.restype = ctypes.c_uint64
        return ticks() / 1000.0
    return time.monotonic()


def state_path() -> Path:
    """The file: the one named by the override variable, else a fixed place in the temporary folder."""
    named = os.environ.get(PATH_VARIABLE)
    return Path(named).expanduser().resolve() if named else _default_dir() / FILENAME


def _default_dir() -> Path:
    return temp_root() / f"{PROTOCOL_NAME}-{user_key()}"


def server_domain(url: str) -> str:
    """Hosts that share one count: the last two labels, or a whole IP address or single name.

    ``.ts.net`` (Tailscale) keeps three, because the third names the private network.
    """
    host = canonical_host(url)
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        parts = host.split(".")
        return ".".join(parts[-3 if parts[-2:] == ["ts", "net"] else -2:])


@dataclass(frozen=True)
class Scope:
    """What one count covers: a service (whose rules) on one server domain, for every key and account."""

    service: str
    domain: str

    @classmethod
    def of(cls, service: str, url: str) -> "Scope":
        return cls(service.strip().lower(), server_domain(url))


@dataclass(frozen=True)
class Limits:
    """What one session knows about a service's limits."""

    spacing: float  # seconds between two calls
    requests: int | None = None  # at most this many calls ...
    seconds: float | None = None  # ... in any window this long
    charged: bool = False  # the service charges calls by cost
    slows_down: bool = False  # go slower after refusals
    profile_version: str = "1"


@dataclass(frozen=True)
class CommonLimits:
    """The strictest limits among the running sessions. Every window applies."""

    spacing: float
    windows: tuple[tuple[int, float], ...]
    charged: bool
    slows_down: bool = False

    @property
    def longest_window(self) -> float:
        return max([seconds for _requests, seconds in self.windows], default=10.0)


class State:
    """The shared file, as one session sees it."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        session: str | None = None,
        tool: str | None = None,
        library: tuple[str, str] | None = None,
        protocol: str = PROTOCOL,
        clock: Callable[[], float] = boot_clock,
    ) -> None:
        self.path = Path(path) if path is not None else state_path()
        self._session = session
        self._tool = tool
        self._library = library
        self._protocol = protocol
        self._clock = clock

    @property
    def session(self) -> str:
        return self._session or session_id()  # read each time: a forked child is a new session

    def now(self) -> float:
        return float(self._clock())

    # ------------------------------------------------------------ the file

    @contextmanager
    def transaction(self) -> Iterator[tuple[sqlite3.Connection, float]]:
        """One decision: ``(connection, now)`` under the write lock. All of it is saved, or none.

        ``now`` is read after the lock is held, so that a wait for the lock never makes it old.
        """
        self._prepare_folder()
        conn = None
        try:
            conn = sqlite3.connect(self.path, timeout=LOCK_TIMEOUT_SECONDS, isolation_level=None)
            conn.execute("BEGIN IMMEDIATE")
            now = float(self._clock())
            self._check_or_create(conn)
            self._clear_after_restart(conn, now)
            self._drop_stale_sessions(conn, now)
            conn.execute("INSERT INTO clock (id, written) VALUES (1, ?) ON CONFLICT (id) DO UPDATE SET written = excluded.written", (now,))
            yield conn, now
            conn.execute("COMMIT")
        except (sqlite3.Error, OSError) as exc:
            raise unusable(f"cannot open or write {self.path} ({type(exc).__name__}: {exc})") from exc
        finally:
            if conn is not None:
                conn.close()  # undoes whatever was not committed

    def _prepare_folder(self) -> None:
        folder = self.path.parent
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise unusable(f"cannot create the folder {folder} ({exc})") from exc
        if hasattr(os, "getuid") and folder == _default_dir():
            check_private_folder(folder)

    def _check_or_create(self, conn: sqlite3.Connection) -> None:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if tables:
            row = conn.execute("SELECT value FROM meta WHERE key = 'api_id'").fetchone() if "meta" in tables else None
            if row is None or row[0] != API_ID:
                found = f"it says {row[0]!r}" if row else "it has no protocol id"
                raise unusable(f"{self.path} is not a Sagegrass protocol v{PROTOCOL_MAJOR} file ({found})")
            missing = SCHEMA.keys() - tables
            if missing:
                raise unusable(f"the shared file {self.path} is damaged (no {', '.join(sorted(missing))})")
            self._check_values(conn)
            return
        for name, columns in SCHEMA.items():
            conn.execute(f"CREATE TABLE {name} ({columns})")
        for index in _INDEXES:
            conn.execute(index)
        conn.execute("INSERT INTO meta (key, value) VALUES ('api_id', ?)", (API_ID,))

    def _check_values(self, conn: sqlite3.Connection) -> None:
        """Refuse a file with a value that the rules can't work with. A wrong value that is possible can't be recognised."""
        for table, checks in _CHECKS.items():
            if conn.execute(f"SELECT 1 FROM {table} WHERE {' OR '.join(checks.values())} LIMIT 1").fetchone():
                wrong = next(name for name, check in checks.items() if conn.execute(f"SELECT 1 FROM {table} WHERE {check} LIMIT 1").fetchone())
                raise unusable(f"the shared file {self.path} is damaged (impossible value in {table}.{wrong})")

    def _clear_after_restart(self, conn: sqlite3.Connection, now: float) -> None:
        """Forget what was written before a restart, except the time each service was still owed."""
        row = conn.execute("SELECT written FROM clock WHERE id = 1").fetchone()
        if row is None or row[0] <= now + RESTART_TOLERANCE_SECONDS:
            return
        written = row[0]
        owed = conn.execute(
            """
            SELECT service, domain, max(ends) - ? FROM (
                SELECT service, domain, counts_until AS ends FROM attempts
                UNION ALL SELECT service, domain, pause_until FROM services
                UNION ALL SELECT service, domain, window_ends FROM budgets
            ) GROUP BY service, domain HAVING max(ends) > ?
            """,
            (written, written),
        ).fetchall()
        for table in ("sessions", "limits", "attempts", "services", "budgets", "sharing", "pauses"):
            conn.execute(f"DELETE FROM {table}")
        # The old prices stay, as the known cost of asking for the next list.
        conn.execute(
            "UPDATE cost_lists SET expires = NULL, fetch_attempt = NULL, fetch_until = NULL,"
            " failures = 0, ask_after = NULL, missing_after = NULL"
        )
        conn.executemany(
            "INSERT INTO services (service, domain, pause_until, pause_reason) VALUES (?, ?, ?, 'restart')",
            [(service, domain, now + left) for service, domain, left in owed],
        )

    def _drop_stale_sessions(self, conn: sqlite3.Connection, now: float) -> None:
        stale = [(sid,) for (sid,) in conn.execute("SELECT id FROM sessions WHERE seen < ?", (now - SESSION_STALE_SECONDS,))]
        for (sid,) in stale:
            self._forget_session(conn, sid)

    @staticmethod
    def _forget_session(conn: sqlite3.Connection, sid: str) -> None:
        """Its calls that were sent still count; what it was waiting for, and its limits, go."""
        conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
        conn.execute("DELETE FROM limits WHERE session = ?", (sid,))
        conn.execute("DELETE FROM attempts WHERE session = ? AND sent IS NULL", (sid,))

    # ------------------------------------------------------------ sessions and versions

    def join(self, conn: sqlite3.Connection, now: float) -> None:
        """Write, or refresh, who this session is."""
        from . import __version__

        tool, _, tool_version = (self._tool or client_id()).rpartition("/")
        if not tool:
            tool, tool_version = tool_version, ""
        library, library_version = self._library or (LIBRARY_NAME, __version__)
        conn.execute(
            """
            INSERT INTO sessions (id, tool, tool_version, library, library_version, protocol, pid, started, seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET seen = excluded.seen
            """,
            (self.session, tool, tool_version or None, library, library_version, self._protocol, os.getpid(), now, now),
        )

    def leave(self) -> None:
        with self.transaction() as (conn, now):
            conn.execute(  # a sharing setting's last minute starts when the last session ends
                "UPDATE sharing SET last_live = ? WHERE EXISTS (SELECT 1 FROM limits WHERE session = ?"
                " AND service = sharing.service AND domain = sharing.domain)",
                (now, self.session),
            )
            self._forget_session(conn, self.session)

    @staticmethod
    def agreed_minor(conn: sqlite3.Connection) -> int:
        """The rules everyone follows: the lowest v1.x among the running sessions."""
        minors = [PROTOCOL_MINOR]
        for (protocol,) in conn.execute("SELECT protocol FROM sessions"):
            match = re.fullmatch(rf"{PROTOCOL_MAJOR}\.(\d+)", protocol, re.ASCII)
            if match is None:
                raise unusable(f"a running script gives an unknown protocol version ({protocol!r}), so update Sagegrass in all your scripts")
            minors.append(int(match[1]))
        return min(minors)

    # ------------------------------------------------------------ limits

    def declare_limits(self, conn: sqlite3.Connection, now: float, scope: Scope, limits: Limits, *, label: str | None = None) -> None:
        """Write what this session knows of a service's limits, for everyone to respect."""
        self.join(conn, now)
        key = (scope.service, scope.domain)
        conn.execute(  # or this session would keep alive a sharing setting that has run out
            "DELETE FROM sharing WHERE service = ? AND domain = ? AND last_live < ?"
            " AND NOT EXISTS (SELECT 1 FROM limits WHERE service = ? AND domain = ?)",
            (*key, now - SHARING_GRACE_SECONDS, *key),
        )
        conn.execute(
            """
            INSERT INTO limits (session, service, domain, label, profile_version, spacing, requests, seconds,
                                charged, slows_down)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (session, service, domain) DO UPDATE SET
                label = excluded.label, profile_version = excluded.profile_version, spacing = excluded.spacing,
                requests = excluded.requests, seconds = excluded.seconds, charged = excluded.charged,
                slows_down = excluded.slows_down
            """,
            (self.session, scope.service, scope.domain, (label or scope.service).strip().lower(), limits.profile_version,
             limits.spacing, limits.requests, limits.seconds, int(limits.charged), int(limits.slows_down)),
        )

    @staticmethod
    def common_limits(conn: sqlite3.Connection, scope: Scope) -> CommonLimits | None:
        """The strictest limits among the running sessions, or None if none has given any."""
        rows = conn.execute(
            "SELECT spacing, requests, seconds, charged, slows_down FROM limits WHERE service = ? AND domain = ?",
            (scope.service, scope.domain),
        ).fetchall()
        if not rows:
            return None
        return CommonLimits(
            spacing=max(row[0] for row in rows),
            windows=tuple(sorted({(row[1], row[2]) for row in rows if row[1] is not None and row[2] is not None})),
            charged=any(row[3] for row in rows),
            slows_down=any(row[4] for row in rows),
        )

    # ------------------------------------------------------------ pausing by hand

    @classmethod
    def set_paused(
        cls, conn: sqlite3.Connection, now: float, paused: bool, name: str = EVERY_SERVICE, *, service: str | None = None
    ) -> bool:
        """Pause or resume one service, or all of them. Returns whether that changed anything.

        ``service``: the service behind ``name``, if ``name`` is a tool's own label for it.
        """
        name = name.strip().lower()
        flags = dict(conn.execute("SELECT name, paused FROM pauses"))
        if name == EVERY_SERVICE:
            changed = flags != ({EVERY_SERVICE: 1} if paused else {})
            conn.execute("DELETE FROM pauses")
        elif cls.is_paused(conn, service or name, name) == paused:
            return False  # and nothing is written: it would be an exception to a pause made later
        else:
            changed = True
            conn.execute("DELETE FROM pauses WHERE name = ?", (name,))
        # Resuming leaves an exception only if a broader pause would still apply. Otherwise it would also defeat a pause made later.
        if paused or cls.is_paused(conn, service or name, name):
            conn.execute("INSERT INTO pauses (name, paused) VALUES (?, ?)", (name, int(paused)))
        if conn.execute("SELECT 1 FROM pauses WHERE paused = 1").fetchone() is None:
            conn.execute("DELETE FROM pauses")
        if changed and not paused:  # time paused by hand is not quiet time
            conn.execute("UPDATE services SET quiet_since = max(quiet_since, ?) WHERE quiet_since IS NOT NULL", (now,))
        return changed

    @staticmethod
    def is_paused(conn: sqlite3.Connection, service: str, label: str | None = None) -> bool:
        """Whether the user paused this service."""
        return State.paused_by(conn, service, label) is not None

    @staticmethod
    def paused_by(conn: sqlite3.Connection, service: str, label: str | None = None) -> str | None:
        """The entry that pauses it, or None. The closest one decides: its label, its service, then all."""
        flags = dict(conn.execute("SELECT name, paused FROM pauses"))
        for name in ((label or service).strip().lower(), service.strip().lower(), EVERY_SERVICE):
            if name in flags:
                return name if flags[name] else None
        return None
