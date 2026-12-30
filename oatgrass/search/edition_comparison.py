"""Compare media/encoding between matched editions (Stage 5)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from oatgrass.search.encoding_order import encoding_display_key
from oatgrass.search.edition_matcher import EditionMatch, sizes_match
from oatgrass.search.edition_display import EmitFunc
from oatgrass.search.types import EditionInfo, GroupInfo, TorrentInfo


@dataclass
class EncodingComparison:
    """Comparison of a specific encoding within a media type."""
    encoding: str
    source_torrent: Optional[TorrentInfo]
    target_torrent: Optional[TorrentInfo]
    is_upload_candidate: bool
    status: str
    other_edition: Optional[TorrentInfo] = None

    @property
    def size_match(self) -> str | None:
        target = self.target_torrent or self.other_edition
        source = self.source_torrent
        if source is None or target is None:
            return None
        if not source.size or not target.size:
            return "unknown"
        if source.size == target.size:
            return "exact"
        return "close" if sizes_match(source.size, target.size) else "different"


@dataclass
class MediaComparison:
    """Comparison of a specific media type within an edition."""
    media: str
    encodings: List[EncodingComparison]
    has_lossless: bool


@dataclass
class EditionComparison:
    """Full comparison of matched edition pair."""
    match: EditionMatch
    media_comparisons: List[MediaComparison]
    # Lowercased media found anywhere in the target group, including editions no source
    # edition was assigned to. None when the comparison was built without the group.
    target_media: Optional[frozenset] = None

    def has_warning(self) -> bool:
        """Check if this comparison has any warnings."""
        return getattr(self.match, 'has_media_mismatch_warning', False)


def compare_editions(matches: List[EditionMatch], target_group: Optional[GroupInfo] = None) -> List[EditionComparison]:
    """Compare media/encoding for matched editions.

    Pass ``target_group`` so size suppression and "does the target have this medium"
    see every target edition, not only those a source edition was assigned to.
    """
    # Build set of all target sizes across ALL editions for size filtering (with fuzzy matching)
    if target_group is not None:
        target_editions = target_group.editions
    else:
        target_editions = [match.target_edition for match in matches if match.target_edition]
    all_target_torrents = [torrent for edition in target_editions for torrent in edition.torrents]
    target_media = (
        frozenset((t.media or "").lower() for t in all_target_torrents) if target_group is not None else None
    )
    
    comparisons = []
    
    for match in matches:
        if not match.target_edition:
            # No target - all source torrents are candidates
            comparisons.append(_compare_unmatched_edition(match, all_target_torrents))
        else:
            # Compare matched editions
            comparisons.append(_compare_matched_edition(match, all_target_torrents))
        comparisons[-1].target_media = target_media
    
    return comparisons


def _other_edition(source: TorrentInfo, targets: list[TorrentInfo]) -> TorrentInfo | None:
    """Keep the actual torrent that explained the suppression, even outside the paired edition."""
    return next((t for t in targets if t.media == source.media and t.encoding == source.encoding
                 and sizes_match(t.size, source.size)), None)


def _compare_missing(source: TorrentInfo, all_target_torrents: List[TorrentInfo], has_lossless: bool) -> EncodingComparison:
    """A source torrent that the target lacks in this edition: a candidate, unless it isn't needed."""
    # Size-based filter: suppress if size exists anywhere in target (fuzzy match)
    other = _other_edition(source, all_target_torrents)
    # Upload candidate if lossless OR no lossless exists
    is_candidate = other is None and (_is_lossless(source.encoding) or not has_lossless)
    if other:
        status = "On {target} in another edition"
    else:
        status = "Candidate" if is_candidate else "Skipped: lossy, FLAC exists"
    return EncodingComparison(
        encoding=source.encoding,
        source_torrent=source,
        target_torrent=None,
        is_upload_candidate=is_candidate,
        status=status,
        other_edition=other,
    )


def _compare_sizes(source: TorrentInfo, target: TorrentInfo) -> EncodingComparison:
    """Both have it: say whether it is the same torrent, by size."""
    if not source.size or not target.size:
        status = "Cannot compare sizes (missing data)"
    elif source.size == target.size:
        status = "On {target}"
    elif sizes_match(source.size, target.size):
        status = "On {target} (size within 0.1%)"
    else:
        status = f"{{target}} has a different size ({source.size:,} vs {target.size:,} bytes)"
    return EncodingComparison(source.encoding, source, target, is_upload_candidate=False, status=status)


def _compare_unmatched_edition(match: EditionMatch, all_target_torrents: List[TorrentInfo]) -> EditionComparison:
    """Handle source edition with no target match."""
    media_map: Dict[str, List[TorrentInfo]] = {}
    
    for torrent in match.source_edition.torrents:
        media_map.setdefault(torrent.media, []).append(torrent)
    
    media_comparisons = []
    for media, torrents in sorted(media_map.items()):
        has_lossless = any(_is_lossless(t.encoding) for t in torrents)
        
        encodings = [_compare_missing(torrent, all_target_torrents, has_lossless) for torrent in torrents]
        media_comparisons.append(MediaComparison(
            media=media,
            encodings=encodings,
            has_lossless=has_lossless
        ))
    
    return EditionComparison(match=match, media_comparisons=media_comparisons)


def _compare_matched_edition(match: EditionMatch, all_target_torrents: List[TorrentInfo]) -> EditionComparison:
    """Compare source and target editions."""
    # media -> encoding -> torrents. An edition can hold several torrents of one encoding, such as two 24-bit vinyl rips.
    source_map: Dict[str, Dict[str, List[TorrentInfo]]] = {}
    target_map: Dict[str, Dict[str, List[TorrentInfo]]] = {}

    for torrent_map, edition in ((source_map, match.source_edition), (target_map, match.target_edition)):
        for t in edition.torrents:
            torrent_map.setdefault(t.media, {}).setdefault(t.encoding, []).append(t)

    # Check for media overlap - warn if high confidence but no overlap
    if source_map.keys().isdisjoint(target_map) and match.confidence >= 90:
        # High confidence match but zero overlapping media - suspicious!
        match.has_media_mismatch_warning = True
    
    media_comparisons = []
    for media in sorted(source_map.keys() | target_map.keys()):
        source_encodings = source_map.get(media, {})
        target_encodings = target_map.get(media, {})
        
        all_encodings = sorted(source_encodings.keys() | target_encodings.keys())
        has_lossless = any(map(_is_lossless, all_encodings))
        
        encoding_comparisons = []
        for encoding in all_encodings:
            targets = target_encodings.get(encoding, [])
            if encoding not in source_encodings:
                encoding_comparisons.append(EncodingComparison(
                    encoding=encoding,
                    source_torrent=None,
                    target_torrent=targets[-1],
                    is_upload_candidate=False,
                    status="{target} only",
                ))
                continue
            for source_torrent in source_encodings[encoding]:
                if not targets:
                    encoding_comparisons.append(_compare_missing(source_torrent, all_target_torrents, has_lossless))
                    continue
                # Of several on the target, the one of the same size is the same torrent.
                target_torrent = next((t for t in targets if sizes_match(source_torrent.size, t.size)), targets[-1])
                encoding_comparisons.append(_compare_sizes(source_torrent, target_torrent))

        media_comparisons.append(MediaComparison(
            media=media,
            encodings=encoding_comparisons,
            has_lossless=has_lossless
        ))
    
    return EditionComparison(match=match, media_comparisons=media_comparisons)


def status_text(enc_comp: EncodingComparison, target_name: str) -> str:
    """The comparison's status with the other tracker's name: "On OPS", "OPS only"."""
    if enc_comp.other_edition and enc_comp.size_match == "unknown":
        return "Cannot compare sizes in another edition (missing data)"
    text = enc_comp.status.replace("{target}", target_name)
    if enc_comp.other_edition and enc_comp.size_match == "close":
        text += " (size within 0.1%)"
    return text


def _is_lossless(encoding: str) -> bool:
    """Check if encoding is lossless."""
    enc_lower = encoding.lower()
    return any(x in enc_lower for x in ["flac", "lossless", "24bit"])


def _edition_text(edition: EditionInfo) -> str:
    return (
        f"{edition.year} / {edition.title or '(no title)'} / "
        f"{edition.label or '(no label)'} / {edition.catalog or '(no catalog)'}"
    )


def display_edition_comparisons(
    comparisons: List[EditionComparison],
    source_name: str,
    target_name: str,
    emit_func: EmitFunc,
    base_indent: int = 0,
    show_tracker_summary: bool = True,
    final_statuses: Optional[Dict[int, str]] = None,
):
    """Display Stage 5 results.

    ``final_statuses`` maps a source torrent ID to its status after depth and
    policy. It replaces the comparison's provisional "Candidate" so the
    tree never calls something a candidate that the verdict then drops.
    """
    final_statuses = final_statuses or {}

    def _out(message: str, offset: int = 0) -> None:
        emit_func(message, indent=base_indent + offset)

    if show_tracker_summary:
        _out(f"Source: {source_name}")
        _out(f"Target: {target_name}")
        _out("")
    
    for idx, comp in enumerate(comparisons, 1):
        match = comp.match
        source_ed = match.source_edition
        
        _out(f"Source Edition {idx}: {_edition_text(source_ed)}")
        
        if match.target_edition:
            target_ed = match.target_edition
            _out(f"Target Edition: {_edition_text(target_ed)}")
            _out(f"Edition score: {match.confidence} points", 2)
            
            # Show warning if media types don't overlap
            if comp.has_warning():
                source_media = sorted(set(t.media for t in source_ed.torrents))
                target_media = sorted(set(t.media for t in target_ed.torrents))
                _out(
                    "⚠️  WARNING: High confidence match but NO overlapping media types!",
                    2,
                )
                _out(f"Source media: {', '.join(source_media)}", 6)
                _out(f"Target media: {', '.join(target_media)}", 6)
                _out(
                    "These may be intentionally separate editions. Verify before uploading.",
                    6,
                )
        else:
            _out("Target Edition: (none)")
        
        _out("")
        
        # Display media/encoding comparisons
        for media_idx, media_comp in enumerate(comp.media_comparisons):
            _out(f"Media: {media_comp.media}", 2)

            sorted_encodings = sorted(media_comp.encodings, key=lambda enc: encoding_display_key(enc.encoding))
            for enc_idx, enc_comp in enumerate(sorted_encodings):
                _out(f"Encoding: {enc_comp.encoding}", 4)
                
                if enc_comp.source_torrent:
                    _out(
                        f"Source: {source_name} Torrent {enc_comp.source_torrent.torrent_id} "
                        f"({enc_comp.source_torrent.size:,} bytes)",
                        6,
                    )
                
                if enc_comp.target_torrent:
                    _out(
                        f"Target: {target_name} Torrent {enc_comp.target_torrent.torrent_id} "
                        f"({enc_comp.target_torrent.size:,} bytes)",
                        6,
                    )
                
                status = status_text(enc_comp, target_name)
                if enc_comp.is_upload_candidate and enc_comp.source_torrent:
                    status = final_statuses.get(enc_comp.source_torrent.torrent_id, status)
                _out(f"Status: {status}", 6)
                if enc_idx < len(sorted_encodings) - 1:
                    _out("")
            if media_idx < len(comp.media_comparisons) - 1:
                _out("")

        # Single separator between edition blocks / following summary lines.
        _out("")
