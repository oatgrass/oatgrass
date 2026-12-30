"""Read the input list: one 'Artist - Album' per line, optionally numbered.

Lists copied from articles need a little tidying, done here so every tracker
searches the same thing:

* footnote markers (``*``, ``†``) at the end of a line are kept in the label
  but left out of the search;
* a placeholder title such as "2026 release (title unspecified)" means the
  artist alone is searched;
* a line that repeats an earlier one is searched once.

The last two produce warnings (``Wanted.warnings``, without the label); see also
``matcher.interpretation_warnings`` for what searching itself changes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path

from oatgrass.text import fold

from .normalize import compare_tokens

# "1. X", "2) X", "(3) X", "4.) X". A bare number followed by a space is NOT
# numbering: "311 - Grassroots" is an artist.
_NUMBERING_RE = re.compile(r"^\s*\(?\d+\s*(?:\.\)|[.)\]:])\s*")
_BULLET_RE = re.compile(r"^\s*[-*•]\s+")
# The first spaced dash (hyphen, en dash, em dash) splits artist from album.
_SPLIT_RE = re.compile(r"\s+[-\u2013\u2014]\s+")
# Footnote markers at the very end: "Album *", "Album**", "Album †".
_FOOTNOTE_RE = re.compile(r"\s*[*\u2020\u2021]+$")
# Titles that stand in for one not yet known. A bare "Untitled" is a real
# album name often enough that it is not treated as a placeholder.
_PLACEHOLDER_RE = re.compile(
    r"\btitle\s+(?:unspecified|unknown|unannounced|tba|tbc|tbd)\b"
    r"|^(?:tba|tbc|tbd|untitled(?:\s+(?:new\s+)?(?:album|lp|ep|record))|new\s+(?:album|lp|ep|record))$"
    r"|^\d{4}\s+(?:new\s+)?(?:release|album|lp|ep|record)(?:\s*\(.*\))?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Wanted:
    label: str  # the line as shown in the output, numbering removed
    artist: str
    album: str | None  # None when the line has no "Artist - Album" split, or no real title
    line: int = 0  # line number in the input file (1-based; 0 when unknown)
    warnings: tuple[str, ...] = ()


def is_placeholder_title(album: str) -> bool:
    return bool(_PLACEHOLDER_RE.search(album.strip()))


def parse_line(line: str) -> Wanted | None:
    text = line.strip().lstrip("\ufeff")
    if not text or text.startswith("#"):
        return None
    text = _NUMBERING_RE.sub("", text, count=1)
    text = _BULLET_RE.sub("", text, count=1).strip()
    if not text:
        return None
    marker_match = _FOOTNOTE_RE.search(text)
    marker = marker_match.group(0).strip() if marker_match else ""
    if marker:
        text = text[: marker_match.start()].strip()
        if not text:
            return None
    shown_marker = f" {marker}" if marker else ""
    parts = _SPLIT_RE.split(text, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        artist, album = parts[0].strip(), parts[1].strip()
        label = f"{artist} - {album}{shown_marker}"
        if is_placeholder_title(album):
            warning = "no album title given; searched for the artist only"
            return Wanted(label=label, artist=artist, album=None, warnings=(warning,))
        return Wanted(label=label, artist=artist, album=album)
    return Wanted(label=f"{text}{shown_marker}", artist=text, album=None)


def _identity(wanted: Wanted) -> tuple[tuple[str, ...], tuple[str, ...] | None]:
    """Two lines that compare equal here name the same album, however spelled."""

    def words(text: str) -> tuple[str, ...]:
        return tuple(compare_tokens(text)) or (fold(text),)  # "( )" is not "@"

    return words(wanted.artist), words(wanted.album) if wanted.album is not None else None


def read_wanted(path: Path) -> list[Wanted]:
    """Every searchable line, each album once, in the order first listed."""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    first: dict[tuple, int] = {}  # identity -> index into ``wanted``
    repeats: dict[int, list[int]] = {}  # index -> line numbers of the repeats
    wanted: list[Wanted] = []
    for number, text in enumerate(lines, start=1):
        item = parse_line(text)
        if item is None:
            continue
        item = replace(item, line=number)
        key = _identity(item)
        if key in first:
            repeats.setdefault(first[key], []).append(number)
            continue
        first[key] = len(wanted)
        wanted.append(item)
    for index, numbers in repeats.items():
        item = wanted[index]
        all_lines = [item.line, *numbers]
        times = "twice" if len(all_lines) == 2 else f"{len(all_lines)} times"
        listed = ", ".join(str(n) for n in all_lines)
        warning = f"listed {times} (lines {listed}); searched once"
        wanted[index] = replace(item, warnings=item.warnings + (warning,))
    return wanted
