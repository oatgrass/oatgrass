"""Random collage: draw an existing collage from a tracker, API only.

Gazelle has no "list collages" or "random collage" API action, and Oatgrass
does not scrape HTML or hold session cookies. So a draw picks collage IDs
between 1 and a per-tracker *ceiling* (the highest collage ID the user has
told Oatgrass about, see preferences.py) and looks each candidate up with
``ajax.php?action=collage&id=N``.

Facts this module relies on (observed 2026-11-25):

* Collage IDs are one sequence per tracker, shared by every category, never
  reused, and strictly increasing with creation order. A lower ID is an older
  collage. Neither the API nor the site gives a creation date, so do not try
  to compute one. "Updated" is last activity and is not age.
* A missing ID can answer HTTP 200 with ``status: failure`` / ``bad parameters``.
  Detect a miss from the body, not the HTTP status. About 18% of RED
  IDs between 1 and 44134 were deleted or hidden, so misses are normal.
* RED answers an unknown ID with HTTP 404 (``collage not found``); a deleted
  collage is a normal success with ``deleted: true``. Personal collages are
  readable through the API even though the site's collage listing hides them.
* ``torrentGroupIDList`` is the whole collage, not one page of it, so its length
  is the album count. Checked live 2026-11-25: on RED it equals ``totalGroups``
  (163 and 3893 on two collages, 50 groups per page); on OPS one collage listed
  81 IDs over 4 pages of 25. Not checked on RED with
  ``showonlygroups``, so ``_album_count`` takes ``totalGroups`` first.
"""

from __future__ import annotations

import html
import json
import random
from dataclasses import asdict, dataclass, field
from enum import IntEnum
from typing import Any, Callable, Iterator

import aiohttp

from oatgrass.preferences import PreferencesStore, preferences_path_for
from oatgrass.redaction import without_private_fields
from oatgrass.response_cache import cache as response_cache
from oatgrass.tracker_profile import behaves_as

# At most this many tracker lookups per draw (a starting value). An answer
# from the saved response cache is not a lookup.
ATTEMPT_CAP = 10
# Local rerolls (no lookup) allowed before a random draw gives up.
LOCAL_REROLL_BOUND = 1000
# This many missing IDs in a row: a random draw warns that the ceiling may be too
# high, and TRY_NEWER stops looking above it.
MISS_STREAK = 5
# HTTP statuses that mean "no such collage for you" rather than "broken".
MISS_HTTP_STATUSES = frozenset({400, 403, 404, 410})
ARTISTS_CATEGORY_ID = 7
# Notes on collages are saved for later sessions. A deleted collage stays deleted, so that
# note counts forever; the others count this long, because collages grow.
NOTE_SECONDS = 30 * 86400.0
DELETED = "deleted"
# The answers that plainly say "no such collage". Any other miss may be a passing fault: not saved.
NOT_FOUND = frozenset({"HTTP 404", "HTTP 410", "bad parameters", "collage not found"})


class DrawMode(IntEnum):
    """The 1-7 draw scale, newest to oldest. 4 is the default."""

    TRY_NEWER = 1
    HEAVY_FAVOR_NEWER = 2
    LIGHT_FAVOR_NEWER = 3
    RANDOM = 4
    LIGHT_FAVOR_OLDER = 5
    HEAVY_FAVOR_OLDER = 6
    OLDEST_FIRST = 7


RANDOM_MODES = frozenset(DrawMode) - {DrawMode.TRY_NEWER, DrawMode.OLDEST_FIRST}

DRAW_MODE_LABELS: dict[DrawMode, str] = {
    DrawMode.TRY_NEWER: "Try newer collages",
    DrawMode.HEAVY_FAVOR_NEWER: "Heavy favor newer",
    DrawMode.LIGHT_FAVOR_NEWER: "Light favor newer",
    DrawMode.RANDOM: "Random",
    DrawMode.LIGHT_FAVOR_OLDER: "Light favor older",
    DrawMode.HEAVY_FAVOR_OLDER: "Heavy favor older",
    DrawMode.OLDEST_FIRST: "Oldest first",
}

# Category IDs are the same numbers on the site's category form and in the
# API's collageCategoryID. RED's were read from its form; OPS's extra ones are
# inferred (its documented Series = 9 matches) and still need one confirmation
# on a real OPS. Compare by ID, never by name text: capitalization
# differs between trackers ("Genre introduction" vs "Genre Introduction").
_RED_CATEGORIES: dict[int, str] = {
    0: "Personal",
    1: "Theme",
    2: "Genre introduction",
    3: "Discography",
    4: "Label",
    5: "Staff picks",
    6: "Charts",
    7: "Artists",
}
_OPS_CATEGORIES: dict[int, str] = {**_RED_CATEGORIES, 2: "Genre Introduction", 8: "Awards", 9: "Series"}
CATEGORY_TABLES: dict[str, dict[int, str]] = {"red": _RED_CATEGORIES, "ops": _OPS_CATEGORIES}


def category_table(tracker_key: str) -> dict[int, str] | None:
    """Built-in category set for a tracker, or None if it has none."""
    return CATEGORY_TABLES.get(behaves_as(tracker_key))


@dataclass(frozen=True)
class DrawFilters:
    """Session-only filters. ``min_albums`` means "more than N albums"."""

    category_ids: frozenset[int] | None = None
    min_albums: int | None = None

    def describe(self, table: dict[int, str] | None = None) -> str:
        parts: list[str] = []
        if self.category_ids:
            names = [(table or {}).get(cid, f"#{cid}") for cid in sorted(self.category_ids)]
            parts.append("category: " + ", ".join(names))
        if self.min_albums is not None:
            parts.append(f"more than {self.min_albums} albums")
        return "; ".join(parts) if parts else "none"


@dataclass(eq=False)
class CollageInfo:
    collage_id: int
    name: str
    category_id: int | None
    category_name: str | None
    album_count: int | None  # None if the reply does not say


def collage_url(tracker_url: str, collage_id: int) -> str:
    return f"{tracker_url.rstrip('/')}/collages.php?id={collage_id}"


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _album_count(response: dict[str, Any]) -> int | None:
    """How many albums the collage holds, or None if the reply does not say."""
    total = _as_int(response.get("totalGroups"))
    if total is not None and total >= 0:
        return total
    ids, groups = response.get("torrentGroupIDList"), response.get("torrentgroups")
    if not isinstance(ids, list):
        return None
    if (_as_int(response.get("pages")) or 1) > 1 and isinstance(groups, list) and len(ids) <= len(groups):
        return None  # one page's list, not the whole collage
    return len(ids)


def classify_response(response: object, collage_id: int) -> CollageInfo | str:
    """Turn the inner ``response`` dict into a CollageInfo, or a miss reason.

    A collage that is deleted, or whose reported id does not match what was
    asked for, is a miss. Never raises on odd shapes.
    """
    if not isinstance(response, dict):
        return "unreadable response"
    if response.get("deleted") is True:
        return DELETED
    reported = _as_int(response.get("id"))
    if reported is not None and reported != collage_id:
        return "unexpected collage id"
    return CollageInfo(
        collage_id=collage_id,
        name=html.unescape(str(response.get("name") or "")).strip(),
        category_id=_as_int(response.get("collageCategoryID")),
        category_name=response.get("collageCategoryName") if isinstance(response.get("collageCategoryName"), str) else None,
        album_count=_album_count(response),
    )


def classify_payload(payload: object, collage_id: int) -> CollageInfo | str:
    """Classify a whole ``ajax.php?action=collage`` payload (status + response)."""
    if not isinstance(payload, dict):
        return "unreadable response"
    status = payload.get("status")
    if not isinstance(status, str) or status.strip().lower() != "success":
        error = payload.get("error")
        return error.strip() if isinstance(error, str) and error.strip() else "lookup failed"
    return classify_response(payload.get("response"), collage_id)


def note_valid_collage_fetch(config: object, tracker_key: str, collage_id: int, response: object) -> bool:
    """Raise the saved ceiling after a successful, valid fetch. True if it rose.

    Shared by the scan workflow and by Random collage's own lookups so a
    collage newer than the ceiling moves the ceiling up however it was reached.
    Only raises; creates nothing if no ceiling is saved.
    """
    if isinstance(classify_response(response, collage_id), str):
        return False
    store = PreferencesStore(preferences_path_for(config))
    return store.raise_ceiling_if_higher(tracker_key, collage_id)


# ------------------------------------------------------------------ the draw


def pick_random_id(mode: DrawMode, ceiling: int, rng: random.Random) -> int:
    """One candidate ID for the random modes (2-6), using only dice.

    Heavy: the higher/lower of two uniform IDs. Light: a fair coin between one
    uniform ID and the higher/lower of two. Random: one uniform ID.
    """
    first = rng.randint(1, ceiling)
    if mode is DrawMode.RANDOM:
        return first
    pick = max if mode in (DrawMode.HEAVY_FAVOR_NEWER, DrawMode.LIGHT_FAVOR_NEWER) else min
    if mode in (DrawMode.LIGHT_FAVOR_NEWER, DrawMode.LIGHT_FAVOR_OLDER) and rng.random() < 0.5:
        return first
    return pick(first, rng.randint(1, ceiling))


@dataclass
class DrawResult:
    info: CollageInfo | None = None
    reason: str = ""  # why the draw ended without a collage, as a sentence for the user
    lookups: int = 0
    skipped_unknown_size: int = 0
    ceiling_warning: bool = False
    ceiling: int = 0
    raised_ceiling: bool = False


@dataclass
class _CacheEntry:
    info: CollageInfo | None
    miss_reason: str | None = None


@dataclass
class CollageDrawer:
    """Session state for one tracker: the metadata of every collage looked up.

    The cache means changing a filter or drawing again never requests the same ID
    twice. ``load_notes`` fills it with what earlier sessions looked up.
    """

    tracker_key: str
    store: PreferencesStore
    rng: random.Random = field(default_factory=random.Random)
    attempt_cap: int = ATTEMPT_CAP
    cache: dict[int, _CacheEntry] = field(default_factory=dict)
    base_url: str = ""

    def load_notes(self, ceiling: int) -> None:
        now = response_cache.now()
        for collage_id, saved, text in response_cache.collage_notes(self.base_url):
            try:
                note = json.loads(text)
                entry = _CacheEntry(CollageInfo(**note["info"]) if note["info"] else None, note["miss_reason"])
            except (ValueError, KeyError, TypeError):
                continue  # from another version: look it up again
            if entry.miss_reason != DELETED:
                if not 0 <= now - saved <= NOTE_SECONDS:
                    continue
                if entry.info is None and collage_id > ceiling:
                    continue  # the user lowered the highest ID: it may exist by now
            self.cache[collage_id] = entry

    def _save_note(self, collage_id: int, entry: _CacheEntry, ceiling: int) -> None:
        """Save a lookup, unless the ID is missing above the ceiling: nobody has made that collage yet."""
        missing = entry.miss_reason in NOT_FOUND and collage_id <= ceiling
        if entry.info is not None or entry.miss_reason == DELETED or missing:
            response_cache.save_collage_note(self.base_url, collage_id, json.dumps(without_private_fields(asdict(entry))))

    def _candidates(self, mode: DrawMode, ceiling: int) -> Iterator[int]:
        """The IDs to look at, in order. A walk always starts from its beginning: draw()
        passes over handled and cached IDs without a request, so it resumes by itself."""
        if mode in RANDOM_MODES:
            while True:
                yield pick_random_id(mode, ceiling, self.rng)
        if mode is DrawMode.OLDEST_FIRST:
            yield from range(1, ceiling + 1)
            return
        # TRY_NEWER: up until MISS_STREAK missing IDs in a row, then down from the highest
        highest = candidate = ceiling
        while candidate - highest < MISS_STREAK:
            candidate += 1
            yield candidate
            entry = self.cache.get(candidate)
            if entry is None or entry.info is not None:  # no entry: a handled collage
                highest = candidate
        yield from range(highest, 0, -1)

    async def _lookup(self, adapter: Any, collage_id: int) -> _CacheEntry:
        # RED's showonlygroups drops torrent details (about a third of the bytes)
        # and, checked live, still returns torrentgroups, pages and totalGroups,
        # so it is always safe for a draw. OPS is not documented to take it.
        show_only = behaves_as(self.tracker_key) == "red"
        try:
            payload = await adapter.get_collage(collage_id, show_only_groups=show_only)
        except aiohttp.ClientResponseError as exc:
            if exc.status in MISS_HTTP_STATUSES:
                return _CacheEntry(None, f"HTTP {exc.status}")
            raise
        classified = classify_payload(payload, collage_id)
        if isinstance(classified, str):
            return _CacheEntry(None, classified)
        return _CacheEntry(classified)

    def _accept(self, info: CollageInfo, filters: DrawFilters) -> bool | None:
        """Whether to offer this collage. None: the size filter needs a count it does not have."""
        if info.category_id == ARTISTS_CATEGORY_ID:
            return False  # an artist collage holds artists, not albums
        if info.album_count == 0:
            return False  # empty: nothing to scan or preview
        if filters.category_ids is not None and info.category_id not in filters.category_ids:
            return False  # includes an unknown category
        if filters.min_albums is None:
            return True
        return None if info.album_count is None else info.album_count > filters.min_albums

    async def draw(
        self,
        adapter: Any,
        mode: DrawMode,
        filters: DrawFilters,
        ceiling: int,
        on_lookup: Callable[[int, int | None, "_CacheEntry"], None] | None = None,
    ) -> DrawResult:
        """Draw one collage. on_lookup(candidate_id, lookups_so_far, entry) is called
        for each ID that is new in this session, so a slow, paced draw can show
        progress. lookups_so_far is None if a saved answer made a lookup unnecessary."""
        handled = self.store.handled_ids(self.tracker_key)
        result = DrawResult(ceiling=ceiling)
        random_mode = mode in RANDOM_MODES
        unknown_size: set[int] = set()  # a draw can meet the same cached collage again
        streak = 0
        rerolls = 0

        for candidate in self._candidates(mode, ceiling):
            if random_mode and rerolls > LOCAL_REROLL_BOUND:
                result.reason = "Almost every ID in range is already handled or rejected."
                return result
            if candidate in handled:
                rerolls += 1
                continue

            entry = self.cache.get(candidate)
            from_cache = entry is not None
            if entry is None:
                if result.lookups >= self.attempt_cap:
                    result.reason = f"No matching collage found within {result.lookups} lookups."
                    return result
                saved_answers = response_cache.hits
                entry = await self._lookup(adapter, candidate)
                self.cache[candidate] = entry
                self._save_note(candidate, entry, result.ceiling)
                called = response_cache.hits == saved_answers
                result.lookups += called
                if on_lookup is not None:
                    on_lookup(candidate, result.lookups if called else None, entry)
            else:
                rerolls += 1

            info = entry.info
            if info is None:  # a miss (deleted, hidden, missing)
                if not from_cache:
                    streak += 1
                    if random_mode and streak >= MISS_STREAK:
                        result.ceiling_warning = True
                continue

            streak = 0
            if candidate > result.ceiling:
                # A valid collage above the ceiling moves it up even when a
                # filter then rejects it, so a later session starts above it.
                if self.store.raise_ceiling_if_higher(self.tracker_key, candidate):
                    result.raised_ceiling = True
                result.ceiling = candidate

            accepted = self._accept(info, filters)
            if accepted:
                result.info = info
                return result
            if accepted is None:
                unknown_size.add(candidate)
                result.skipped_unknown_size = len(unknown_size)

        end = "newest known" if mode is DrawMode.OLDEST_FIRST else "oldest"
        result.reason = f"Reached the {end} collage."
        return result
