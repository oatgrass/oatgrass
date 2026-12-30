"""Short-lived cache of read-only tracker responses (``cache.sqlite3``).

Each call to a metered tracker costs real time, so an answer already fetched is
reused: within one run (the same artist searched twice) and across runs for a
few hours. A cached answer is stale by definition, so:

* only successful read actions are stored (``CACHEABLE_ACTIONS``); never
  ``index``, never ``user_torrents`` (profile lists must be fresh when asked),
  never errors, never writes;
* every saved entry expires after ``ttl_seconds`` (default 8 hours), but an
  answer fetched during the current scan is reused for the whole scan, however
  long it runs: a scan never asks the tracker twice for the same thing;
* the cache time can be changed while sessions run (Tools menu): each running
  session re-reads it through ``ttl_source`` at most every
  ``TTL_RECHECK_SECONDS``, so all sessions sharing a folder follow one setting;
* Random collage's notes (``collage_notes``: one short line per collage number it looked
  up) are kept here too; collage_draw.py decides how long each one counts;
* ``fresh`` ignores everything stored for this run but still stores new answers
  (and answers fetched earlier *in this scan* are still reused);
* a broken or unwritable cache file never fails a run: the cache turns itself off
  and the call goes to the tracker as before.

The key is the tracker's base URL, an account fingerprint, and the action with its
sorted parameters. The fingerprint is a keyed hash of the credential using a random
salt stored in the cache file, so switching accounts at the same URL never reuses
the other account's answers (some carry per-account fields such as ``isBookmarked``)
while no credential is stored. Private account fields in an answer are blanked before it
is saved. The file is private all the same: never publish or share it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from typing import Any, Callable

from oatgrass.redaction import without_private_fields
from oatgrass.search.resilience import check_reply

CACHE_FILENAME = "cache.sqlite3"
DEFAULT_TTL_SECONDS = 8 * 3600.0
# How often a running session re-reads the shared cache time (see ``refresh_ttl``).
TTL_RECHECK_SECONDS = 60.0
# How far ahead a saved answer's time may be, for small clock corrections.
DATE_TOLERANCE_SECONDS = 60.0

CACHEABLE_ACTIONS = frozenset({"browse", "torrentgroup", "torrent", "collage", "artist"})


def cache_path_for(config: object) -> Path:
    """cache.sqlite3 lives next to config.toml (cwd if the path is unknown)."""
    config_path = getattr(config, "config_path", None)
    base = Path(config_path).parent if config_path else Path.cwd()
    return base / CACHE_FILENAME


def _normalize_base_url(base_url: str) -> str:
    """Lowercase the scheme and host (case-insensitive); keep the path's case."""
    parts = urlsplit(base_url.strip().rstrip("/"))
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), parts.query, ""))


def cache_key(base_url: str, params: dict[str, Any], context: str = "") -> str:
    canonical = json.dumps(sorted((str(k), str(v)) for k, v in params.items()), separators=(",", ":"))
    return hashlib.sha1(f"{_normalize_base_url(base_url)}|{context}|{canonical}".encode("utf-8")).hexdigest()


def _cacheable(params: dict[str, Any], payload: object) -> bool:
    """A reply that the searches would refuse (no list, another album) is neither stored nor reused."""
    if str(params.get("action") or "").strip().lower() not in CACHEABLE_ACTIONS:
        return False
    if not isinstance(payload, dict) or str(payload.get("status") or "").strip().lower() != "success":
        return False
    try:
        check_reply(params, payload)
    except ValueError:
        return False
    return True


def _forget_private_data(db: sqlite3.Connection) -> None:
    """Once per file: drop what older versions saved about the account: answers with its private fields, and its ID.

    SQLite leaves deleted rows readable in the file until VACUUM, and in its log until a checkpoint, which has to
    wait for sessions that are reading. So user_version says how far this got: 1 or 2 when the answers are deleted
    (later ones are filtered, and stay), 3 when the account IDs are too, 4 when their bytes are gone as well.
    """
    if db.execute("PRAGMA user_version").fetchone()[0] >= 4:
        return
    try:
        db.execute("BEGIN IMMEDIATE")  # another session may be doing the same
        done = db.execute("PRAGMA user_version").fetchone()[0]
        if not done:
            db.execute("DELETE FROM responses")
        if done < 3:
            db.execute("DROP TABLE IF EXISTS account_ids")
            db.execute("PRAGMA user_version = 3")
        db.commit()
        db.execute("VACUUM")
        busy, *_pages = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not busy:
            db.execute("PRAGMA user_version = 4")
    except sqlite3.OperationalError:  # another session is using the file: the next run tries again
        db.rollback()


class ResponseCache:
    def __init__(self) -> None:
        self._db = None
        self.configure(None)

    def configure(
        self,
        path: Path | None,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        fresh: bool = False,
        clock: Callable[[], float] = time.time,
        ttl_source: Callable[[], float | None] | None = None,
    ) -> None:
        """(Re)start the cache for a run. ``path`` None means no cache at all.

        ``ttl_source`` returns the current shared cache time in hours (None if
        unknown); it lets a change made in another session reach this one.
        """
        self.close()
        self._path = Path(path) if path is not None else None
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.fresh = bool(fresh)
        self._clock = clock
        self._ttl_source = ttl_source
        self._ttl_checked = clock()
        self._memory: dict[str, tuple[float, Any]] = {}  # answers fetched during this scan
        self._contexts: dict[str, str] = {}
        self._db: sqlite3.Connection | None = None
        self._broken = False
        self.error: str | None = None
        self.hits = 0
        self.misses = 0

    @property
    def enabled(self) -> bool:
        return self._path is not None and not self._broken and self.ttl_seconds > 0

    def refresh_ttl(self, *, force: bool = False) -> None:
        """Adopt the shared cache time if it changed (at most every ``TTL_RECHECK_SECONDS``).

        Only the time changes: a session never turns its cache on or off midway,
        and an unreadable or unusable value keeps the current time.
        """
        if self._ttl_source is None or not self.enabled:
            return
        now = self._clock()
        if not force and now - self._ttl_checked < TTL_RECHECK_SECONDS:
            return
        self._ttl_checked = now
        try:
            hours = self._ttl_source()
        except Exception:  # a speed setting must never stop a run
            return
        if isinstance(hours, (int, float)) and not isinstance(hours, bool) and hours > 0:
            self.ttl_seconds = float(hours) * 3600

    def begin_scan(self, *, fresh: bool) -> None:
        """Start a new scan: forget answers held in memory and set whether saved ones are ignored.

        Without this, a second scan in the same process (the menu) would still be
        served the first scan's answers even when asked to fetch fresh ones.
        """
        self._memory = {}
        self.fresh = bool(fresh)

    # ---- storage

    def _connection(self) -> sqlite3.Connection | None:
        if not self.enabled:
            return None
        if self._db is not None:
            return self._db
        try:
            assert self._path is not None
            self._path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self._path, timeout=5.0)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS responses ("
                "key TEXT PRIMARY KEY, fetched REAL NOT NULL, action TEXT NOT NULL, body TEXT NOT NULL)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS collage_notes ("
                "base_url TEXT NOT NULL, id INTEGER NOT NULL, saved REAL NOT NULL, note TEXT NOT NULL, "
                "PRIMARY KEY (base_url, id))"
            )
            db.execute("DELETE FROM responses WHERE fetched < ?", (self._clock() - self.ttl_seconds,))
            db.commit()
            _forget_private_data(db)
            self._db = db
            return db
        except (sqlite3.Error, OSError) as exc:
            self._fail(exc)
            return None

    def context_for(self, secret: str) -> str:
        """Fingerprint of the account behind ``secret``; "" when the cache is unusable.

        A keyed hash (random per-file salt) so the credential itself is never
        stored or part of a key; a different account yields a different value.
        """
        if not secret:
            return ""
        cached = self._contexts.get(secret)
        if cached is not None:
            return cached
        db = self._connection()
        if db is None:
            return ""
        try:
            row = db.execute("SELECT value FROM meta WHERE name = 'salt'").fetchone()
            if row is None:
                db.execute("INSERT OR IGNORE INTO meta (name, value) VALUES ('salt', ?)", (secrets.token_hex(16),))
                db.commit()
                row = db.execute("SELECT value FROM meta WHERE name = 'salt'").fetchone()
            digest = hmac.new(row[0].encode("utf-8"), secret.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
        except sqlite3.Error as exc:
            self._fail(exc)
            return ""
        self._contexts[secret] = digest
        return digest

    def _fail(self, exc: BaseException) -> None:
        """Turn the cache off for the rest of the run; never raise into a request."""
        self._broken = True
        self.error = f"{type(exc).__name__}: {exc}"
        self.close()

    def close(self) -> None:
        if self._db is not None:
            try:
                self._db.close()
            except sqlite3.Error:
                pass
            self._db = None

    # ---- use

    def get(self, base_url: str, params: dict[str, Any], context: str = "") -> tuple[Any, float] | None:
        """(payload, age in seconds) for a stored answer that is still fresh, else None."""
        if not self.enabled or str(params.get("action") or "").strip().lower() not in CACHEABLE_ACTIONS:
            return None
        self.refresh_ttl()
        key = cache_key(base_url, params, context)
        now = self._clock()
        remembered = self._memory.get(key)
        if remembered is not None:  # fetched in this scan: good for the whole scan
            self.hits += 1
            return remembered[1], max(0.0, now - remembered[0])
        db = None if self.fresh else self._connection()
        if db is not None:
            try:
                row = db.execute("SELECT fetched, body FROM responses WHERE key = ?", (key,)).fetchone()
                # Saved "in the future" means the date is or was wrong: its age is unknown.
                if row is not None and -DATE_TOLERANCE_SECONDS <= now - row[0] <= self.ttl_seconds:
                    payload = json.loads(row[1])
                    if _cacheable(params, payload):
                        # An older version may have saved an unusable one
                        self.hits += 1
                        return payload, max(0.0, now - row[0])
            except (sqlite3.Error, ValueError) as exc:
                self._fail(exc)
        self.misses += 1
        return None

    def now(self) -> float:
        return self._clock()

    def put(self, base_url: str, params: dict[str, Any], payload: object, context: str = "", *, asked: float | None = None) -> None:
        """Save an answer. ``asked``: when its request was sent, by ``now()``. A later request's answer is never replaced by an earlier one's."""
        if not self.enabled or not _cacheable(params, payload):
            return
        key = cache_key(base_url, params, context)
        now = self._clock() if asked is None else asked
        self._memory[key] = (now, payload)
        db = self._connection()
        if db is None:
            return
        try:
            body = json.dumps(without_private_fields(payload), ensure_ascii=False, separators=(",", ":"))
            db.execute(
                "INSERT INTO responses (key, fetched, action, body) VALUES (?, ?, ?, ?) ON CONFLICT (key) DO UPDATE SET"
                " fetched = excluded.fetched, action = excluded.action, body = excluded.body"
                # Saved "in the future": the clock was set back
                " WHERE excluded.fetched >= fetched OR fetched > ?",
                (key, now, str(params.get("action")), body, self._clock()),
            )
            db.commit()
        except (sqlite3.Error, TypeError, ValueError) as exc:
            self._fail(exc)

    def _run(self, sql: str, values: tuple[Any, ...]) -> list[tuple]:
        """Run one statement. No rows without a usable cache."""
        db = self._connection()
        if db is None:
            return []
        try:
            rows = db.execute(sql, values).fetchall()
            db.commit()
            return rows
        except sqlite3.Error as exc:
            self._fail(exc)
            return []

    # ---- Random collage's notes

    def collage_notes(self, base_url: str) -> list[tuple[int, float, str]]:
        """(collage ID, when it was saved, note) for every note on this tracker."""
        if self.fresh:
            return []
        return self._run("SELECT id, saved, note FROM collage_notes WHERE base_url = ?", (_normalize_base_url(base_url),))

    def save_collage_note(self, base_url: str, collage_id: int, note: str) -> None:
        self._run(
            "INSERT OR REPLACE INTO collage_notes (base_url, id, saved, note) VALUES (?, ?, ?, ?)",
            (_normalize_base_url(base_url), collage_id, self._clock(), note),
        )

    def header_line(self) -> str | None:
        """One line for the run header, or None when the cache is not in use."""
        if self._path is None or self.ttl_seconds <= 0:
            return None
        hours = self.ttl_seconds / 3600
        age = f"{hours:g} hour{'s' if hours != 1 else ''}"
        if self._broken:
            return f"Response cache: off ({self.error})"
        mode = "ignoring saved answers (--fresh)" if self.fresh else f"reusing answers up to {age} old"
        return f"Response cache: on, {mode}"


# The one shared cache; the tracker client reads and writes it.
cache = ResponseCache()


def configure_from_settings(config: object, *, fresh: bool = False) -> None:
    """Start the shared cache from the saved settings (on, 8 hours, unless changed).

    Used by oatgrass and forage alike, so both follow the on/off switch and
    keep-time set from the Tools menu, including changes made while they run.
    """
    from .preferences import PreferencesStore, preferences_path_for

    store = PreferencesStore(preferences_path_for(config))
    try:
        enabled, ttl_hours = store.get_cache_settings()
    except Exception:  # a speed setting must never stop a run
        enabled, ttl_hours = True, 4.0
    cache.configure(
        cache_path_for(config) if enabled else None,
        ttl_seconds=ttl_hours * 3600,
        fresh=fresh,
        # Follow changes made from the Tools menu of any session using this folder.
        ttl_source=lambda: store.get_cache_settings()[1],
    )
