"""One control for how deep to look and how hard to search.

Oatgrass looks for new **groups**, then new **media**, then new **editions**; an
encoding gap inside media the other tracker already has is the least wanted
result. A scan chooses:

* a **depth**, which results count (``Depth``); and
* an **effort**, how hard to search the other tracker for each album (``Effort``).

Depth costs little to change: groups need only the target search, while media and
editions both need the target group's torrent list (the same calls) and differ
only in which results are kept. So a deeper pass over cached answers is cheap.
"""

from __future__ import annotations

from enum import Enum

LEVEL_GROUP = "group"
LEVEL_MEDIA = "media"
LEVEL_EDITION = "edition"
LEVEL_ENCODING = "encoding"


class Depth(str, Enum):
    GROUPS = "groups"  # albums missing on the other tracker
    MEDIA = "media"  # + media the other tracker's group lacks (CD, vinyl, ...)
    EDITIONS = "editions"  # + editions it lacks (the default)
    ALL = "all"  # + encoding gaps inside media it already has


class Effort(str, Enum):
    QUICK = "quick"  # the artist and album as written, one try each
    STANDARD = "standard"  # + punctuation, stopword and subtitle variations
    THOROUGH = "thorough"  # + Discogs artist-name variants (the default)


_ALLOWED: dict[Depth, frozenset[str]] = {
    Depth.GROUPS: frozenset({LEVEL_GROUP}),
    Depth.MEDIA: frozenset({LEVEL_GROUP, LEVEL_MEDIA}),
    Depth.EDITIONS: frozenset({LEVEL_GROUP, LEVEL_MEDIA, LEVEL_EDITION}),
    Depth.ALL: frozenset({LEVEL_GROUP, LEVEL_MEDIA, LEVEL_EDITION, LEVEL_ENCODING}),
}


def allowed_levels(depth: Depth) -> frozenset[str]:
    return _ALLOWED[depth]


def keep_level(level: str, depth: Depth) -> bool:
    """Keep a candidate at this depth. An untagged candidate is always kept."""
    return not level or level in _ALLOWED[depth]


_LEVEL_DESCRIPTIONS: dict[str, str] = {
    LEVEL_GROUP: "new group",
    LEVEL_MEDIA: "new media",
    LEVEL_EDITION: "new edition",
    LEVEL_ENCODING: "new encoding",
}


def describe_level(level: str) -> str:
    return _LEVEL_DESCRIPTIONS.get(level, level or "unknown level")


def describe_depth_requirement(depth: Depth) -> str:
    """``this run requires media or higher``: what the chosen depth lets through."""
    if depth == Depth.GROUPS:
        return "this run requires a new group"
    floor = {Depth.MEDIA: "media", Depth.EDITIONS: "edition", Depth.ALL: "encoding"}[depth]
    return f"this run requires {floor} or higher"


def describe_beyond_depth(level: str, depth: Depth) -> str:
    """``Skipped: new edition (this run requires media or higher)``."""
    return f"Skipped: {describe_level(level)} ({describe_depth_requirement(depth)})"


def search_flags(depth: Depth, effort: Effort, *, has_discogs_key: bool) -> tuple[bool, bool, bool]:
    """(strict, basic, no_discogs) for the workflow.

    ``basic`` is group-only matching for Groups depth.
    """
    strict = effort == Effort.QUICK
    basic = depth == Depth.GROUPS
    no_discogs = effort != Effort.THOROUGH or not has_discogs_key
    return strict, basic, no_discogs


def effort_for_flags(strict: bool, no_discogs: bool) -> Effort:
    if strict:
        return Effort.QUICK
    return Effort.STANDARD if no_discogs else Effort.THOROUGH


def from_legacy_flags(*, search_groups: bool, no_fallback: bool, no_discogs: bool) -> tuple[Depth, Effort]:
    """Map the older --search-groups / --no-fallback / --no-discogs flags onto the new control."""
    depth = Depth.GROUPS if search_groups else Depth.EDITIONS
    return depth, effort_for_flags(no_fallback, no_discogs)


def parse_depth(text: str) -> Depth | None:
    text = (text or "").strip().lower()
    for depth in Depth:
        if text in {depth.value, depth.value[0]}:
            return depth
    return None


def parse_effort(text: str) -> Effort | None:
    text = (text or "").strip().lower()
    for effort in Effort:
        if text in {effort.value, effort.value[0]}:
            return effort
    return None


def parse_minutes(text: str) -> float | None:
    """Minutes from user text; None for blank or anything not a positive number."""
    try:
        value = float((text or "").strip())
    except ValueError:
        return None
    return value if value > 0 and value == value and value != float("inf") else None
