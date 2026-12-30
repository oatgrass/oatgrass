"""Album titles: which words only name an edition, which numbers name a part of a series, and whether two titles
name the same album. Scan and forage both use this, so they agree on what an edition is."""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from enum import IntEnum
from itertools import accumulate, takewhile
from typing import Optional

from oatgrass.text import fold, spelling_similarity, words_of

ADEQUATE_RATIO = 0.85
SPELLING_RATIO = 0.8
# Left out of comparisons, and of forage's searches. Kept small on purpose: each is spelled several ways or adds nothing.
# "&" isn't a word, so "Love & Hate" is "Love and Hate" only if "and" doesn't count either
STOPWORDS = {"the", "a", "an", "and"}

_NUMBER_WORDS = {word: n for n, word in enumerate(
    "one two three four five six seven eight nine ten eleven twelve".split(), start=1)}
_ROMAN_RE = re.compile(r"(?=[ivx])x{0,3}(?:ix|iv|v?i{0,3})")
_SHORT_FORMS = {"volume": "vol", "part": "pt"}
_VOLUME_WORDS = {"vol", "pt", "episode", "chapter", "book", "no", "number"}

# How many discs an edition has: "2 CD", "2CD", "2xLP", "Two Disc". Not "Vol. 2 CD", nor the album "21" on LP.
_DISCS_RE = re.compile(
    r"(?<=. )(?<!vol )(?<!pt )(?<!no )(?<!episode )(?<!chapter )(?<!book )(?<!number )(?:\d\d?|two|three|four) ?x? ?(?:cd|lp|dis[ck]|vinyl|sacd|dvd)s?\b"
)
_DISCS = "#discs"  # stands for all of these
# Words that name an edition of an album. The weak ones do so only beside a strong one or a year, and a country only
# beside a strong one: "Live in Japan 1990" is a concert.
_EDITION_WORDS = {_DISCS, *(
    "edition remaster remastered remasters reissue reissued deluxe expanded anniversary version bonus ep".split()
)}
_WEAK_EDITION_WORDS = set(
    "special limited super digital digitally stereo mono original complete collector collectors explicit clean "
    "mix cd dvd bluray lp vinyl vinylseven vinylten vinyltwelve web sacd disc disk track tracks box set".split()
)
_ANY_EDITION_WORDS = _EDITION_WORDS | _WEAK_EDITION_WORDS | {"japan", "japanese", "uk", "us"}
_ORDINAL_RE = re.compile(r"\d+(?:st|nd|rd|th)")
# Words that make it another record, not another edition.
_OTHER_RECORD_WORDS = set(
    "live concert vivo unplugged acoustic demo demos outtakes rarities sessions remix remixes remixed instrumental "
    "instrumentals karaoke tribute covers bootleg interview greatest hits best anthology singles".split()
)
# Before one of these, a year set off from the title is the edition's: "(2011 Remaster)". In "Tokyo 1990 Remastered" and
# "1993 Deluxe Edition" it may be the concert's.
_NEW_VERSION_WORDS = {"remaster", "remastered", "remasters", "reissue", "reissued", "mix"}
_CONCERT_WORDS = {"live", "concert", "vivo", "unplugged", "bootleg"}
_LITTLE_WORDS = {"n", "et", "of", "in"}
_GLUED_NUMBER_RE = re.compile(r"([^\W\d_]+)(\d{1,2})")
# Numbers and names that are written in several ways, as one word that names an edition.
_ONE_WORD = (
    (re.compile(r"\bblu[- ]ray\b"), "bluray"),
    (re.compile(r"\b7\s?(?:\"|-?\s?inch\b)"), " vinylseven "),  # the size of a record
    (re.compile(r"\b10\s?(?:\"|-?\s?inch\b)"), " vinylten "),
    (re.compile(r"\b12\s?(?:\"|-?\s?inch\b)"), " vinyltwelve "),
    (re.compile(r"\b(\d+)(?= anniversary\b)"), r"\1th"),
)
_RELEASE_YEAR_RE = re.compile(r"\s*[(\[](?:19|20)\d\d[)\]]\s*$")
_SIZES = {"vinylseven", "vinylten", "vinyltwelve"}
# Words in quotes: 'Symphony No. 7 "Leningrad"', but not what stands between the marks of 7" and 12".
_QUOTED_RE = re.compile(r"(?<![^\s(\[])\"(\S[^\"]*)\"")
# "(24/96)", "[24bit-44.1kHz]": the sound of one rip.
_RESOLUTION_RE = re.compile(r"[(\[]\s*(?:16|24|32)\s*-?(?:bits?)?\s*[-/ ]\s*(?:44|48|88|96|176|192)(?:[.,]\d)?\s*(?:k?hz)?\s*[)\]]")
# What sets a subtitle, a series name or an edition off from the rest of a title.
_TITLE_BREAK_RE = re.compile(r"[:;=()\[\]{}/~|]|\s-|-\s|\.\.\.")

Segments = list[list[str]]


class TitleMatch(IntEnum):
    """How well a found title names the album asked for."""

    OTHER = 0
    UNSURE = 1  # it may be the same album: a person has to look
    SAME = 2


def names_agree(wanted: str, found: str) -> bool:
    """True when two names are the same up to small differences."""
    if not wanted or not found:
        return wanted == found
    return wanted == found or spelling_similarity(wanted, found) >= ADEQUATE_RATIO


def _number(word: str) -> Optional[int]:
    """What a word would be as a number: "2", "two" and "ii" are all 2."""
    if word.isdecimal():
        return int(word)
    if word in _NUMBER_WORDS:
        return _NUMBER_WORDS[word]
    if _ROMAN_RE.fullmatch(word):
        values = [{"i": 1, "v": 5, "x": 10}[ch] for ch in word]
        return sum(-v if v < after else v for v, after in zip(values, values[1:] + [0]))
    return None


def _words(text: str) -> list[str]:
    return words_of(fold(text).replace("'", ""))


def _is_year(word: str) -> bool:
    return len(word) == 4 and word.isdecimal() and word[:2] in ("19", "20")


def _segments(title: str, other: str = "") -> Segments:
    """The words of a title, for comparing, in the segments that its punctuation makes: "Foo (Bar)" has two.

    A number is split off a word that the ``other`` title has without it: "S&M2" is "S&M 2" beside "S&M".
    """
    bare = {*_words(other), *_SHORT_FORMS, *_VOLUME_WORDS}
    segments = []
    title = _RESOLUTION_RE.sub(" ", fold(title).replace("''", '"'))
    title = _QUOTED_RE.sub(r" \1 ", title)
    for pattern, word in _ONE_WORD:
        title = pattern.sub(word, title)
    for text in _TITLE_BREAK_RE.split(title.replace("'", "")):
        words = []
        for word in _words(text):
            glued = _GLUED_NUMBER_RE.fullmatch(word)
            words += glued.groups() if glued and glued[1] in bare else [word]
        if words:
            segments.append([_SHORT_FORMS.get(word, word) for word in words])
    text = _DISCS_RE.sub(_DISCS, " | ".join(map(" ".join, segments)))
    segments = [part.split() for part in text.split("|") if part]
    without_stopwords = [kept for words in segments if (kept := [word for word in words if word not in STOPWORDS])]
    return without_stopwords or segments


def _names_edition(word: str) -> bool:
    return word in _ANY_EDITION_WORDS or _is_year(word) or bool(_ORDINAL_RE.fullmatch(word))


def _without_edition(segments: Segments) -> Segments:
    """Without the words that only name an edition: "(2019 Remaster)", "[Special Edition]", "2CD Deluxe" at the end."""
    kept = []
    for words in segments:
        named = list(takewhile(_names_edition, reversed(words)))
        # "1982-1983" alone may be all that tells two compilations apart.
        if not _EDITION_WORDS.isdisjoint(named) or (
            not _WEAK_EDITION_WORDS.isdisjoint(named) and any(map(_is_year, named))
        ):
            words = words[:-len(named)]
        kept.append(words)
    kept[:1] = [words or segments[0][:1] for words in kept[:1]]  # an album may be called "Deluxe"
    return [words for words in kept if words]


def without_edition(title: str) -> str:
    """A title's words without those that only name an edition."""
    return " ".join(sum(_without_edition(_segments(title)), []))


def _numbers(segments: Segments, other: list[str]) -> tuple[set[str], set[str]]:
    """The words of a title that are numbers, and those of them that name a part of a series.

    A part comes last (a year or an edition may follow) or after "Volume". Elsewhere "one", "I" and "V" are plain
    words. Before the last segment, the words before it must be in the ``other`` title too: "Van Halen 2 (Stereo)" is
    a part of "Van Halen", but "Late Night Tales 4: Foo" is no part of "Foo".
    """
    numbers, parts = set(), set()
    for segment in segments:
        for i, word in enumerate(segment):
            value = _number(word)
            if value is None:
                continue
            before = segment[:i]
            ends = (
                (i > 0 or segment is not segments[0])
                and all(map(_names_edition, segment[i + 1:]))
                and (segment is segments[-1] or set(before) <= set(other))
            )
            roman = len(word) > 1 and word.isalpha() and word not in _NUMBER_WORDS
            is_part = not _is_year(word) and before[-1:] != ["edition"] and (
                ends or roman or not _VOLUME_WORDS.isdisjoint(before[-1:])
            )
            if is_part:
                parts.add(word)
            if is_part or word.isdecimal():
                numbers.add(word)
    return numbers, parts


def _series_agree(wanted: Segments, found: Segments) -> tuple[bool, set[str]]:
    """False for two parts of a series: "Vol. 1" and "Vol. 2", or "Van Halen" and "Van Halen II".

    A year, or a "1", in one title only is no difference: "Abbey Road (2019 Mix)", "Greatest Hits Vol. 1".
    Also returns the words that name a part.
    """
    our_words, their_words = sum(wanted, []), sum(found, [])
    (ours, our_parts), (theirs, their_parts) = _numbers(wanted, their_words), _numbers(found, our_words)
    # "IV" is a number in "Led Zeppelin IV", so also in "Led Zeppelin IV Deluxe"
    marked = ours | theirs
    ours = {_number(word) for word in our_words if word in marked}
    theirs = {_number(word) for word in their_words if word in marked}
    if ours - theirs and theirs - ours:
        return False, set()
    parts = {_number(word) for word in our_parts | their_parts} - {1}
    return not parts & (ours ^ theirs), our_parts | their_parts


def _dates_differ(ours: Segments, theirs: Segments) -> bool:
    """True if years tell two concerts apart, even where one stands beside an edition's name: "Live in Japan: 1990"
    and "Live in Japan: 1993 Deluxe Edition". For other albums, a year in the title is the year of the edition or album."""
    if _CONCERT_WORDS.isdisjoint(sum(ours + theirs, [])):
        return False

    def years(segments: Segments) -> set[str]:
        return {
            word for words in segments for i, (word, after) in enumerate(zip(words, words[1:] + [""]))
            if _is_year(word) and not (i == 0 and after in _NEW_VERSION_WORDS)
        }

    our_years, their_years = years(ours), years(theirs)
    return bool(our_years and their_years) and our_years.isdisjoint(their_years)


def _sizes_differ(ours: Segments, theirs: Segments) -> bool:
    """True for a 7" and a 12" record: they seldom hold the same tracks."""
    our_sizes, their_sizes = (_SIZES.intersection(sum(segments, [])) for segments in (ours, theirs))
    return bool(our_sizes and their_sizes) and our_sizes.isdisjoint(their_sizes)


def without_release_year(wanted: str, found: str) -> str:
    """The wanted title without a year in brackets at its end, as many lists give it: "21 (2011)".

    It stays if it is all there is, or if the found title has another year of its own: "Best Of (1990)" and "Best Of (1997)".
    """
    bare = _RELEASE_YEAR_RE.sub("", wanted)
    if bare == wanted or not bare.strip() or _dates_differ(_segments(wanted), _segments(found)):
        return wanted
    ours, theirs = ({word for word in sum(_without_edition(_segments(title)), []) if _is_year(word)} for title in (bare, found))
    return bare if theirs <= ours else wanted


def same_series_part(wanted: str, found: str) -> bool:
    """False for two parts of a series, two dated concerts, or two sizes of record, whatever their editions."""
    whole = _segments(wanted, found), _segments(found, wanted)
    return _series_agree(*map(_without_edition, whole))[0] and not _dates_differ(*whole) and not _sizes_differ(*whole)


def _spelled_otherwise(one: str, two: str) -> bool:
    """One word in two spellings: "color" and "colour", but not "love" and "live", or "80s" and "90s"."""
    return (
        spelling_similarity(one, two) >= SPELLING_RATIO
        and _OTHER_RECORD_WORDS.isdisjoint((one, two))
        and re.findall(r"\d", one) == re.findall(r"\d", two)
    )


def _compare_words(
    wanted: Segments, found: Segments, years_agree: Optional[bool], live_agrees: Optional[bool],
    no_difference: set[str],
) -> TitleMatch:
    short, long = sorted((wanted, found), key=lambda segments: sum(map(len, segments)))
    ours, theirs = sum(short, []), sum(long, [])
    if "".join(ours) == "".join(theirs) or sorted(ours) == sorted(theirs):
        return TitleMatch.SAME
    starts = [i for i in range(len(theirs) - len(ours) + 1) if theirs[i:i + len(ours)] == ours]
    breaks = {0, *accumulate(map(len, long))}
    set_off = any({i, i + len(ours)} <= breaks for i in starts)
    if starts:
        extra = theirs[:starts[0]] + theirs[starts[0] + len(ours):]
    elif not names_agree(" ".join(ours), " ".join(theirs)):
        return TitleMatch.OTHER
    else:
        extra = []
        for _tag, i, j, k, m in SequenceMatcher(None, ours, theirs, autojunk=False).get_opcodes():
            one, two = ours[i:j], theirs[k:m]
            if one != two and not _spelled_otherwise("".join(one), "".join(two)):
                extra += one + two
    if not no_difference.isdisjoint(extra):  # "Vol. 1" in one title only
        no_difference = no_difference | _VOLUME_WORDS
    extra = {word for word in extra if not (word in no_difference or word in _LITTLE_WORDS or _is_year(word))}
    if not extra:
        return TitleMatch.SAME
    if not extra.isdisjoint(_OTHER_RECORD_WORDS):
        return TitleMatch.UNSURE if years_agree and live_agrees is not False else TitleMatch.OTHER
    if set_off:  # a subtitle, or the name of a series
        return TitleMatch.UNSURE if years_agree is False else TitleMatch.SAME
    return TitleMatch.OTHER if starts and False in (years_agree, live_agrees) else TitleMatch.UNSURE


def compare_titles(
    wanted: str, found: str, years_agree: Optional[bool] = None, live_agrees: Optional[bool] = None
) -> TitleMatch:
    """Whether two titles by one artist name the same album. ``years_agree`` is None if a year is unknown.
    ``live_agrees``: whether both release types are live albums (True), or only one is (False). None: neither, or unknown.

    Spelling, punctuation, edition names and years are no difference. A subtitle is none either, unless the
    years differ. Other words in one title only ("Queen Rock Montreal"), or "Live" or "Demos", make it another album,
    or leave it unsure if nothing else speaks against it. Two parts of a series never agree.
    """
    whole = _segments(wanted, found), _segments(found, wanted)
    ours, theirs = map(_without_edition, whole)
    if not ours or not theirs:
        return TitleMatch.SAME if fold(wanted) == fold(found) else TitleMatch.OTHER
    in_series, parts = _series_agree(ours, theirs)
    if not in_series:
        return TitleMatch.OTHER

    def _spelled_alike(segments: Segments) -> Segments:  # "Volume Two" as "vol 2"
        return [[str(_number(word)) if word in parts else word for word in words] for words in segments]

    no_difference = {str(_number(word)) for word in parts} | ({"live"} if live_agrees else set())
    match = _compare_words(_spelled_alike(ours), _spelled_alike(theirs), years_agree, live_agrees, no_difference)
    if _sizes_differ(*whole):
        return TitleMatch.OTHER
    if match is not TitleMatch.OTHER and _dates_differ(*whole):
        return TitleMatch.UNSURE if years_agree else TitleMatch.OTHER
    return match
