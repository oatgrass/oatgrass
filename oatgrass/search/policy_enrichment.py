"""Policy-mode enrichment helpers for tracker-specific torrent fields."""

from __future__ import annotations

from oatgrass.search.candidate_policy import is_flac
from oatgrass.search.gazelle_client import GazelleServiceAdapter
from oatgrass.search.parsers import as_bool, trumpable_reasons
from oatgrass.search.resilience import torrent_and_group
from oatgrass.search.upload_candidates import UploadCandidate


def _needs_red_policy_enrichment(candidate: UploadCandidate) -> bool:
    source = candidate.source_torrent
    if not is_flac(candidate):
        return False
    if source.trumpable is None:
        return True
    return source.trumpable is True and not source.trumpable_reasons


async def enrich_red_policy_fields(
    source_client: GazelleServiceAdapter,
    candidates: list[UploadCandidate],
    *,
    torrent_payload_cache: dict[int, dict] | None = None,
) -> None:
    """Hydrate RED trumpable reason/checksum fields via torrent endpoint when needed.

    RED's torrentgroup payload often omits `trumpable_reasons` and `logChecksum` that
    are available from `action=torrent`.
    """
    by_torrent_id: dict[int, list[UploadCandidate]] = {}
    for candidate in candidates:
        if not _needs_red_policy_enrichment(candidate):
            continue
        by_torrent_id.setdefault(candidate.source_torrent.torrent_id, []).append(candidate)

    for torrent_id, bucket in by_torrent_id.items():
        payload = (
            torrent_payload_cache[torrent_id]
            if torrent_payload_cache is not None and torrent_id in torrent_payload_cache
            else await source_client.get_torrent(torrent_id)
        )
        try:
            torrent, _group = torrent_and_group(payload, "Source torrent", torrent_id)
        except ValueError:  # no details, or another torrent's: the quality stays unconfirmed
            continue
        if torrent_payload_cache is not None:
            torrent_payload_cache[torrent_id] = payload

        reasons = trumpable_reasons(torrent)
        description = torrent.get("description") if isinstance(torrent.get("description"), str) else None
        log_checksum = as_bool(torrent.get("logChecksum"))
        trumpable = as_bool(torrent.get("trumpable"))

        for candidate in bucket:
            source = candidate.source_torrent
            source.trumpable_reasons = reasons
            if description and not source.description:
                source.description = description
            if source.log_checksum is None and log_checksum is not None:
                source.log_checksum = log_checksum
            if source.trumpable is None and trumpable is not None:
                source.trumpable = trumpable
