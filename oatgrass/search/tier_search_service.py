"""5-tier search coordinator for edition-aware search."""

from __future__ import annotations

import re
from html import unescape
from typing import NamedTuple, Optional, Sequence
from difflib import SequenceMatcher

from oatgrass.ledger import ledger
from oatgrass.search.gazelle_client import GazelleServiceAdapter
from oatgrass.search.parsers import int_or_none, main_artists
from oatgrass.search.resilience import group_and_torrents, music_search_results
from oatgrass.text import fold, plain, words_of
from oatgrass.titles import STOPWORDS, TitleMatch, compare_titles, names_agree

# OPS lets an artist name carry a trailing tag: "Nirvana (4)", "Nirvana (UK)",
# "Nirvana (band)". Other trackers never have it, so for an OPS-sourced name any
# trailing parenthetical is removed before searching them.
_OPS_ARTIST_SUFFIX_RE = re.compile(r"\s*\([^()]+\)\s*$")
# Added to a returned hit so callers can show which tier found it.
FOUND_BY_TIER_KEY = "_oatgrass_found_by_tier"
# Added to a returned hit whose title may be another album's: "check by hand", not a match.
UNSURE_TITLE_KEY = "_oatgrass_unsure_title"
OTHER_CREDIT_KEY = "_oatgrass_other_credit"
VERSION_INDICATORS = {"deluxe", "demo", "demos", "remaster", "remastered", "expanded", "edition", "anniversary", "special", "bonus", "live", "outtakes"}
RELEASE_TYPE_BONUS = 5.0
MEDIA_BONUS = 3.0
COMPILATION_INDICATORS = {"collection", "compilation", "greatest", "hits", "best", "anthology"}

# A source gives the release type as a number, a search result as a name. These numbers
# mean the same on every supported tracker.
_RELEASE_TYPES = {"1": "album", "3": "soundtrack", "5": "ep", "6": "anthology", "7": "compilation", "9": "single", "11": "live album"}
_FULL_LENGTH = {"album", "soundtrack", "anthology", "compilation"}
# "The Wall (EP)", "The Wall [EP]", "The Wall EP", "The Wall - E.P."
_EP_RE = re.compile(r"(?:\s+-)?\s+[(\[]?e\.?p\.?[)\]]?\s*$", re.IGNORECASE)


def without_ep(title: str) -> Optional[str]:
    """The title without its trailing "EP", or None if it has none."""
    base = _EP_RE.sub("", title)
    return base if base != title and base.strip() else None


def _says_ep(title: str) -> bool:
    return without_ep(unescape(title)) is not None


def _release_types(value: object) -> set[str]:
    """Lowercased names; empty when unknown. Several may be joined: "Compilation, Album"."""
    names = (part.strip().lower() for part in str(value or "").split(","))
    return {_RELEASE_TYPES.get(name, name) for name in names} - {"", "0", "unknown"}


def _is_the_other_one(hit: dict, album: str, release_type: object) -> bool:
    """"The Wall" and "The Wall (EP)" can both exist. True when one title says EP, the other
    doesn't, and the other's release type is a full-length one. A single, a remix or a demo may be
    the same record: trackers often disagree on those."""
    wanted_ep = _says_ep(album)
    if wanted_ep == _says_ep(str(hit.get("groupName") or "")):
        return False
    other = _release_types(hit.get("releaseType") if wanted_ep else release_type)
    return bool(other & _FULL_LENGTH) and "ep" not in other


def _normalize_text(text: str) -> str:
    text = text.lower()
    text = re.sub(r'[^a-z0-9\s]', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def _remove_stopwords(text: str) -> str:
    words = text.split()
    return " ".join(w for w in words if w not in STOPWORDS)


def _remove_volume_indicators(text: str) -> str:
    text = re.sub(r'\bvol(?:ume)?\s*[0-9ivxlcdm]+\b', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def _loose(text: str, *, volumes: bool = True) -> str:
    """Text for tier 3 and 4 searches. If the clean-up would leave nothing, as with a non-Latin name or
    "Volume 1", the last form that still says something: an empty name would search for anything."""
    words = _normalize_text(text)
    if not words:
        return " ".join(text.lower().split())
    words = _remove_stopwords(words) or words
    return words if volumes else _remove_volume_indicators(words) or words


def _strip_leading_article(text: str) -> str:
    return re.sub(r"^(?:the|a|an)\s+", "", text, flags=re.IGNORECASE).strip()


def _score_result(
    result: dict,
    query_artist: str,
    query_album: str,
    query_year: Optional[int | str],
    query_release_type: Optional[int | str],
    query_media: Optional[str],
    artists: list[str],
) -> float:
    """Score a search result by how well it matches the query.

    Release type and media are only tie-breakers, applied locally: sending them
    to the tracker would trim each group's torrent list to the media asked for.
    """
    score = 0.0
    result_artist = result.get("artist", "")
    result_album = result.get("groupName", "")
    result_year = int_or_none(result.get("groupYear"))
    query_year_value = int_or_none(query_year)

    if len(artists) > 1:  # the tracker shows "Various Artists", or one of them
        ours = [_artist_form(name) for name in artists]
        score += _count_shared(ours, result) / max(len(ours), len(_main_artists(result)), 1) * 40
    elif result_artist and query_artist:
        score += SequenceMatcher(None, result_artist.lower(), query_artist.lower()).ratio() * 40

    if result_album:
        if _release_types(query_release_type) and _release_types(result.get("releaseType")):
            # The types tell an EP from an album, so an "EP" in one title only is no difference.
            result_album = without_ep(result_album) or result_album
            query_album = without_ep(query_album) or query_album
        score += SequenceMatcher(None, result_album.lower(), query_album.lower()).ratio() * 40
        result_words = set(result_album.lower().split())
        query_words = set(query_album.lower().split())
        extra_words = result_words - query_words
        if extra_words & VERSION_INDICATORS:
            score -= 15
        if extra_words & COMPILATION_INDICATORS:
            score -= 60

    if query_year_value is not None and result_year is not None:
        year_delta = abs(result_year - query_year_value)
        if year_delta == 0:
            score += 20
        elif year_delta == 1:
            score += 15
        elif year_delta <= 2:
            score += 10

    if _release_types(query_release_type) & _release_types(result.get("releaseType")):
        score += RELEASE_TYPE_BONUS
    if query_media:
        wanted = str(query_media).strip().lower()
        torrents = result.get("torrents")
        if isinstance(torrents, list) and any(
            isinstance(t, dict) and str(t.get("media") or "").strip().lower() == wanted for t in torrents
        ):
            score += MEDIA_BONUS

    return score


def _compare_form(text: str, *, strip_tag: bool = False) -> str:
    """Lowercased, entity-free, optionally without a trailing "(N)" tag, for comparing names."""
    text = fold(text)
    if strip_tag:
        text = _OPS_ARTIST_SUFFIX_RE.sub("", text).strip() or text
    words = words_of(text)
    return " ".join(w for w in words if w not in STOPWORDS) or " ".join(words)


# Gazelle's words between names, on OPS and RED. "under" and "conducted by" come before a conductor.
_JOINED_RE = re.compile(
    r"\s*(?:,|&|/|\+|\band\b|\bwith\b|\bfeat(?:uring)?\b\.?|\bvs\b\.?"
    r"|\b(?:performed|conducted|arranged) by\b|\bunder\b)\s*"
)
# Gazelle's own label for three or more names in one role. It is never a credited artist.
_LABEL_RE = re.compile(r"various (?:artists|djs|composers|conductors|arrangers)")


def _artist_form(name: object) -> str:
    return _compare_form(plain(name), strip_tag=True)


def _main_artists(hit: dict) -> list[str]:
    """All main artists of an album in a search reply. Every torrent repeats the same list."""
    torrents = hit.get("torrents")
    # ``_with_details`` puts them in the hit
    for row in (hit, *(torrents if isinstance(torrents, list) else ())):
        artists = row.get("artists") if isinstance(row, dict) else None
        if isinstance(artists, list) and (names := [_artist_form(a["name"]) for a in artists if isinstance(a, dict) and a.get("name")]):
            return names
    return []


def _shown_artists(hit: dict) -> list[str]:
    """The names in the line the tracker shows for the artist: also a DJ, composer or conductor, but no label."""
    parts = _JOINED_RE.split(fold(plain(hit.get("artist"))))
    return [form for part in parts if (form := _artist_form(part)) and not _LABEL_RE.fullmatch(part)]


def _count_shared(ours: list[str], hit: dict) -> int:
    theirs = _main_artists(hit) + _shown_artists(hit)
    return sum(any(names_agree(name, other) for other in theirs) for name in ours)


def _years_agree(hit: dict, query_year: Optional[int | str]) -> Optional[bool]:
    """None if either year is unknown."""
    ours, theirs = int_or_none(query_year), int_or_none(hit.get("groupYear"))
    return abs(ours - theirs) <= 1 if ours and theirs else None


def _title_of(
    hit: dict, query_album: str, query_year: Optional[int | str], query_release_type: object
) -> TitleMatch:
    types = _release_types(query_release_type), _release_types(hit.get("releaseType"))
    live = {"live album" in names for names in types if names}
    live_agrees = None if live == {False} or not all(types) else len(live) == 1
    return compare_titles(query_album, str(hit.get("groupName") or ""), _years_agree(hit, query_year), live_agrees)


async def _with_details(client: GazelleServiceAdapter, hit: dict, album: str) -> dict:
    """The hit, with the artists, year and release type read from the album's own page if the search left them out.

    Only for a title that may be the right one, and the type only if one title says "EP". An empty field is an
    answer: nobody is credited.
    """
    title = str(hit.get("groupName") or "")
    says_who = hit.get("artist") is not None or _main_artists(hit)
    says_type = "releaseType" in hit or _says_ep(title) == _says_ep(album)
    if says_who and says_type and hit.get("groupYear") is not None:
        return hit
    if compare_titles(album, title, years_agree=True, live_agrees=True) is TitleMatch.OTHER:
        return hit
    group_id = hit["groupId"]
    group, _torrents = group_and_torrents(await client.get_group(group_id), "Target group", group_id, hit.get("torrents"))
    names = main_artists(group)
    if group.get("year") is None or not (says_who or names):
        raise ValueError(f"Target group: the tracker doesn't say who made album {group_id}, or when")
    found = {"groupYear": group["year"], "releaseType": hit.get("releaseType") or group.get("releaseType")}
    if not says_who:
        found |= {"artist": " & ".join(names), "artists": [{"name": name} for name in names]}
    return {**hit, **found}


def _is_adequate(hit: dict, artists: list[str], query_year: Optional[int | str] = None) -> bool:
    """Is the hit by the artist that was asked for? ``artists``: all of the source's main artists.

    An album with three or more main artists is shown as "Various Artists", so the names are compared, not that
    label. One shared name out of several is weak evidence, since "Greatest Hits" by many can include anyone: then the
    year must agree too.
    """
    ours = [_artist_form(name) for name in artists]
    if len(ours) == 1 and names_agree(ours[0], _artist_form(hit.get("artist"))):
        return True
    shared, theirs = _count_shared(ours, hit), len(_main_artists(hit) or _shown_artists(hit))
    if shared == len(ours) == theirs or (shared >= 2 and shared * 2 >= min(len(ours), theirs)):
        return True
    return shared > 0 and bool(_years_agree(hit, query_year))


def _has_latin(text: str) -> bool:
    return any("a" <= ch <= "z" for ch in text)


def _is_same_album_credited_otherwise(hit: dict, artists: list[str], query_year: Optional[int | str]) -> bool:
    """Is a hit with the right title that album, under an artist written another way? Used only if no search finds both.

    A joint name that includes ours counts whatever the year. A partly shared name ("Miles Davis Quintet"), names in
    another script, or no names at all also need the year. The hit alone proves little: the tracker finds an
    album if all the words occur among its credited names, even in the names of different people.
    """
    ours, theirs = [_artist_form(name) for name in artists], _main_artists(hit) or _shown_artists(hit)
    if len(theirs) <= 2 and _count_shared(ours, hit):
        return True
    if not _years_agree(hit, query_year):
        return False
    if not theirs:
        return True
    part_shared = len(theirs) <= 2 and any(set(a.split()) & set(b.split()) for a in ours for b in theirs)
    return part_shared or {_has_latin(a) for a in ours}.isdisjoint(_has_latin(b) for b in theirs)


class _Query(NamedTuple):
    label: str
    artist: str
    album: str
    # Accept this title alone, and keep no near miss
    only_title: Optional[str] = None


def _queries(artist: str, album: str, max_tier: int, strip_artist_suffix: bool) -> list[_Query]:
    """What to ask the tracker, in this order, until an answer has the album."""
    # Tier 1 sends the cleaned query: HTML entities unescaped, a trailing "(N)"
    # disambiguator removed (OPS-sourced names only), lowercased. The raw text can never match better, and
    # a separate lowercase-only tier was pure waste (run108: 17 of 17 empty).
    # Tracker search ignores case; the other two clean-ups do change the query.
    artist_q = unescape(artist).lower()
    if strip_artist_suffix:
        artist_q = _OPS_ARTIST_SUFFIX_RE.sub("", artist_q).strip() or artist.lower()
    has_colon = ":" in album
    album = unescape(album)

    queries = [_Query("tier 1", artist_q, album.lower())]
    if artist_no_article := _strip_leading_article(artist_q):
        queries.append(_Query("tier 1 without article", artist_no_article, album.lower()))
    # Tier 2 used to be the cleaned query; it is now tier 1, so max_tier 2 ends here too.
    if max_tier <= 2:
        return queries

    artist_t3 = _loose(artist_q)
    queries.append(_Query("tier 3", artist_t3, _loose(album, volumes=False)))
    # Tier 3 already asked without the brackets ("wall ep"). The other tracker may leave out "EP".
    if album_no_ep := without_ep(album):
        queries.append(_Query("tier 3 without EP", artist_t3, _loose(album_no_ep, volumes=False), album_no_ep))
    if max_tier == 3 or not has_colon:
        return queries

    left, _colon, right = album.partition(":")
    for label, part in (("tier 4 left of colon", left.strip()), ("tier 4 right of colon", right.strip())):
        if part:
            queries.append(_Query(label, artist_t3, _loose(part, volumes=False)))
    return queries


async def _search_tiers(
    client: GazelleServiceAdapter,
    artist: str,
    album: str,
    year: Optional[int | str],
    release_type: Optional[int],
    media: Optional[str],
    max_tier: int,
    strip_artist_suffix: bool,
    other_artists: Sequence[str],
    trace: dict,
) -> Optional[dict]:
    """The work of ``search_with_tiers``. ``trace`` learns the number of searches, and the label of the one that found the hit.

    A hit counts only if its artist and album both agree. The right title under an artist
    credited another way, or else a title that may be another album's, is remembered in
    ``weak`` (best score only), and the next tier is tried.
    """
    if max_tier < 1 or max_tier > 4:
        raise ValueError("max_tier must be between 1 and 4")
    if not (album or "").strip():  # any album by the artist would seem to match
        raise ValueError("The source album has no title, so it can't be searched for")

    weak: dict = {}
    asked: set[tuple[str, str]] = set()
    artists = list(dict.fromkeys([artist, *other_artists]))

    def score_of(hit: dict) -> float:
        return _score_result(hit, artist, album, year, release_type, media, artists)

    for query in _queries(artist, album, max_tier, strip_artist_suffix):
        if (query.artist, query.album) in asked:
            continue  # the clean-up changed nothing: the same search again
        asked.add((query.artist, query.album))
        # The year is never sent to the tracker. Measured on run112 (OPS collage to RED):
        # for albums where the year-filtered tier 1 found nothing, the same name without
        # the year hit on the first try 4 times out of 5, and the group's year on the
        # tracker was exactly the one asked for. The filter evidently does not mean "group
        # year". The year still ranks results locally (_score_result), which is what it
        # is good for. Release type and medium are not sent either: they only break ties there.
        results = await client.search(
            artistname=query.artist, groupname=query.album, year=None, release_type=None, media=None
        )
        trace["searches"] = trace.get("searches", 0) + 1
        hits = [await _with_details(client, hit, album) for hit in music_search_results(results)]
        hits = [hit for hit in hits if not _is_the_other_one(hit, album, release_type)]
        if query.only_title:
            titles = (unescape(str(hit.get("groupName") or "")) for hit in hits)
            hits = [
                hit for hit, title in zip(hits, titles)
                # Not merely contained
                if names_agree(_compare_form(query.only_title), _compare_form(without_ep(title) or title))
            ]
        titles = [(hit, _title_of(hit, album, year, release_type)) for hit in hits]
        named = [hit for hit, title in titles if title is TitleMatch.SAME]
        if right := [hit for hit in named if _is_adequate(hit, artists, year)]:
            trace["label"] = query.label
            return max(right, key=score_of)
        if query.only_title:
            continue
        near = [hit for hit in named if _is_same_album_credited_otherwise(hit, artists, year)]
        if unsure := not near:
            near = [hit for hit, title in titles if title is TitleMatch.UNSURE and _is_adequate(hit, artists, year)]
        if not near:
            continue
        best = max(near, key=score_of)
        score = (not unsure, score_of(best))
        if not weak or score > weak["score"]:
            flag = UNSURE_TITLE_KEY if unsure else OTHER_CREDIT_KEY
            weak.update(score=score, hit={**best, flag: True}, label=query.label)

    if weak:
        trace["label"] = weak["label"]
        return weak["hit"]
    return None


async def search_with_tiers(
    client: GazelleServiceAdapter,
    artist: str,
    album: str,
    year: Optional[int | str],
    release_type: Optional[int] = None,
    media: Optional[str] = None,
    max_tier: int = 4,
    strip_artist_suffix: bool = False,
    ledger_variant: bool = False,
    other_artists: Sequence[str] = (),
) -> Optional[dict]:
    """Search using a tiered strategy, return best match or None.

    Returns the first hit whose artist and album both agree. If no tier has one, the same
    title under an artist credited another way, if any was seen. Failing that, an album whose
    title may mean another one, marked with ``UNSURE_TITLE_KEY``: the caller must not call it a match.

    ``strip_artist_suffix`` removes a trailing parenthetical tag, such as ``(4)``
    or ``(UK)``, from the artist. Only OPS allows these tags, so pass False when
    the source is not OPS.

    ``other_artists``: the source album's main artists besides ``artist``. They are compared with a hit's, not searched for.

    The run's ledger learns which query found the match and how many tracker searches it took.
    """
    trace: dict = {}
    try:
        result = await _search_tiers(
            client, artist, album, year, release_type, media, max_tier, strip_artist_suffix, other_artists, trace
        )
    except BaseException:
        # The caller retries the whole search and records the outcome then, so only the
        # queries already sent are noted here: the outcome is never counted twice.
        ledger.record_aborted_searches(trace.get("searches", 0))
        raise
    if result:
        # Say which tier found it (a copy: the hit may be the cached reply's own dict).
        match = re.match(r"tier (\d)", str(trace.get("label") or ""))
        if match:
            result = {**result, FOUND_BY_TIER_KEY: int(match.group(1))}
    # The outcome is recorded once, here; a failed attempt records only its queries (above).
    ledger.record_search(
        label=trace.get("label") if result else None,
        searches=trace.get("searches", 0),
        variant=ledger_variant,
    )
    return result
