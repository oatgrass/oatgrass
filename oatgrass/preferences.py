"""Editable ``preferences.json`` stored beside ``config.toml``.

These top-level nodes exist, all safe to edit by hand (the collage ones are
keyed by tracker key: ``red``, ``ops``, ...):

``collage-history``
    ``{tracker: {collage_id: {"outcome": "skipped" | "completed", "at": ISO}}}``
    Collages the user already skipped or finished scanning. Random collage
    never offers them again. Deleting an entry makes that collage eligible.

``response-cache``
    ``{"enabled": bool, "ttl_hours": number}``. Whether tracker answers are reused and for how
    long (default on, 8 hours). Absent means the defaults.

``menu-defaults``
    ``{"candidate-policy": "standard" | "perfect" | "perfecter"}``. What Enter chooses in the menu.
    Absent means ``standard`` (all candidates). The command line doesn't use it.

``collage-ceiling``
    ``{tracker: {"max_id": int, "last_confirmed": "YYYY-MM-DD"}}``
    The highest collage ID the user has told Oatgrass about. Random collage
    draws IDs from 1 through ``max_id`` (see collage_draw.py). ``last_confirmed`` is the
    day the user typed or confirmed it, or a newer collage raised it.

Rules this module enforces:

* Read-modify-write: only the node being changed is touched, so unknown
  top-level nodes (and unknown fields inside known nodes) survive a write.
* Atomic writes (temporary file in the same directory, then ``os.replace``).
* A change is made under a lock. If another process keeps it busy, the change is
  declined with ``PreferencesError``. Where the file system has no locking at all,
  the change is saved without it.
* A file that cannot be read or is not a JSON object raises
  ``PreferencesError``. Callers must stop and show it; nothing here ever
  overwrites a file it could not parse.
* The file is private (it records what the user has scanned): never publish or share it.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import json
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from oatgrass.search.candidate_policy import CandidatePolicy

PREFERENCES_FILENAME = "preferences.json"
HISTORY_NODE = "collage-history"
CEILING_NODE = "collage-ceiling"
CACHE_NODE = "response-cache"
REFUSED_KEY_PREFIX = "refused-key-"  # one line per tracker, with the date
MENU_NODE = "menu-defaults"
POLICY_KEY = "candidate-policy"
DEFAULT_CACHE_TTL_HOURS = 8.0

OUTCOME_SKIPPED = "skipped"
OUTCOME_COMPLETED = "completed"
HANDLED_OUTCOMES = frozenset({OUTCOME_SKIPPED, OUTCOME_COMPLETED})

def _errnos(*names: str) -> frozenset[int]:
    return frozenset(getattr(errno, name) for name in names if hasattr(errno, name))


# What taking the lock can fail with: someone else holds it (EDEADLK is Windows' word
# for that), the system has no lock to spare (ENOLCK, which can pass), or this file system can't lock at all.
_LOCK_BUSY = _errnos("EWOULDBLOCK", "EAGAIN", "EACCES", "EDEADLK", "EDEADLOCK", "ENOLCK")
_LOCK_UNSUPPORTED = _errnos("ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EINVAL")
# How often, and how many seconds apart, to try a file that Windows says is in use
_BUSY_TRIES, _BUSY_PAUSE = 10, 0.1

# The saved highest collage ID is re-confirmed with the user this often.
CONFIRM_INTERVAL_DAYS = 21


class PreferencesError(RuntimeError):
    """preferences.json exists but cannot be used. Never overwrite it."""


@dataclass(frozen=True)
class CeilingRecord:
    max_id: int
    last_confirmed: date | None = None


def preferences_path_for(config: object) -> Path:
    """preferences.json lives next to config.toml (cwd if the path is unknown)."""
    config_path = getattr(config, "config_path", None)
    base = Path(config_path).parent if config_path else Path.cwd()
    return base / PREFERENCES_FILENAME


def parse_positive_int(text: str) -> int | None:
    """A plain whole number > 0, or None. Used for every ID the user types."""
    cleaned = text.strip()
    if not cleaned.isascii() or not cleaned.isdigit():
        return None
    value = int(cleaned)
    return value if value > 0 else None


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _norm_key(tracker_key: str) -> str:
    return tracker_key.strip().lower()


def _retry_while_busy(action: Callable[[], Any]) -> Any:
    """Windows can't replace or open the file while another process is reading or replacing it."""
    for _ in range(_BUSY_TRIES - 1):
        try:
            return action()
        except PermissionError:
            time.sleep(_BUSY_PAUSE)
    return action()


def _mutating(method):
    """Run a read-modify-write method under the store's interprocess lock."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._locked():
            return method(self, *args, **kwargs)

    return wrapper


class PreferencesStore:
    lock_wait_seconds = 5.0  # how long to keep trying while another process holds the lock

    def __init__(self, path: Path, *, clock: Callable[[], datetime] | None = None) -> None:
        self.path = Path(path)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------ io

    @contextlib.contextmanager
    def _locked(self):
        """Exclusive lock across processes for one read-modify-write.

        Without it two Oatgrass processes can read the same snapshot and the
        later atomic replace discards the other's change. The lock is on a
        sidecar file (the data file itself is replaced, which would drop a lock
        held on it). A lock that stays busy means no write. Where locking is not
        supported, the write proceeds unlocked.
        """
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self.path.with_name(self.path.name + ".lock"), "a+b")
        except OSError as exc:
            raise self._cannot_write(exc) from exc
        locked = False
        try:
            locked = self._wait_for_lock(handle)
            yield
        finally:
            try:
                if locked and os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                handle.close()  # closing releases the flock

    def _wait_for_lock(self, handle) -> bool:
        """True once locked, False where there is no locking. Raises PreferencesError otherwise."""
        give_up_at = time.monotonic() + self.lock_wait_seconds
        while True:
            try:
                self._lock(handle)
                return True
            except ImportError:
                return False
            except OSError as exc:
                if exc.errno in _LOCK_UNSUPPORTED:
                    return False
                if exc.errno not in _LOCK_BUSY:
                    raise self._cannot_write(exc) from exc
                if time.monotonic() >= give_up_at:
                    raise PreferencesError(
                        f"This change was not saved, because {self.path.name} could not be locked. "
                        "Another Oatgrass session may be using it; try again."
                    ) from exc
                time.sleep(0.05)

    def _cannot_write(self, exc: OSError) -> PreferencesError:
        return PreferencesError(f"Cannot write {self.path}: {exc}")

    @staticmethod
    def _lock(handle) -> None:
        """Take the lock now, or raise OSError."""
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _now_iso(self) -> str:
        return self._clock().replace(microsecond=0).isoformat()

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            text = _retry_while_busy(lambda: self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise PreferencesError(f"Cannot read {self.path}: {exc}") from exc
        if not text.strip():
            return {}
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PreferencesError(f"{self.path} is not valid JSON ({exc}). Fix or remove it; Oatgrass will not overwrite it.") from exc
        if not isinstance(data, dict):
            raise PreferencesError(f"{self.path} must contain a JSON object at the top level. Oatgrass will not overwrite it.")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self.path.parent, prefix=".preferences-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            # Still under the lock: no other change can come in between
            try:
                _retry_while_busy(lambda: os.replace(tmp_name, self.path))
            except PermissionError as exc:
                raise self._cannot_write(exc) from exc
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _object_at(self, parent: dict[str, Any], key: str, label: str) -> dict[str, Any]:
        """The object at ``key``, added empty if it is missing. Only _write puts an addition in the file."""
        if parent.get(key) is None:
            parent[key] = {}
        if not isinstance(parent[key], dict):
            raise PreferencesError(f"{self.path}: '{label}' must be a JSON object. Oatgrass will not overwrite it.")
        return parent[key]

    def _node(self, data: dict[str, Any], name: str) -> dict[str, Any]:
        return self._object_at(data, name, name)

    def _tracker_node(self, data: dict[str, Any], node_name: str, tracker_key: str) -> dict[str, Any]:
        key = _norm_key(tracker_key)
        return self._object_at(self._node(data, node_name), key, f"{node_name}.{key}")

    # --------------------------------------------------------- response cache

    def get_cache_settings(self) -> tuple[bool, float]:
        """(enabled, ttl_hours) with defaults for anything missing or unusable.

        Never raises: a speed setting must not stop a run, so an unreadable file
        simply means the defaults.
        """
        try:
            node = self._node(self._read(), CACHE_NODE)
        except PreferencesError:
            return True, DEFAULT_CACHE_TTL_HOURS
        enabled = node.get("enabled")
        ttl = node.get("ttl_hours")
        valid_ttl = isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and 0 < ttl <= 24 * 30
        return (enabled if isinstance(enabled, bool) else True), (float(ttl) if valid_ttl else DEFAULT_CACHE_TTL_HOURS)

    @_mutating
    def set_cache_settings(self, *, enabled: bool | None = None, ttl_hours: float | None = None) -> None:
        if ttl_hours is not None and not (isinstance(ttl_hours, (int, float)) and 0 < ttl_hours <= 24 * 30):
            raise ValueError("The cache time must be more than 0 and at most 720 hours.")
        data = self._read()
        node = self._node(data, CACHE_NODE)
        if enabled is not None:
            node["enabled"] = bool(enabled)
        if ttl_hours is not None:
            node["ttl_hours"] = float(ttl_hours)
        self._write(data)

    # -------------------------------------------------------- menu defaults

    def get_candidate_policy(self) -> CandidatePolicy:
        """What Enter chooses for the candidate policy in the menu. Never raises, like the cache settings."""
        try:
            node = self._node(self._read(), MENU_NODE)
            return CandidatePolicy(node.get(POLICY_KEY))
        except (PreferencesError, ValueError):
            return CandidatePolicy.STANDARD

    @_mutating
    def set_candidate_policy(self, policy: CandidatePolicy) -> None:
        data = self._read()
        node = self._node(data, MENU_NODE)
        node[POLICY_KEY] = policy.value
        self._write(data)

    # ------------------------------------------------------------- history

    def handled_ids(self, tracker_key: str) -> set[int]:
        """IDs the user skipped or completed on this tracker.

        Malformed or unknown-outcome entries are ignored (so they stay
        eligible) but are left untouched in the file.
        """
        sub = self._tracker_node(self._read(), HISTORY_NODE, tracker_key)
        handled: set[int] = set()
        for raw_id, record in sub.items():
            if not isinstance(raw_id, str) or not raw_id.isdigit():
                continue
            if isinstance(record, dict) and record.get("outcome") in HANDLED_OUTCOMES:
                handled.add(int(raw_id))
        return handled

    @_mutating
    def record_outcome(self, tracker_key: str, collage_id: int, outcome: str) -> None:
        if outcome not in HANDLED_OUTCOMES:
            raise ValueError(f"Unknown history outcome: {outcome!r}")
        data = self._read()
        sub = self._tracker_node(data, HISTORY_NODE, tracker_key)
        sub[str(int(collage_id))] = {"outcome": outcome, "at": self._now_iso()}
        self._write(data)

    @_mutating
    def clear_history(self, tracker_key: str) -> int:
        """Remove this tracker's history only. Returns how many entries went."""
        data = self._read()
        node = self._node(data, HISTORY_NODE)
        key = _norm_key(tracker_key)
        if key not in node:
            return 0
        removed = node.pop(key)
        count = len(removed) if isinstance(removed, dict) else 0
        self._write(data)
        return count

    # ------------------------------------------------------------- ceiling

    def get_ceiling(self, tracker_key: str) -> tuple[CeilingRecord | None, str | None]:
        """Return (record, warning). An unusable saved max_id gives (None, warning).

        A missing or unreadable ``last_confirmed`` counts as never confirmed.
        """
        sub = self._tracker_node(self._read(), CEILING_NODE, tracker_key)
        if not sub:
            return None, None
        max_id = sub.get("max_id")
        if not _is_positive_int(max_id):
            return None, (
                f"Ignoring saved highest collage ID {max_id!r} for {_norm_key(tracker_key).upper()} "
                f"in {self.path.name}: it must be a positive whole number."
            )
        try:
            last_confirmed = date.fromisoformat(sub.get("last_confirmed"))
        except (TypeError, ValueError):
            last_confirmed = None
        return CeilingRecord(max_id, last_confirmed), None

    def _save_ceiling(self, data: dict[str, Any], sub: dict[str, Any], max_id: int, today: date | None = None) -> None:
        """Write max_id with today's date. ``sub`` is the tracker's node inside ``data``."""
        for old_key in ("updated", "last_asked"):  # last_confirmed replaced these
            sub.pop(old_key, None)
        sub["max_id"] = max_id
        sub["last_confirmed"] = (today or self._clock().date()).isoformat()
        self._write(data)

    @_mutating
    def set_ceiling(self, tracker_key: str, max_id: int, *, confirm: bool = False, today: date | None = None) -> None:
        """Save a value the user typed (higher or lower than before).

        ``confirm``: the user kept the saved number, so a higher one that another
        session has saved since then stays.
        """
        if not _is_positive_int(max_id):
            raise ValueError("The highest collage ID must be a positive whole number.")
        data = self._read()
        sub = self._tracker_node(data, CEILING_NODE, tracker_key)
        if confirm and _is_positive_int(sub.get("max_id")):
            max_id = max(max_id, sub["max_id"])
        self._save_ceiling(data, sub, max_id, today)

    @_mutating
    def raise_ceiling_if_higher(self, tracker_key: str, collage_id: int) -> bool:
        """Raise max_id to collage_id if it is higher. Never lowers, never creates."""
        data = self._read()
        sub = self._tracker_node(data, CEILING_NODE, tracker_key)
        if not _is_positive_int(sub.get("max_id")):
            return False
        if not _is_positive_int(collage_id) or collage_id <= sub["max_id"]:
            return False
        self._save_ceiling(data, sub, collage_id)
        return True

    def needs_confirmation(self, tracker_key: str, *, today: date | None = None) -> bool:
        """True when a valid ceiling is saved and it is time to ask "Still correct?"."""
        record, _warning = self.get_ceiling(tracker_key)
        if record is None:
            return False
        if record.last_confirmed is None:
            return True
        current = today or self._clock().date()
        return (current - record.last_confirmed).days >= CONFIRM_INTERVAL_DAYS


def refused_on(tracker: Any) -> str | None:
    """The day this tracker refused the user's API key, if the user hasn't confirmed a new one since. Never raises."""
    if tracker._config_path is None:
        return None
    try:
        day = PreferencesStore(tracker._config_path.parent / PREFERENCES_FILENAME)._read().get(REFUSED_KEY_PREFIX + tracker.name.lower())
    except PreferencesError:
        return None
    return str(day) if day else None


def save_refusal(tracker: Any, day: str | None) -> bool:
    """Remember a refused key after a restart too, or forget it (``day`` None). False if that can't be saved."""
    if tracker._config_path is None:
        return False
    store = PreferencesStore(tracker._config_path.parent / PREFERENCES_FILENAME)
    try:
        with store._locked():
            data = store._read()
            data.pop(REFUSED_KEY_PREFIX + tracker.name.lower(), None)
            store._write(data if day is None else {**data, REFUSED_KEY_PREFIX + tracker.name.lower(): day})
    except (PreferencesError, OSError):
        return False
    return True
