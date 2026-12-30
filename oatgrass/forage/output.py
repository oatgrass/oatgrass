"""Result files: never overwritten, named so they sort in run order.

``output/search-0001.txt``, ``search-0002.txt``, ... The number is zero-padded so a
plain ``ls`` or ``sort`` lists runs in order. Files are created with O_EXCL, so two
sessions started at the same moment can never claim the same name.

Format: one block per input line, every tracker side by side, every URL alone on
its own indented line:

    For: Johnny Roe - Best Of
      RED  confidence 100:
        https://red.example/torrents.php?id=123
      OPS  not found
      [warn] `JOHN$ON` read as `john on`

(followed by a blank line). A volume range searched volume by volume gets one line per volume and tracker
("RED  confidence 100 (Vol. 1):"). A tracker that stopped before reaching the
line shows "not searched" and why. Volumes that ``--max-tiers`` left unsearched
are named on a line of their own.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence, TextIO

from oatgrass.run_record import record_number
from oatgrass.text import plain

from .matcher import Finding

PREFIX = "search-"
SUFFIX = ".txt"
_NUMBER_RE = re.compile(rf"^{re.escape(PREFIX)}(\d+)\.(?:txt|jsonl|log)$")


def open_next(directory: Path) -> tuple[Path, TextIO]:
    directory.mkdir(parents=True, exist_ok=True)
    used = [int(m.group(1)) for p in directory.iterdir() if (m := _NUMBER_RE.match(p.name))]
    number = max(used, default=0) + 1
    while True:
        path = directory / f"{PREFIX}{number:04d}{SUFFIX}"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            number += 1
            continue
        return path, os.fdopen(fd, "w", encoding="utf-8", buffering=1)


def group_url(base_url: str, group_id: int) -> str:
    return f"{base_url.rstrip('/')}/torrents.php?id={group_id}"


@dataclass
class TrackerColumn:
    """One tracker's answer for one input line."""

    name: str  # "RED"
    base_url: str
    findings: list[Finding] | None  # None: the tracker never searched this line
    not_searched: str = ""  # why, when ``findings`` is None


def found_on(column: TrackerColumn) -> bool | None:
    """True/False once searched; None when the tracker never searched the line."""
    if not column.findings or not any(f.tiers_tried or f.found for f in column.findings):
        return None
    return any(f.found for f in column.findings)


def column_record(column: TrackerColumn) -> dict:
    """The same findings as the text block, with the evidence for each reported link."""
    findings = []
    for finding in column.findings or []:
        findings.append({
            "album": finding.wanted.album,
            "is_volume": finding.is_volume,
            "result": "found" if finding.found else "not found" if finding.tiers_tried else "not searched",
            "tiers_tried": finding.tiers_tried,
            "tier_limit_reached": finding.tier_limit_reached,
            "best": finding.best if finding.found else None,
            "unsearched": finding.unsearched,
            "hits": [
                {
                    "group_id": hit.group_id, "url": group_url(column.base_url, hit.group_id),
                    "artist": plain(hit.artist), "album": plain(hit.title), "year": record_number(hit.year),
                    "confidence": hit.confidence, "tier": hit.tier,
                } for hit in finding.hits
            ],
        })
    return {
        "tracker": column.name,
        "found": found_on(column),
        "not_searched": column.not_searched if column.findings is None else None,
        "findings": findings,
    }


def format_block(label: str, columns: Sequence[TrackerColumn], warnings: Sequence[str] = ()) -> str:
    width = max((len(c.name) for c in columns), default=0)
    lines = [f"For: {label}"]
    for column in columns:
        name = column.name.ljust(width)
        if column.findings is None:
            lines.append(f"  {name}  not searched ({column.not_searched})")
            continue
        left = [album for finding in column.findings for album in finding.unsearched]
        several = len(column.findings) > 1
        for finding in column.findings:
            which = f" ({finding.wanted.album})" if (several or finding.is_volume) and finding.wanted.album else ""
            if finding.found:
                lines.append(f"  {name}  confidence {finding.best}{which}:")
                lines += [f"    {group_url(column.base_url, hit.group_id)}" for hit in finding.hits]
            elif not finding.tiers_tried:
                lines.append(f"  {name}  not searched{which} (nothing searchable)")
            else:
                lines.append(f"  {name}  not found{which}")
        if left:
            limit = column.findings[0].max_tiers
            lines.append(
                f"  {name}  Volumes not searched, because --max-tiers allows {limit} "
                f"search{'' if limit == 1 else 'es'} for this line: {', '.join(left)}"
            )
    lines += [f"  [warn] {warning}" for warning in warnings]
    return "\n".join(lines) + "\n\n"  # a blank line between blocks


def summarize(rows: Sequence[Sequence[TrackerColumn]], names: Sequence[str], warning_count: int) -> str:
    """``Found on both 31 · RED only 6 · OPS only 4 · neither 9 · 2 warnings``."""
    parts: list[str] = []
    searched = [row for row in rows if all(found_on(c) is not None for c in row)]
    if len(names) == 1:
        parts.append(f"Found {sum(bool(found_on(row[0])) for row in searched)} of {len(searched)}")
    else:
        found_sets = [frozenset(c.name for c in row if found_on(c)) for row in searched]
        everywhere = sum(len(s) == len(names) for s in found_sets)
        parts.append(f"Found on {'both' if len(names) == 2 else 'all'} {everywhere}")
        for name in names:
            parts.append(f"{name} only {sum(s == {name} for s in found_sets)}")
        if len(names) > 2:
            parts.append(f"some {sum(1 < len(s) < len(names) for s in found_sets)}")
        parts.append(f"neither {sum(not s for s in found_sets)}" if len(names) == 2 else f"none {sum(not s for s in found_sets)}")
    unsearched = len(rows) - len(searched)
    if unsearched:
        parts.append(f"not searched everywhere {unsearched}")
    parts.append(f"{warning_count} warning{'' if warning_count == 1 else 's'}")
    return " · ".join(parts)
