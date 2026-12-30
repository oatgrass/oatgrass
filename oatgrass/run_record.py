"""Structured record of a scan: ``runNNN.jsonl`` beside ``runNNN.txt``.

One JSON object per line, written and flushed as the scan goes, so the file can
be read while a scan runs:

1. ``{"type": "run", ...}``: version, start time, input, trackers, options;
2. ``{"type": "entry", ...}``: one per album the scan reached, with its result
   and the final status of every source torrent it considered;
3. ``{"type": "summary", ...}``: how the scan ended and what it found.

Without a summary the record is incomplete, including after a write failure.

The scan loop opens an album's record with ``start_entry`` and sets its result;
code deeper down (edition comparison, policy) notes each torrent's final status
with ``note_torrent``. Nothing here may fail a scan: a write error turns the
recorder off and the scan carries on. No API key, cookie or username is ever
written: only tracker names, hosts, group and torrent IDs, and release details.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, TextIO

from oatgrass import logger
from oatgrass.redaction import without_private_fields
from oatgrass.text import plain

SCHEMA = 2

# Result vocabulary, shared with the text output's [Result: ...] tags.
CANDIDATE = "candidate"
POSSIBLE_CANDIDATE = "possible candidate"
DUPLICATE = "duplicate"
SIZE_MATCH = "size match"
FILTERED = "filtered"
NOT_FOUND = "not found"
SKIPPED = "skipped"
ERROR = "error"
RESULTS = (CANDIDATE, POSSIBLE_CANDIDATE, DUPLICATE, SIZE_MATCH, FILTERED, NOT_FOUND, SKIPPED, ERROR)

# Final torrent statuses.
STATUS_CANDIDATE = "candidate"
STATUS_ON_TARGET = "on target"
STATUS_UNCERTAIN = "uncertain"
STATUS_NOT_NEEDED = "not needed"
STATUS_BEYOND_DEPTH = "beyond depth"
STATUS_SUPPRESSED = "suppressed by policy"

_TORRENT_ID_RE = re.compile(r"[?&]torrentid=(\d+)")  # a group link (?id=) names no torrent


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def record_number(value: Any) -> int | None:
    try:
        return int(value) if value is not None and str(value).strip() != "" else None
    except (TypeError, ValueError, OverflowError):
        return None


def _text(value: Any) -> str | None:
    return (plain(value) or None) if isinstance(value, str) else None


def _entry_torrents(entry: object) -> list[dict]:
    """The source torrents a collage entry lists, reduced to release details."""
    raw = entry.get("torrents") if isinstance(entry, dict) else None
    torrents: list[dict] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        torrent_id = record_number(item.get("torrentid") or item.get("torrentId") or item.get("id"))
        if torrent_id is None:
            continue
        torrents.append({
            "torrent_id": torrent_id,
            "edition_id": record_number(item.get("editionId")),
            "edition": {
                "year": record_number(item.get("remasterYear")),
                "title": _text(item.get("remasterTitle")),
                "label": _text(item.get("remasterRecordLabel")),
                "catalogue": _text(item.get("remasterCatalogueNumber")),
            },
            "media": _text(item.get("media")),
            "format": _text(item.get("format")),
            "encoding": _text(item.get("encoding")),
            "size_bytes": record_number(item.get("size")),
            "status": None,
        })
    return torrents


def _release(torrent: Any) -> dict:
    """Only release fields, never descriptions, file lists or the tracker's full response."""
    return {
        "torrent_id": torrent.torrent_id,
        "edition_id": torrent.edition_id,
        "edition": {
            "year": torrent.remaster_year, "title": torrent.remaster_title or None,
            "label": torrent.remaster_label or None, "catalogue": torrent.remaster_catalog or None,
        },
        "media": _text(torrent.media), "format": _text(torrent.format),
        "encoding": _text(torrent.encoding), "size_bytes": torrent.size or None,
    }


class JsonlWriter:
    """Both searches write the same envelope. A recording failure warns once."""

    def __init__(self) -> None:
        self._handle: TextIO | None = None
        self.path: Path | None = None
        self._started: str | None = None

    def open(self, path: Path) -> None:
        self.close()
        self.path = path
        self._started = _now_iso()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = path.open("x", encoding="utf-8")
        except OSError:
            self._failed()

    @property
    def active(self) -> bool:
        return self._handle is not None

    def _failed(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            with suppress(OSError, ValueError):
                handle.close()
        with suppress(OSError, ValueError):  # the log may be on the same full disk
            logger.warning(f"Could not save the complete JSONL record to {self.path}. Check the text results.")

    def write(self, obj: dict) -> None:
        if self._handle is None:
            return
        try:
            line = json.dumps(without_private_fields(obj), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            self._handle.write(line + "\n")
            self._handle.flush()
        except (OSError, TypeError, ValueError):
            self._failed()

    def close(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except (OSError, ValueError):
                self._failed()
            self._handle = None

    def write_run(self, *, command: str = "scan", **fields: Any) -> None:
        self.write({"type": "run", "schema": SCHEMA, "command": command, "started": self._started, **fields})

    def write_summary(self, *, outcome: str, **fields: Any) -> None:
        self.write({"type": "summary", "ended": _now_iso(), "outcome": outcome, **fields})


class RunRecorder(JsonlWriter):
    def __init__(self) -> None:
        super().__init__()
        self._entry: dict | None = None
        self._results: Counter[str] = Counter()

    def open(self, path: Path) -> None:
        super().open(path)
        self._results.clear()

    def close(self) -> None:
        self.finish_entry()
        super().close()

    def write_summary(self, *, outcome: str, candidates: Iterable[tuple], **fields: Any) -> None:
        self.finish_entry()
        super().write_summary(
            outcome=outcome,
            results={name: self._results[name] for name in RESULTS if self._results[name]},
            candidates=[{"url": url, "priority": priority} for url, priority, *_ in candidates],
            **fields,
        )

    # ---- one album

    def start_entry(self, *, task: int, total: int, artist: str | None, album: str | None, year: Any,
                    source_tracker: str, source_group_id: int | None, entry: object) -> None:
        """Begin an album's record (finishing any album still open)."""
        self.finish_entry()
        if not self.active:
            return
        self._entry = {
            "type": "entry",
            "task": task,
            "total": total,
            "artist": artist or None,
            "album": album or None,
            "year": record_number(year),
            "source": {"tracker": source_tracker, "group_id": source_group_id},
            "target": None,
            "comparison": {"scope": "none", "fallback": False},
            "target_details": None,
            "reason_code": None,
            "found_by_tier": None,
            "result": None,
            "candidates": [],
            "torrents": _entry_torrents(entry),
            "notes": [],
        }

    def set_target(self, tracker: str, group_id: int | None, found_by_tier: int | None = None) -> None:
        if self._entry is not None:
            self._entry["target"] = {"tracker": tracker, "group_id": group_id}
            if found_by_tier is not None:
                self._entry["found_by_tier"] = found_by_tier

    def refresh_source(self, context, entry: dict) -> None:
        if self._entry is not None:
            self._entry.update(artist=context.artist, album=context.album, year=record_number(context.year),
                               torrents=_entry_torrents(entry))

    def note_search(self, hit, source_max: int | None, target_max: int | None,
                    *, uncertain_title: bool, variant: str | None, other_credit: bool) -> None:
        if self._entry is None:
            return
        comparison = self._entry["comparison"]
        comparison.update(scope="group" if hit else "search", artist_variant=variant,
                          source_max_bytes=source_max, target_max_bytes=target_max)
        if hit:
            equal = source_max is not None and source_max == target_max
            comparison.update(
                largest_size="unknown" if source_max is None or target_max is None else "equal" if equal else "different",
                other_credit=other_credit,
                title_check=("resolved_by_size" if equal else "uncertain") if uncertain_title else "accepted",
            )
            torrents = _entry_torrents(hit)
            for torrent in torrents:
                torrent.pop("status")
            self._entry["target_details"] = {
                "artist": _text(hit.get("artist")), "album": _text(hit.get("groupName")),
                "year": record_number(hit.get("groupYear")), "torrents": torrents,
            }

    def note_fallback(self) -> None:
        if self._entry is not None:
            comparison = self._entry["comparison"]
            comparison.update(fallback=True, scope="group")
            comparison.pop("matches", None)
            for row in self._entry["torrents"]:
                for key in ("reason", "reason_code", "target_id", "size_match", "priority", "level", "priority_parts"):
                    row.pop(key, None)
                row["status"] = None

    def note_editions(self, target, comparisons) -> None:
        """Keep the actual pairings, including editions without tracker-assigned IDs."""
        if self._entry is None:
            return
        details = self._entry["target_details"] or {}
        details.update(
            artist=_text(target.artist) or details.get("artist"),
            album=_text(target.name) or details.get("album"),
            year=target.year or details.get("year"),
            torrents=[_release(t) for ed in target.editions for t in ed.torrents],
        )
        self._entry["target_details"] = details
        self._entry["comparison"].update(scope="editions", matches=[
            {
                "source_ids": [t.torrent_id for t in c.match.source_edition.torrents],
                "target_ids": [t.torrent_id for t in c.match.target_edition.torrents] if c.match.target_edition else [],
                "confidence": c.match.confidence,
                "contributions": c.match.contributions,
                "media_warning": c.has_warning(),
            } for c in comparisons
        ])

    def set_result(self, result: str, *, reason_code: str | None = None, candidates: Iterable[tuple] = ()) -> None:
        if self._entry is None:
            return
        self._entry["result"] = result
        self._entry["reason_code"] = reason_code
        listed = []
        for url, priority, *_ in candidates:
            match = _TORRENT_ID_RE.search(url)
            listed.append({"url": url, "priority": priority,
                           "torrent_id": int(match.group(1)) if match else None})
        self._entry["candidates"] = listed

    def add_note(self, note: str) -> None:
        if self._entry is not None and note:
            self._entry["notes"].append(note)

    def note_torrent(self, torrent: Any, *, status: str, reason: str | None = None,
                     priority: int | None = None, level: str | None = None,
                     priority_parts: dict | None = None, reason_code: str | None = None,
                     target_id: int | None = None, size_match: str | None = None) -> None:
        """Record a source torrent's final status. ``torrent`` is a TorrentInfo-like object."""
        if self._entry is None:
            return
        torrent_id = record_number(getattr(torrent, "torrent_id", None))
        if torrent_id is None:
            return
        row = next((t for t in self._entry["torrents"] if t["torrent_id"] == torrent_id), None)
        if row is None:  # e.g. a torrent the group page lists but the collage entry did not
            row = {}
            self._entry["torrents"].append(row)
        row.update(_release(torrent), status=status, reason=reason, reason_code=reason_code,
                   target_id=target_id, size_match=size_match)
        if priority is not None:
            row["priority"] = priority
        if level:
            row["level"] = level
        if priority_parts is not None:
            row["priority_parts"] = priority_parts

    def finish_entry(self) -> None:
        entry, self._entry = self._entry, None
        if entry is None:
            return
        if entry["result"] is None:
            entry["result"] = ERROR
            entry["reason_code"] = "unfinished"
            entry["notes"].append("no result was recorded for this album")
        self._results[entry["result"]] += 1
        self.write(entry)


# The one recorder; the scan workflow opens and closes it.
recorder = RunRecorder()
