"""Text normalization for searching and for comparing names.

Two different jobs:

* ``compare_tokens``: a canonical token list used to score a hit. Spelling
  variants collapse to one form, so "John & Bob" == "John and Bob" ==
  "John et Bob", and "Vol. 1" == "Volume 1" == "(V.1)" == "Vol. I".
* ``search_form``: the words worth *sending* to the tracker. Gazelle's search
  requires every word, so fewer words means a broader query: stopwords and
  variant markers ("&", "and", "vol") are dropped and only the distinctive
  words are kept. The local scoring then decides what actually matches.
"""

from __future__ import annotations

import re

from oatgrass.text import fold, words_of
from oatgrass.titles import STOPWORDS

# Joiners that all mean "and" between names.
_AND_RE = re.compile(r"\s*(?:&|\+|\bet\b|\band\b|\bn'|'n'|\bn\b)\s*")

_ROMAN_RE = re.compile(r"^(?=[ivxlc])c{0,3}(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})$")
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}
# "Vol. 1", "Vol 1", "vol.1", "Volume 1", "Volume One", "(V.1)", "V. 2", "Vol. II".
_VOLUME_RE = re.compile(
    r"\(?\s*\b(?:vol(?:ume)?\.?|v\.)\s*(\d+|[ivxlc]+|one|two|three|four|five|six|seven|eight|nine|ten)\b\s*\)?"
)
_PART_RE = re.compile(
    r"\(?\s*\b(?:pt\.?|part)\s*(\d+|[ivxlc]+|one|two|three|four|five|six|seven|eight|nine|ten)\b\s*\)?"
)
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}
_MARKERS = frozenset({"vol", "part"})
# Trailing tag OPS allows on artist names: "Nirvana (UK)", "Nirvana (4)".
ARTIST_TAG_RE = re.compile(r"\s*\([^()]+\)\s*$")
_BRACKETED_RE = re.compile(r"\s*[\(\[\{][^\)\]\}]*[\)\]\}]")


def _number(token: str) -> str:
    if token.isdigit():
        return str(int(token))
    if token in _NUMBER_WORDS:
        return str(_NUMBER_WORDS[token])
    if _ROMAN_RE.match(token):
        total, prev = 0, 0
        for ch in reversed(token):
            value = _ROMAN_VALUES[ch]
            total = total - value if value < prev else total + value
            prev = max(prev, value)
        return str(total)
    return token


def canonical(text: str) -> str:
    """One spelling for every variant; punctuation gone; words separated by one space."""
    text = fold(text)
    text = _VOLUME_RE.sub(lambda m: f" vol {_number(m.group(1))} ", text)
    text = _PART_RE.sub(lambda m: f" part {_number(m.group(1))} ", text)
    text = _AND_RE.sub(" and ", text)
    text = re.sub(r"(\w)'(\w)", r"\1\2", text)  # don't -> dont
    text = re.sub(r"(?<=\b\w)\.(?=\w\.)", "", text)  # r.e.m. -> rem.
    return " ".join(words_of(text))


def compare_tokens(text: str) -> list[str]:
    return [t for t in canonical(text).split() if t not in STOPWORDS]


def numbers(tokens: list[str]) -> set[str]:
    return {t for t in tokens if t.isdigit()}


def trim_title(text: str) -> str:
    """Drop bracketed parts and anything after a colon: "Abbey Road (Remastered)" -> "Abbey Road"."""
    trimmed = _BRACKETED_RE.sub("", fold(text))
    trimmed = trimmed.split(":", 1)[0]
    trimmed = re.split(r"\s+-\s+", trimmed, maxsplit=1)[0]
    trimmed = trimmed.strip()
    return trimmed or fold(text)


def search_form(text: str, *, keep_numbers: bool = True) -> str:
    """The distinctive words of ``text``, for a broad query."""
    tokens = [t for t in compare_tokens(text) if t not in _MARKERS]
    if not keep_numbers:
        tokens = [t for t in tokens if not t.isdigit()] or tokens
    return " ".join(tokens)


def strip_artist_tag(name: str) -> str:
    stripped = ARTIST_TAG_RE.sub("", name or "").strip()
    return stripped or (name or "")
