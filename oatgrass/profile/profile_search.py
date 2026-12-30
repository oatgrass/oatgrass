"""Option 2 profile-list search service."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable

from oatgrass import logger
from oatgrass import rate_limits
from oatgrass.network_wait import waits_for_network
from oatgrass.config import OatgrassConfig, TrackerConfig
from oatgrass.progress_timing import build_task_timing_phrase
from oatgrass.profile.retriever import ListType, ProfileTorrent
from oatgrass.profile.tracker_selection import resolve_profile_tracker
from oatgrass.search.gazelle_client import GazelleServiceAdapter
from oatgrass.search.resilience import (
    describe_exception,
    group_and_torrents,
    music_search_results,
    run_ending_reason,
    run_with_retries,
    says_which_album,
    torrent_and_group,
)
from oatgrass.search.group_search import _next_run_path
from oatgrass.search.url_utils import pick_target_tracker, torrent_url
from oatgrass.search.candidate_policy import (
    entry_fully_excluded_by_policy,
    CandidatePolicy,
    PolicySummary,
)
from oatgrass.search.policy_candidate_resolution import (
    build_no_match_candidates_from_torrent,
    resolve_policy_candidates,
)
from oatgrass.ledger import ledger
from oatgrass.tracker_profile import charges_by_cost, has_tagged_artist_names
from oatgrass.text import plain

PROFILE_SEARCH_PROGRESS_HEARTBEAT_SECONDS = 5.0
PROFILE_ENTRY_MAX_ATTEMPTS = 3

@dataclass(frozen=True)
class ProfileSearchResult:
    list_type: ListType
    processed: int
    skipped: int
    candidate_urls: list[tuple[str, int]]
    policy_summary: PolicySummary


@dataclass(frozen=True)
class ProfileEntryEvaluation:
    candidate_urls: list[tuple[str, int]] = field(default_factory=list)
    suppressed_messages: list[str] = field(default_factory=list)
    policy_summary: PolicySummary = field(default_factory=PolicySummary)


@dataclass
class _ProgressState:
    total: int
    started_at: float
    completed: int = 0


@dataclass
class _ProfileLookupCache:
    # Group-scoped caches trim repeated source/target API calls for profile rows
    # that share the same source group_id.
    source_group_payloads: dict[int, tuple[dict, list[dict]]] = field(default_factory=dict)
    source_browse_results: dict[int, dict | None] = field(default_factory=dict)
    target_results: dict[int, dict | None] = field(default_factory=dict)
    target_groups: dict[int, object] = field(default_factory=dict)
    enrichment_torrents: dict[int, dict] = field(default_factory=dict)


def _render_progress_line(state: _ProgressState) -> str:
    phrase = build_task_timing_phrase(
        total=state.total,
        completed=state.completed,
        started_at=state.started_at,
    )
    return f"   Working: {phrase}"


async def _progress_heartbeat(state: _ProgressState) -> None:
    log = logger.get_logger()
    while True:
        await asyncio.sleep(PROFILE_SEARCH_PROGRESS_HEARTBEAT_SECONDS)
        log.set_live_task(lambda: _render_progress_line(state))


def _find_torrent_in_group(torrents: list[dict], torrent_id: int) -> dict | None:
    for torrent in torrents:
        try:
            candidate = int(torrent.get("id") or torrent.get("torrentId"))
        except (TypeError, ValueError):
            continue
        if candidate == torrent_id:
            return torrent
    return None


def _filter_candidates_for_source_torrent(candidates: Iterable[object], source_torrent_id: int) -> list[object]:
    return [c for c in candidates if getattr(c.source_torrent, "torrent_id", None) == source_torrent_id]


def _skip_entry(message: str) -> tuple[ProfileEntryEvaluation, bool]:
    logger.warning(message)
    return ProfileEntryEvaluation(), True


def _enrich_profile_entry(
    entry: ProfileTorrent,
    group_id: int,
    torrent_payload: dict,
) -> ProfileTorrent:
    merged_metadata = dict(entry.metadata)
    merged_metadata.update(torrent_payload)
    return replace(
        entry,
        group_id=entry.group_id or group_id,
        media=entry.media or torrent_payload.get("media"),
        format=entry.format or torrent_payload.get("format"),
        encoding=entry.encoding or torrent_payload.get("encoding"),
        metadata=merged_metadata,
    )


async def _find_source_browse_result(
    source_client: GazelleServiceAdapter,
    artist: str,
    album: str | None,
    year: int | None,
    group_id: int | None,
) -> dict | None:
    browse = await source_client.search(artistname=artist, groupname=album, year=year)
    # None if it is not there: another album's edition IDs would be wrong
    return next((row for row in music_search_results(browse) if str(row["groupId"]) == str(group_id)), None)


def _source_torrent_has_edition_id(source_torrent: dict) -> bool:
    value = (
        source_torrent.get("editionId")
        or source_torrent.get("edition_id")
        or source_torrent.get("editionID")
    )
    if value in (None, ""):
        return False
    try:
        return int(value) > 0
    except (TypeError, ValueError):
        return True


def _rejected_by_policy(
    entry: ProfileTorrent, source_tracker: TrackerConfig, policy: CandidatePolicy
) -> ProfileEntryEvaluation | None:
    """The result for a row whose torrent policy rejects outright, or None if a search is needed.

    The row's torrent is the only possible candidate, so if it is not FLAC, or on media Perfecter does
    not allow, there is nothing to look for on the target.
    """
    if entry.torrent_id is None or not entry_fully_excluded_by_policy(
        {"torrents": [{"format": entry.format, "media": entry.media}]}, policy
    ):
        return None
    ledger.record_policy_skip()
    flac = "flac" in (entry.format or "").lower()
    reason = f"media '{entry.media}' is excluded in perfecter mode." if flac else "non-FLAC encoding is excluded by policy."
    return ProfileEntryEvaluation(
        suppressed_messages=[f"Suppressed: {torrent_url(source_tracker, entry.torrent_id)} ({reason})"],
        policy_summary=PolicySummary(excluded_by_policy=1),
    )


async def _evaluate_profile_entry(
    entry: ProfileTorrent,
    source_tracker: TrackerConfig,
    opposite_tracker: TrackerConfig,
    source_client: GazelleServiceAdapter,
    target_client: GazelleServiceAdapter,
    candidate_policy: CandidatePolicy = CandidatePolicy.STANDARD,
    lookup_cache: _ProfileLookupCache | None = None,
) -> tuple[ProfileEntryEvaluation, bool]:
    """Return candidate URLs and whether entry was skipped."""
    from oatgrass.search.edition_aware_mode import load_target_group
    from oatgrass.search.edition_comparison import compare_editions
    from oatgrass.search.edition_matcher import match_editions
    from oatgrass.search.edition_parser import parse_group_hybrid
    from oatgrass.search.tier_search_service import UNSURE_TITLE_KEY, search_with_tiers
    from oatgrass.search.upload_candidates import find_upload_candidates

    if lookup_cache is None:
        lookup_cache = _ProfileLookupCache()

    if (rejected := _rejected_by_policy(entry, source_tracker, candidate_policy)) is not None:
        return rejected, False

    if entry.group_id is None or entry.torrent_id is None:
        if entry.torrent_id is None:
            return _skip_entry("Skipping cached row with missing group/torrent IDs")
        source_torrent, group_data = torrent_and_group(
            await source_client.get_torrent(entry.torrent_id), "Source torrent", entry.torrent_id
        )
        inferred_group_id = int(group_data.get("id") or 0)
        if not inferred_group_id:
            return _skip_entry(f"Skipping torrent {entry.torrent_id}: no group id in torrent payload")
        entry = _enrich_profile_entry(entry, inferred_group_id, source_torrent)
    else:
        if entry.group_id not in lookup_cache.source_group_payloads:
            source_group_response = await source_client.get_group(entry.group_id)
            lookup_cache.source_group_payloads[entry.group_id] = group_and_torrents(
                source_group_response, "Source group", entry.group_id
            )
        group_data, torrents = lookup_cache.source_group_payloads[entry.group_id]
        source_torrent = _find_torrent_in_group(torrents, entry.torrent_id)
        if not source_torrent:
            source_torrent, actual_group = torrent_and_group(
                await source_client.get_torrent(entry.torrent_id), "Source torrent", entry.torrent_id
            )
            if actual_group.get("id"):  # it was moved there: what is looked up is that album's
                group_data = actual_group
                entry = replace(entry, group_id=int(actual_group["id"]))
        entry = _enrich_profile_entry(entry, entry.group_id, source_torrent)

    # Again: OPS's lists don't say what the torrent is, so only now is it known. This saves the target search.
    if (rejected := _rejected_by_policy(entry, source_tracker, candidate_policy)) is not None:
        return rejected, False

    music_info = group_data.get("musicInfo", {})
    if not isinstance(music_info, dict):
        music_info = {}
    artists = music_info.get("artists", []) or []
    if not isinstance(artists, list):
        artists = []
    first_artist = artists[0] if artists and isinstance(artists[0], dict) else {}
    group_artist = first_artist.get("name", "")
    group_name = group_data.get("name") or entry.group_name or ""
    group_year = group_data.get("year")
    if not says_which_album({"group": group_data}) and not (group_name and entry.artist_name):
        raise ValueError(f"The tracker doesn't say what album torrent {entry.torrent_id} is from: no title or no artist")
    search_artist = group_artist or (entry.artist_name or group_name)

    source_browse_result = None
    # The browse only supplies the tracker's editionId, used for display. Matching
    # uses the remaster fields, and a metered tracker (OPS) charges a lot for it, so
    # it is skipped there.
    if not _source_torrent_has_edition_id(source_torrent) and not charges_by_cost(source_tracker.name):
        if entry.group_id not in lookup_cache.source_browse_results:
            lookup_cache.source_browse_results[entry.group_id] = await _find_source_browse_result(
                source_client,
                artist=search_artist,
                album=group_name,
                year=group_year,
                group_id=entry.group_id,
            )
        source_browse_result = lookup_cache.source_browse_results[entry.group_id]

    source_group = parse_group_hybrid(
        group_data, [source_torrent], source_browse_result, source_tracker.name.upper()
    )

    if entry.group_id not in lookup_cache.target_results:
        lookup_cache.target_results[entry.group_id] = await search_with_tiers(
            target_client,
            artist=search_artist,
            album=group_name,
            year=group_year,
            other_artists=tuple(a["name"] for a in artists[1:] if isinstance(a, dict) and a.get("name")),
            strip_artist_suffix=has_tagged_artist_names(source_tracker.name),
        )
    target_result = lookup_cache.target_results[entry.group_id]

    async def _apply_policy(candidates: list) -> tuple[ProfileEntryEvaluation, bool]:
        candidate_urls, suppressed_messages, policy_summary = await resolve_policy_candidates(
            candidates,
            source_tracker=source_tracker,
            source_client=source_client,
            policy=candidate_policy,
            enrichment_cache=lookup_cache.enrichment_torrents,
        )
        return ProfileEntryEvaluation(candidate_urls, suppressed_messages, policy_summary), False

    if not target_result:
        source_edition = source_group.editions[0]  # it holds this one torrent
        return await _apply_policy(build_no_match_candidates_from_torrent(
            source_edition.torrents[0],
            edition_id=source_edition.edition_id,
            edition_year=source_edition.year or 0,
            edition_title=source_edition.title or "(no title)",
            priority=100,
        ))
    if UNSURE_TITLE_KEY in target_result:
        return _skip_entry(
            f'Torrent {entry.torrent_id} was not compared: "{plain(target_result.get("groupName"))}" on '
            f"{opposite_tracker.name.upper()} may be the same album or another one. Check it by hand."
        )

    target_gid = int(target_result["groupId"])
    if target_gid not in lookup_cache.target_groups:
        lookup_cache.target_groups[target_gid] = await load_target_group(
            target_client, target_result, opposite_tracker.name
        )
    target_group = lookup_cache.target_groups[target_gid]

    matches = match_editions(source_group, target_group, min_confidence=25)
    candidates = find_upload_candidates(compare_editions(matches, target_group))
    return await _apply_policy(_filter_candidates_for_source_torrent(candidates, entry.torrent_id))


@waits_for_network
async def run_profile_search_workflow(
    config: OatgrassConfig,
    source_tracker_key: str,
    list_type: ListType,
    entries: list[ProfileTorrent],
    candidate_policy: CandidatePolicy = CandidatePolicy.STANDARD,
    output_dir: Path | None = None,
    target_key: str | None = None,
) -> ProfileSearchResult:
    source_key, source_tracker = resolve_profile_tracker(config, source_tracker_key)
    _, opposite_tracker = pick_target_tracker(config.trackers, source_key, target_key)

    log_path = _next_run_path(output_dir or Path("output"))
    logger.set_logger(logger.OatgrassLogger(log_path))

    # Always announce (not describe_slow_mode_once()): this run gets its own
    # fresh log file and must document its own settings regardless of
    # whether a prior menu screen already showed the notice elsewhere.
    if slow_mode_note := rate_limits.describe_slow_mode():
        logger.info(slow_mode_note)
    logger.info("[Profile Search] Cached list mode")
    logger.info(f"Source tracker: {source_tracker.name.upper()}")
    logger.info(f"Target tracker: {opposite_tracker.name.upper()}")
    logger.info(f"List: {list_type}")
    logger.info(f"Rows: {len(entries)}")
    logger.info("Matching mode: Edition-aware")
    logger.info(f"Candidate policy: {candidate_policy.value}")
    if candidate_policy != CandidatePolicy.STANDARD:
        logger.info(f"Policy rules: evaluating {len(entries)} source torrent(s) at startup.")

    source_client = GazelleServiceAdapter(source_tracker)
    target_client = GazelleServiceAdapter(opposite_tracker)
    skipped = 0
    candidates: list[tuple[str, int]] = []
    policy_summary = PolicySummary()
    lookup_cache = _ProfileLookupCache()
    progress = _ProgressState(total=len(entries), started_at=time.monotonic())

    # A pacing wait triggered by any entry's API call also goes through
    # log.status() -- live_progress() braces it under the progress heartbeat
    # line instead of clobbering it, matching the same [Task N of M] / wait
    # pairing group_search.py uses.
    with logger.get_logger().live_progress():
        heartbeat_task = asyncio.create_task(_progress_heartbeat(progress))
        try:
            total = len(entries)
            for idx, entry in enumerate(entries, start=1):
                group_id = entry.group_id if entry.group_id is not None else "?"
                torrent_id = entry.torrent_id if entry.torrent_id is not None else "?"
                timing_phrase = build_task_timing_phrase(
                    total=total,
                    completed=idx - 1,
                    started_at=progress.started_at,
                )
                logger.progress(f"[Task {idx} of {total}] · {timing_phrase}")
                # Populate the live task line immediately (not just via the
                # periodic heartbeat or after this entry finishes) so a
                # pacing wait during this entry's own API calls has
                # something to brace under from the start.
                logger.get_logger().set_live_task(lambda: _render_progress_line(progress))
                logger.info(
                    f"{source_tracker.name.lower()} group #{group_id} "
                    f"torrent #{torrent_id} '{entry.group_name or ''}'",
                    indent=3,
                )
                try:
                    evaluation, was_skipped = await run_with_retries(
                        lambda: _evaluate_profile_entry(
                            entry,
                            source_tracker,
                            opposite_tracker,
                            source_client,
                            target_client,
                            candidate_policy=candidate_policy,
                            lookup_cache=lookup_cache,
                        ),
                        max_attempts=PROFILE_ENTRY_MAX_ATTEMPTS,
                        on_retry=lambda attempt, max_attempts, delay, exc: logger.warning(
                            f"Transient profile entry failure ({source_tracker.name.upper()} group #{group_id} torrent #{torrent_id}); "
                            f"retrying in {delay}s (attempt {attempt}/{max_attempts}): {describe_exception(exc)}"
                        ),
                    )
                except Exception as exc:  # pragma: no cover - guard for network/API errors
                    if isinstance(exc, rate_limits.PacingCoordinationUnavailable) and not run_ending_reason(exc):
                        raise
                    if (why := run_ending_reason(exc)) is not None:
                        skipped += total - idx + 1  # this row and all that follow
                        logger.error(f"Search ended at row {idx} of {total}. {why} Results so far are kept.")
                        break
                    if not logger.was_reported(exc):
                        logger.warning(
                            f"Entry failed after retries ({source_tracker.name.upper()} group #{group_id} torrent #{torrent_id}): {exc}"
                        )
                    was_skipped = True

                if was_skipped:
                    skipped += 1
                else:
                    policy_summary.merge(evaluation.policy_summary)
                    for message in evaluation.suppressed_messages:
                        logger.info(message, indent=3)
                    if evaluation.candidate_urls:
                        logger.info(
                            f"Candidate found: {len(evaluation.candidate_urls)} candidate(s) "
                            f"for source torrent #{entry.torrent_id}",
                            indent=3,
                        )
                        candidates.extend(evaluation.candidate_urls)
                    elif evaluation.suppressed_messages:
                        logger.info("Suppressed. Not a candidate.", indent=3)
                    else:
                        logger.info("Match found on target. Not a candidate.", indent=3)

                progress.completed = idx
                logger.get_logger().set_live_task(lambda: _render_progress_line(progress))
                if not was_skipped and idx < total:
                    await asyncio.sleep(0.01)
        finally:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
            logger.get_logger().clear_status()
            await source_client.close()
            await target_client.close()
            if candidate_policy != CandidatePolicy.STANDARD:
                logger.info("[Policy Summary]")
                for line in policy_summary.lines():
                    logger.info(line, indent=3)
            logger.get_logger().log(f"Output mirrored to {log_path}", "[INFO] ")
            logger.get_logger().close()

    processed = len(entries) - skipped
    return ProfileSearchResult(
        list_type=list_type,
        processed=processed,
        skipped=skipped,
        candidate_urls=candidates,
        policy_summary=policy_summary,
    )
