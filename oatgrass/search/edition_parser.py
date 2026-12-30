"""Parse edition data from Gazelle browse responses."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from oatgrass.search.parsers import as_bool, int_or_none, trumpable_reasons
from oatgrass.search.types import EditionInfo, GroupInfo, TorrentInfo
from oatgrass.search.resilience import torrents_known
from oatgrass.text import plain


def _build_editions(torrents: List[TorrentInfo]) -> List[EditionInfo]:
    """One edition per edition ID. Torrents without an ID are grouped the way Gazelle defines an
    edition: one per remaster year, title, label, catalogue number *and medium* (a CD and a WEB
    release with identical remaster fields are different editions)."""
    editions_map: Dict[Tuple, List[TorrentInfo]] = defaultdict(list)
    for torrent in torrents:
        if torrent.edition_id is not None:
            key: Tuple = (1, torrent.edition_id)
        else:
            fields = (torrent.remaster_title, torrent.remaster_label, torrent.remaster_catalog, torrent.media.lower())
            key = (0, torrent.remaster_year or 0, *((field or "").strip() for field in fields))
        editions_map[key].append(torrent)
    return [
        EditionInfo(
            edition_id=members[0].edition_id,
            year=members[0].remaster_year,
            title=members[0].remaster_title,
            label=members[0].remaster_label,
            catalog=members[0].remaster_catalog,
            torrents=members,
        )
        for _key, members in sorted(editions_map.items())
    ]


def parse_group_from_browse(result: Dict[str, Any], tracker_name: str) -> GroupInfo:
    """Extract group and edition data from browse result."""
    group_id = result.get("groupId") or result.get("group_id") or 0
    group_name = result.get("groupName") or result.get("groupname") or ""
    group_year = result.get("groupYear") or result.get("groupyear")
    release_type = result.get("releaseType") or result.get("releasetype") or ""
    
    # Extract artist
    artist = ""
    if result.get("artist"):
        artist = result["artist"]
    elif result.get("artists"):
        artists = result["artists"]
        if isinstance(artists, list) and artists:
            artist = artists[0].get("name", "")
    
    editions = _build_editions([_parse_torrent(torrent) for torrent in result.get("torrents") or []])

    return GroupInfo(
        group_id=int(group_id),
        name=group_name,
        artist=artist,
        year=int(group_year) if group_year else None,
        release_type=release_type,
        editions=editions,
    )


def _first_artist(group: Dict[str, Any]) -> str:
    """The first main artist with a name. OPS sends null for some values, and any of these may be one."""
    music_info = group.get("musicInfo")
    artists = music_info.get("artists") if isinstance(music_info, dict) else None
    names = (item.get("name") for item in artists or [] if isinstance(item, dict))
    return next(filter(None, names), "")


def parse_group_from_collage_entry(entry: Dict[str, Any], tracker_name: str) -> Optional[GroupInfo]:
    """Build a source group from a collage entry, with no API call.

    A collage entry already lists its torrents with media, remaster fields and
    log data. What it lacks is the tracker's ``editionId``, so ``edition_id`` stays None.

    Returns None when the entry has no usable torrent list, so the caller can
    fall back to asking the tracker.
    """
    group = entry.get("group") or entry
    if not isinstance(group, dict) or entry.get("partialTorrents"):
        # parsers.PARTIAL_TORRENTS_KEY: an artist page row
        return None
    # One half-formed row must not make the list look complete: ask the tracker instead.
    if not torrents_known(entry.get("torrents")):
        return None

    editions = _build_editions([_parse_torrent(raw) for raw in entry["torrents"]])
    year = group.get("year")
    return GroupInfo(
        group_id=int_or_none(group.get("id")) or 0,
        name=group.get("name") or entry.get("name") or "",
        artist=_first_artist(group),
        year=int_or_none(year) if year else None,
        release_type=group.get("releaseType") or "",
        editions=editions,
    )


def parse_group_hybrid(
    group_data: Dict[str, Any],
    torrents_data: List[Dict[str, Any]],
    browse_result: Optional[Dict[str, Any]],
    tracker_name: str
) -> GroupInfo:
    """Parse group using torrentgroup data + browse editionId mapping.
    
    Args:
        group_data: Group metadata from torrentgroup response
        torrents_data: Torrents list from torrentgroup response
        browse_result: Optional browse result to get editionId mapping
        tracker_name: Tracker name for logging
    """
    group_id = group_data.get("id") or 0
    group_name = group_data.get("name") or ""
    group_year = group_data.get("year")
    release_type = group_data.get("releaseType") or ""
    
    # The search reply's editionIds, by torrent, and by remaster fields and medium for a torrent it leaves out
    id_by_torrent: Dict[Optional[int], Optional[int]] = {}
    id_by_fields: Dict[Tuple, Optional[int]] = {}
    rows = (browse_result or {}).get("torrents")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        edition_id = int_or_none(row.get("editionId"))
        id_by_torrent[int_or_none(row.get("torrentId") or row.get("id"))] = edition_id
        id_by_fields[_make_edition_key(row)] = edition_id

    torrents: List[TorrentInfo] = []
    for torrent in torrents_data:
        torrent_info = _parse_torrent(torrent, ("id", "torrentId"))
        if torrent_info.edition_id is None:  # else certain
            torrent_info.edition_id = id_by_torrent.get(
                torrent_info.torrent_id, id_by_fields.get(_make_edition_key(torrent))
            )
        torrents.append(torrent_info)

    editions = _build_editions(torrents)

    return GroupInfo(
        group_id=int(group_id),
        name=group_name,
        artist=_first_artist(group_data),
        year=int(group_year) if group_year else None,
        release_type=release_type,
        editions=editions,
    )


def _remaster_field(torrent: Dict[str, Any], name: str) -> str:
    return plain(torrent.get(name) or torrent.get(name.lower()))


def _make_edition_key(torrent: Dict[str, Any]) -> Tuple:
    """Create edition key from torrent remaster fields and medium."""
    return (
        torrent.get("remasterYear") or torrent.get("remasteryear"),
        _remaster_field(torrent, "remasterTitle").strip(),
        _remaster_field(torrent, "remasterRecordLabel").strip(),
        _remaster_field(torrent, "remasterCatalogueNumber").strip(),
        _media_name(torrent.get("media")).strip().lower(),
    )


def _parse_torrent(torrent: Dict[str, Any], id_names: Tuple[str, str] = ("torrentId", "id")) -> TorrentInfo:
    """Extract torrent info from a torrent row. ``id_names``: where to look for its ID, the likelier name first.

    RED's album pages include editionId. OPS's do NOT (a search result does).
    """
    year = torrent.get("remasterYear")
    return TorrentInfo(
        torrent_id=int(torrent.get(id_names[0]) or torrent.get(id_names[1]) or 0),
        edition_id=int_or_none(torrent.get("editionId")),
        media=_media_name(torrent.get("media")),
        format=torrent.get("format", ""),
        encoding=torrent.get("encoding", ""),
        size=int(torrent.get("size", 0)),
        remaster_year=int(year) if year and year != 0 else None,
        remaster_title=_remaster_field(torrent, "remasterTitle"),
        remaster_label=_remaster_field(torrent, "remasterRecordLabel"),
        remaster_catalog=_remaster_field(torrent, "remasterCatalogueNumber"),
        has_log=as_bool(torrent.get("hasLog")),
        has_cue=as_bool(torrent.get("hasCue")),
        log_score=int_or_none(torrent.get("logScore")),
        log_checksum=as_bool(torrent.get("logChecksum")),
        trumpable=as_bool(torrent.get("trumpable")),
        trumpable_reasons=trumpable_reasons(torrent),
        description=torrent.get("description"),
    )


def _media_name(value: Any) -> str:
    """RED says "Blu-Ray" where OPS says "BD"; one name lets them match."""
    return "Blu-Ray" if value == "BD" else (value or "")
