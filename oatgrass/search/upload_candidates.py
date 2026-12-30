"""Aggregate and prioritize upload candidates (Stage 6)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import List

from oatgrass.search.edition_comparison import EditionComparison, EncodingComparison
from oatgrass.search.encoding_order import encoding_candidate_rank
from oatgrass.search.types import TorrentInfo
from oatgrass.search.depth import LEVEL_EDITION, LEVEL_ENCODING, LEVEL_MEDIA


@dataclass
class UploadCandidate:
    """Single upload candidate with context."""
    source_torrent: TorrentInfo
    edition_id: int | None
    edition_year: int
    edition_title: str
    media: str
    encoding: str
    size: int
    priority: int  # Higher = more important
    level: str = ""  # group / media / edition / encoding; "" if unknown (see depth.py)
    # The source edition has no match on the target. Its best candidate is promoted to
    # the edition level; if policy later rejects it, ``elect_edition_leaders`` promotes another.
    edition_missing: bool = False
    edition_key: int = 0  # candidates sharing a source edition share this key


def _candidate_rank_key(candidate: UploadCandidate) -> tuple[int, int, int]:
    """Sort key: best encoding first, then size, then stable torrent-id tie-break."""
    return (
        encoding_candidate_rank(candidate.encoding),
        candidate.size,
        -candidate.source_torrent.torrent_id,
    )


def _build_candidate(
    edition,
    media: str,
    enc_comp: EncodingComparison,
    priority: int,
    level: str = "",
    edition_missing: bool = False,
) -> UploadCandidate:
    source_torrent = enc_comp.source_torrent
    assert source_torrent is not None
    return UploadCandidate(
        source_torrent=source_torrent,
        edition_id=edition.edition_id,
        edition_year=edition.year or 0,
        edition_title=edition.title or "(no title)",
        media=media,
        encoding=enc_comp.encoding,
        size=source_torrent.size,
        priority=priority,
        level=level,
        edition_missing=edition_missing,
        edition_key=id(edition),
    )


def find_upload_candidates(comparisons: List[EditionComparison]) -> List[UploadCandidate]:
    """Extract and prioritize upload candidates from edition comparisons."""
    candidates: List[UploadCandidate] = []

    # Group-level media presence on target. When the comparisons were built with the
    # target group this covers every target edition; otherwise only matched editions.
    target_media_present = {
        media_comp.media.lower()
        for comp in comparisons
        for media_comp in comp.media_comparisons
        if any(enc.target_torrent is not None for enc in media_comp.encodings)
    }
    for comp in comparisons:
        if comp.target_media is not None:
            target_media_present |= set(comp.target_media)

    for comp in comparisons:
        edition = comp.match.source_edition

        if comp.match.target_edition is None:
            # Missing edition: keep normal 20/10 semantics, but promote one top-value
            # candidate within each unmatched edition to Priority 50.
            unmatched_candidates: List[UploadCandidate] = []
            for media_comp in comp.media_comparisons:
                media_exists_on_target = media_comp.media.lower() in target_media_present
                for enc_comp in media_comp.encodings:
                    if enc_comp.is_upload_candidate and enc_comp.source_torrent:
                        priority = 10 if media_exists_on_target else 20
                        unmatched_candidates.append(
                            _build_candidate(
                                edition, media_comp.media, enc_comp, priority,
                                LEVEL_ENCODING if media_exists_on_target else LEVEL_MEDIA,
                                edition_missing=True,
                            )
                        )

            if unmatched_candidates:
                best_candidate = max(unmatched_candidates, key=_candidate_rank_key)
                best_candidate.priority = 50
                # A medium the target group lacks entirely is a media-level find even
                # inside a missing edition (media is the broader finding); only a
                # missing edition in media the target already has is edition level.
                if best_candidate.level != LEVEL_MEDIA:
                    best_candidate.level = LEVEL_EDITION
                candidates.extend(unmatched_candidates)
            continue

        for media_comp in comp.media_comparisons:
            # Matched edition: Priority 20 if new media, 10 if encoding gap in existing media.
            has_target_media = any(enc.target_torrent is not None for enc in media_comp.encodings)
            # The medium may exist in another target edition: not a new medium, but this
            # edition lacks it.
            elsewhere = not has_target_media and media_comp.media.lower() in target_media_present
            for enc_comp in media_comp.encodings:
                if enc_comp.is_upload_candidate and enc_comp.source_torrent:
                    if has_target_media:
                        priority, level = 10, LEVEL_ENCODING
                    elif elsewhere:
                        priority, level = 10, LEVEL_EDITION
                    else:
                        priority, level = 20, LEVEL_MEDIA
                    candidates.append(_build_candidate(edition, media_comp.media, enc_comp, priority, level))

    # Sort by priority (descending)
    candidates.sort(key=lambda c: c.priority, reverse=True)
    return candidates



def elect_edition_leaders(candidates: List[UploadCandidate]) -> List[UploadCandidate]:
    """Re-promote the leader of each missing edition among the candidates that remain.

    ``find_upload_candidates`` promotes one candidate per missing edition. If a
    later filter (candidate policy) rejects it, the edition would otherwise
    vanish at Edition depth though another of its torrents is eligible. Returns
    a new list; an edition that still has its leader is untouched.
    """
    by_edition: dict[int, List[UploadCandidate]] = {}
    for candidate in candidates:
        if candidate.edition_missing:
            by_edition.setdefault(candidate.edition_key, []).append(candidate)
    replacements: dict[int, UploadCandidate] = {}
    for members in by_edition.values():
        if any(c.level in (LEVEL_EDITION, LEVEL_MEDIA) for c in members):
            continue  # its leader (or a new-medium find) survived
        leader = max(members, key=_candidate_rank_key)
        # Leaders sit 40 above the encoding-gap base (50 vs 10); keep any policy adjustment.
        replacements[id(leader)] = replace(leader, level=LEVEL_EDITION, priority=leader.priority + 40)
    result = [replacements.get(id(c), c) for c in candidates]
    result.sort(key=lambda c: c.priority, reverse=True)
    return result
