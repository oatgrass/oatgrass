"""One clean-up for text from trackers, for comparing and for display."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from html import unescape
from typing import Any

# Characters that people and web pages use for the same mark. Mapped before NFKD,
# which would turn a spaced accent into a space and a double prime into two primes.
_SAME_MARK = str.maketrans({
    **dict.fromkeys("\u2018\u2019\u201a\u201b\u2032\u00b4\u02bc`", "'"),
    **dict.fromkeys("\u201c\u201d\u201e\u201f\u2033", '"'),
    **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
})


def plain(value: Any) -> str:
    """Text as the tracker means it: HTML entities unescaped, nothing else changed."""
    return unescape(str(value or ""))


# Marks that people leave out: those on Latin and Greek letters, and the dots of the Russian "ё".
# Other marks make another letter: Cyrillic "и" and "й", Japanese "か" and "が".
_ACCENTS_RE = re.compile(r"(?<=[A-Za-z\u0370-\u03ff])[\u0300-\u036f]+|(?<=[Ее])\u0308")


def fold(text: str) -> str:
    """For comparing: unescaped, lowercase, no accents that people leave out, no invisible characters, simple quotes and hyphens."""
    text = unicodedata.normalize("NFKD", plain(text).translate(_SAME_MARK))
    text = "".join(ch for ch in _ACCENTS_RE.sub("", text) if unicodedata.category(ch) != "Cf")
    # One character for each letter again, as trackers store and search it
    text = unicodedata.normalize("NFC", text)
    return re.sub(r"\s+", " ", text.lower()).strip()


def _letters(text: str) -> str | list[str]:
    """Keep combining marks on the letter they modify, including vowel signs such as the ि in दिल."""
    if text.isascii():
        return text
    letters = []
    for ch in text:
        if unicodedata.category(ch).startswith("M") and letters:
            letters[-1] += ch
        else:
            letters.append(ch)
    return letters


def words_of(text: str) -> list[str]:
    """Split folded text at punctuation and spaces, keeping each letter intact."""
    return "".join(letter if letter[0].isalnum() else " " for letter in _letters(text)).split()


def spelling_similarity(one: str, two: str) -> float:
    """Changing a vowel sign changes one letter, even when Unicode needs two characters for it."""
    return SequenceMatcher(None, _letters(one), _letters(two)).ratio()
