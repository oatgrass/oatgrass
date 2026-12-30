"""Tiered search and confidence scoring for one wanted line.

Tiers go from precise to broad and stop as soon as a hit is confident enough,
so a clean line costs one API call and only odd lines pay for more:

1. exact      artistname + groupname as written (entities unescaped, lowercased)
2. smart      distinctive words only: stopwords, "&"/"and"/"et", "Vol."/"Volume" dropped
3. trimmed    album without "(Remastered)", "[Live]", ": subtitle", and without numbers
4. album      groupname alone; the artist is matched locally (artist spelled differently)
5. anywhere   artist + album words as a plain searchstr
6. artist     artistname alone; the album is matched locally (album spelled differently)

A line with no " - " is searched as a plain searchstr, smart, then trimmed.
Queries identical to one already sent are skipped.

Gazelle's search index ignores words shorter than 2 characters, so a field
with no longer word ("U", "@") is never sent: an album like that is found by
searching the artist alone, and an artist like that by the album alone.
``interpretation_warnings`` says so, and flags names whose symbols the search
splits ("JOHN$ON" is read as "john on").
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Protocol

from oatgrass.search.resilience import music_search_results
from oatgrass.text import spelling_similarity
from oatgrass.titles import same_series_part, without_edition, without_release_year

from .intake import Wanted
from .normalize import canonical, compare_tokens, fold, numbers, search_form, strip_artist_tag, trim_title

# Stop searching once a hit is at least this confident.
STOP_CONFIDENCE = 90
# Below this a hit is not reported at all.
DEFAULT_MIN_CONFIDENCE = 60
# A hit's title must agree at least this well (0..1) with the wanted one. The right
# artist alone is half of the confidence, so the artist's other albums would pass without it.
MIN_TITLE_AGREEMENT = 0.65
# How well "Nevermind (Deluxe Edition)" agrees with "Nevermind (Remastered)".
OTHER_EDITION_AGREEMENT = 0.95
# Other hits within this many points of the best are reported too (ambiguous lines).
NEAR_BEST_POINTS = 5
MAX_URLS = 10
# Gazelle's search index (Sphinx min_word_len) skips shorter words.
MIN_SEARCH_WORD = 2
# Symbols the search splits a word at, when they sit inside it: "JOHN$ON", "P!nk".
# Hyphens, slashes, dots and apostrophes are left out: splitting at them is
# routine ("Jay-Z", "hard/SWEET", "R.E.M.") and not worth a warning.
_INNER_SYMBOL_RE = re.compile(r"[^\W_][$@#%*+!?=~^|<>]+[^\W_]")
_EDGE_PUNCTUATION = "\"'()[]{}<>,.;:!?*\u2018\u2019\u201c\u201d"


class SearchClient(Protocol):
    async def search(self, **params: Any) -> dict[str, Any]: ...


@dataclass
class Hit:
    group_id: int
    artist: str
    title: str
    year: object
    confidence: int
    tier: str


@dataclass
class Finding:
    wanted: Wanted
    hits: list[Hit] = field(default_factory=list)  # reported hits, best first
    best: int = 0
    tiers_tried: list[str] = field(default_factory=list)
    # Volumes left when the line's allowance ran out
    unsearched: list[str] = field(default_factory=list)
    max_tiers: int | None = None  # that allowance, to say so
    tier_limit_reached: bool = False
    is_volume: bool = False  # one volume of the line's range

    @property
    def found(self) -> bool:
        return bool(self.hits)


# --------------------------------------------------------------------------- scoring


def similarity(wanted: list[str], found: list[str], *, allow_contained: bool = False) -> float:
    """0..1 agreement between two canonical token lists."""
    if not wanted or not found:
        return 0.0
    if wanted == found:
        score = 1.0
    elif sorted(wanted) == sorted(found):
        score = 0.97  # same words, other order
    elif allow_contained and (set(wanted) <= set(found) or set(found) <= set(wanted)):
        # "Abbey Road" vs "Abbey Road Remastered": an edition suffix, not a different album.
        short, long_ = sorted((len(set(wanted)), len(set(found))))
        score = 0.85 + 0.1 * (short / long_)
    else:
        score = spelling_similarity(" ".join(wanted), " ".join(found))
    # "Vol. 1" and "Vol. 2" look nearly identical as text but are different releases:
    # conflicting numbers mean no match on this field at all.
    want_n, found_n = numbers(wanted), numbers(found)
    if want_n and found_n and want_n != found_n:
        score = 0.0
    return score


def title_agreement(wanted: str, found: str) -> float:
    """0..1 agreement between two titles. Another edition is almost the same; another part of a series is not at all."""
    wanted = without_release_year(wanted, found)
    ours, theirs = compare_tokens(wanted), compare_tokens(found)
    if not ours and not theirs:  # "( )" has no words
        return float(fold(wanted).replace(" ", "") == fold(found).replace(" ", ""))
    if ours and ours == theirs:
        return 1.0
    if not same_series_part(wanted, found):
        return 0.0
    ours, theirs = compare_tokens(without_edition(wanted)), compare_tokens(without_edition(found))
    return min(OTHER_EDITION_AGREEMENT, similarity(ours, theirs, allow_contained=True))


def _artist_candidates(result: dict) -> list[str]:
    """Every way this result names its artist: the summary field, each credited name, all of them joined."""
    names: list[str] = []
    summary = str(result.get("artist") or "")
    if summary:
        names += [summary, strip_artist_tag(summary)]
    credited: list[str] = []
    for torrent in result.get("torrents") or []:
        if not isinstance(torrent, dict):
            continue
        for artist in torrent.get("artists") or []:
            name = artist.get("name") if isinstance(artist, dict) else None
            if name and name not in credited:
                credited.append(str(name))
        if credited:
            break
    names += credited
    names += [strip_artist_tag(n) for n in credited]
    if len(credited) > 1:
        names.append(" & ".join(credited))
    return [n for n in dict.fromkeys(names) if n]


def _without_artist(line: list[str], artists: list[str]) -> list[list[str]]:
    """What a line without " - " says besides an artist it names; that must be a title."""
    rests = []
    for artist in artists:
        words = set(compare_tokens(artist))
        rest = [t for t in line if t not in words]
        if words and words <= set(line) and rest:
            rests.append(rest)
    return rests


def score_result(wanted: Wanted, result: dict) -> int:
    """Confidence 0..100 that ``result`` is what ``wanted`` names; 0 for another title."""
    title = str(result.get("groupName") or "")
    artists = _artist_candidates(result)
    if wanted.album is None:
        line = compare_tokens(wanted.artist)
        rests = _without_artist(line, artists)
        if rests and max(title_agreement(" ".join(rest), title) for rest in rests) < MIN_TITLE_AGREEMENT:
            return 0
        best = max(similarity(line, compare_tokens(f"{a} {title}"), allow_contained=True) for a in artists or [""])
        best = max(best, similarity(line, compare_tokens(title), allow_contained=True) * 0.9)
        return round(100 * best)
    want_artist = compare_tokens(wanted.artist)
    if want_artist:
        artist_score = max((similarity(want_artist, compare_tokens(a)) for a in artists), default=0.0)
    else:  # a name with no letters or digits ("@"): only the same symbols as written count
        artist_score = 1.0 if any(fold(a) == fold(wanted.artist) for a in artists) else 0.0
    album_score = title_agreement(wanted.album, title)
    if album_score < MIN_TITLE_AGREEMENT:
        return 0
    return round(100 * (0.5 * artist_score + 0.5 * album_score))


# --------------------------------------------------------------------------- tiers


def searchable(text: str | None) -> bool:
    """True if the tracker can search ``text``: at least one word of 2+ characters."""
    return any(len(word) >= MIN_SEARCH_WORD for word in canonical(text or "").split())


def build_queries(wanted: Wanted) -> list[tuple[str, dict[str, str]]]:
    queries: list[tuple[str, dict[str, str]]] = []

    def add(label: str, **params: str) -> None:
        params = {k: v.strip() for k, v in params.items() if v and v.strip()}
        if params:
            queries.append((label, params))

    if wanted.album is None:
        if searchable(wanted.artist):
            add("exact", searchstr=fold(wanted.artist))
            add("smart", searchstr=search_form(wanted.artist))
            add("trimmed", searchstr=search_form(trim_title(wanted.artist), keep_numbers=False))
        return queries

    artist_ok, album_ok = searchable(wanted.artist), searchable(wanted.album)
    artist_raw, album_raw = fold(wanted.artist), fold(wanted.album)
    artist_smart = search_form(strip_artist_tag(wanted.artist))
    album_smart = search_form(wanted.album)
    album_trim = search_form(trim_title(wanted.album), keep_numbers=False)
    if artist_ok and album_ok:
        add("exact", artistname=artist_raw, groupname=album_raw)
        add("smart", artistname=artist_smart, groupname=album_smart)
        add("trimmed", artistname=artist_smart, groupname=album_trim)
        add("album", groupname=album_smart)
        add("anywhere", searchstr=f"{artist_smart} {album_trim}")
        add("artist", artistname=artist_smart)
    elif artist_ok:  # the title is too short to search: list the artist, match the title locally
        add("artist", artistname=artist_raw)
        add("artist smart", artistname=artist_smart)
    elif album_ok:  # the artist is unsearchable: search the title, match the artist locally
        add("album", groupname=album_raw)
        add("album smart", groupname=album_smart)
        add("album trimmed", groupname=album_trim)
    return queries


def _unsearchable_reason(text: str) -> str:
    if not canonical(text):
        return "has no letters or digits to search"
    return f"is too short to search ({MIN_SEARCH_WORD}-character minimum)"


def interpretation_warnings(wanted: Wanted) -> list[str]:
    """What searching changes about this line, when it could change the result."""
    warnings: list[str] = []
    for text in (wanted.artist, wanted.album):
        for word in (text or "").split():
            core = word.strip(_EDGE_PUNCTUATION)
            if _INNER_SYMBOL_RE.search(core):
                warnings.append(f"`{core}` read as `{canonical(core)}`")
    if wanted.album is None:
        if not searchable(wanted.artist):
            warnings.append(f"`{wanted.artist}` {_unsearchable_reason(wanted.artist)}; not searched")
        return warnings
    artist_ok, album_ok = searchable(wanted.artist), searchable(wanted.album)
    if artist_ok and not album_ok:
        warnings.append(
            f"title `{wanted.album}` {_unsearchable_reason(wanted.album)}; "
            "searched for the artist only"
        )
    elif album_ok and not artist_ok:
        warnings.append(
            f"artist `{wanted.artist}` {_unsearchable_reason(wanted.artist)}; "
            "searched for the album only"
        )
    elif not artist_ok and not album_ok:
        warnings.append("neither artist nor title can be searched; not searched")
    return warnings


async def find(
    client: SearchClient,
    wanted: Wanted,
    *,
    min_confidence: int = DEFAULT_MIN_CONFIDENCE,
    max_tiers: int | None = None,
    on_tier: Callable[[str], None] | None = None,
) -> Finding:
    finding = Finding(wanted=wanted)
    by_group: dict[int, Hit] = {}
    sent: set[tuple[tuple[str, str], ...]] = set()
    for label, params in build_queries(wanted):
        key = tuple(sorted(params.items()))
        if key in sent:
            continue
        if max_tiers is not None and len(sent) >= max_tiers:
            finding.tier_limit_reached = True
            break
        sent.add(key)
        finding.tiers_tried.append(label)
        if on_tier is not None:
            on_tier(label)
        payload = await client.search(**params)
        for result in music_search_results(payload):
            try:
                group_id = int(result.get("groupId") or 0)
            except (TypeError, ValueError):
                continue
            if not group_id:
                continue
            confidence = score_result(wanted, result)
            previous = by_group.get(group_id)
            if previous is None or confidence > previous.confidence:
                by_group[group_id] = Hit(
                    group_id=group_id,
                    artist=str(result.get("artist") or ""),
                    title=str(result.get("groupName") or ""),
                    year=result.get("groupYear"),
                    confidence=confidence,
                    tier=label,
                )
        if by_group and max(h.confidence for h in by_group.values()) >= STOP_CONFIDENCE:
            break

    ranked = sorted(by_group.values(), key=lambda h: (-h.confidence, h.group_id))
    if ranked and ranked[0].confidence >= min_confidence:
        finding.best = ranked[0].confidence
        floor = max(min_confidence, finding.best - NEAR_BEST_POINTS)
        finding.hits = [h for h in ranked if h.confidence >= floor][:MAX_URLS]
    return finding


# --------------------------------------------------------------------------- volume ranges

# "Vol. 1–3", "Volume 1-3", "Vols. 2 - 4", "(V.1-3)". Keeps the prefix as written.
_VOLUME_RANGE_RE = re.compile(
    r"(?P<prefix>\b(?:vol(?:ume)?s?\.?|v\.)\s*)(?P<start>\d+)\s*[-\u2013\u2014~]\s*(?P<end>\d+)\b",
    re.IGNORECASE,
)
MAX_RANGE_VOLUMES = 10


def expand_volume_range(wanted: Wanted) -> list[Wanted]:
    """``X - Live, Vol. 1–3`` -> one Wanted per volume (Vol. 1, Vol. 2, Vol. 3); [] if no range."""
    if not wanted.album:
        return []
    match = _VOLUME_RANGE_RE.search(wanted.album)
    if not match:
        return []
    start, end = int(match.group("start")), int(match.group("end"))
    if not (start < end and end - start < MAX_RANGE_VOLUMES):
        return []
    prefix = re.sub(r"(?i)^(vol)s", r"\1", match.group("prefix"))  # "Vols. 1-3" -> "Vol. 2"
    expanded = []
    for number in range(start, end + 1):
        album = wanted.album[: match.start()] + f"{prefix}{number}" + wanted.album[match.end():]
        expanded.append(replace(wanted, album=album, label=f"{wanted.artist} - {album}"))
    return expanded


async def find_all(
    client: SearchClient, wanted: Wanted, *, max_tiers: int | None = None, **kwargs: Any
) -> list[Finding]:
    """Search one input line; a volume range that is not itself found is searched volume by volume.

    ``max_tiers`` is the allowance of the whole line, volumes included. Volumes it
    doesn't reach are named in the first Finding's ``unsearched``.
    """
    whole = await find(client, wanted, max_tiers=max_tiers, **kwargs)
    volumes = expand_volume_range(wanted)
    if not volumes or whole.best >= STOP_CONFIDENCE:
        return [whole]
    left = None if max_tiers is None else max_tiers - len(whole.tiers_tried)
    findings: list[Finding] = []
    unsearched: list[str] = []
    for volume in volumes:
        if left is not None and left <= 0:
            unsearched.append(volume.album or volume.label)
            continue
        finding = await find(client, volume, max_tiers=left, **kwargs)
        finding.is_volume = True
        if left is not None:
            left -= len(finding.tiers_tried)
        findings.append(finding)
    findings = findings or [whole]  # no volume was searched: the line's own answer stands
    findings[0].unsearched, findings[0].max_tiers = unsearched, max_tiers
    return findings
