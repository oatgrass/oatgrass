"""Shared helpers to build and evaluate policy-aware upload candidates."""

from __future__ import annotations

from oatgrass.config import TrackerConfig
from oatgrass.search.candidate_policy import (
    CandidatePolicy,
    PolicySummary,
    apply_candidate_policy,
)
from oatgrass.search.edition_parser import parse_group_from_browse
from oatgrass.search.gazelle_client import GazelleServiceAdapter
from oatgrass.search.parsers import as_int
from oatgrass.search.policy_enrichment import enrich_red_policy_fields
from oatgrass.search.resilience import torrents_known
from oatgrass.search.types import TorrentInfo
from oatgrass.search.depth import LEVEL_GROUP
from oatgrass.search.upload_candidates import UploadCandidate
from oatgrass.search.url_utils import torrent_url
from oatgrass.tracker_profile import tracker_needs_policy_enrichment


def build_no_match_candidates_from_entry(
    entry: dict,
    *,
    priority: int = 100,
) -> list[UploadCandidate]:
    raw_torrents = entry.get("torrents")
    if not isinstance(raw_torrents, list):
        return []

    torrents: list[dict] = []
    for torrent in raw_torrents:
        if not isinstance(torrent, dict):
            return []
        torrent_id = as_int(torrent.get("torrentid") or torrent.get("torrentId") or torrent.get("id"))
        if torrent_id is None:
            return []
        torrents.append({**torrent, "torrentId": torrent_id})
    if not torrents_known(torrents):
        return []

    candidates: list[UploadCandidate] = []
    for edition in parse_group_from_browse({"torrents": torrents}, "SRC").editions:
        for source_torrent in edition.torrents:
            candidates += build_no_match_candidates_from_torrent(
                source_torrent,
                edition_id=edition.edition_id,
                edition_year=edition.year or 0,
                edition_title=edition.title or "(no title)",
                priority=priority,
            )
    return candidates


def build_no_match_candidates_from_torrent(
    source_torrent: TorrentInfo,
    *,
    edition_id: int | None,
    edition_year: int,
    edition_title: str,
    priority: int = 100,
) -> list[UploadCandidate]:
    return [
        UploadCandidate(
            source_torrent=source_torrent,
            edition_id=edition_id,
            edition_year=edition_year,
            edition_title=edition_title,
            media=source_torrent.media,
            encoding=source_torrent.encoding,
            size=source_torrent.size,
            priority=priority,
            level=LEVEL_GROUP,
        )
    ]


async def resolve_policy_candidates(
    candidates: list[UploadCandidate],
    *,
    source_tracker: TrackerConfig,
    source_client: GazelleServiceAdapter,
    policy: CandidatePolicy,
    enrichment_cache: dict[int, dict] | None = None,
) -> tuple[list[tuple[str, int]], list[str], PolicySummary]:
    if policy != CandidatePolicy.STANDARD and candidates and tracker_needs_policy_enrichment(source_tracker.name):
        await enrich_red_policy_fields(source_client, candidates, torrent_payload_cache=enrichment_cache)

    from oatgrass.search.edition_aware_mode import found_priorities, note_policy_outcome

    found_priority = found_priorities(candidates)
    policy_outcome = apply_candidate_policy(candidates, policy=policy)

    note_policy_outcome(policy_outcome, found_priority, policy)
    urls_with_priority = [
        (torrent_url(source_tracker, c.source_torrent.torrent_id), c.priority)
        for c in policy_outcome.candidates
    ]
    suppression_messages = [
        item.message(torrent_url(source_tracker, item.candidate.source_torrent.torrent_id))
        for item in policy_outcome.suppressed
    ]
    return urls_with_priority, suppression_messages, policy_outcome.summary
