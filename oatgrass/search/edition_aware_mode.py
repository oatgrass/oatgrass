"""Edition-aware search mode wrapper."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace

from oatgrass.config import TrackerConfig
from oatgrass.search.gazelle_client import GazelleServiceAdapter
from oatgrass.search.edition_parser import parse_group_from_browse, parse_group_from_collage_entry, parse_group_hybrid
from oatgrass.search.edition_matcher import match_editions
from oatgrass.search.edition_comparison import EditionComparison, compare_editions, display_edition_comparisons, status_text
from oatgrass.search.edition_display import display_edition_matches
from oatgrass.search.upload_candidates import UploadCandidate, elect_edition_leaders, find_upload_candidates
from oatgrass.search.candidate_policy import (
    CandidatePolicy,
    PolicySummary,
    apply_candidate_policy,
)
from oatgrass.search.policy_enrichment import enrich_red_policy_fields
from oatgrass.search.resilience import group_and_torrents, music_search_results, torrents_known
from oatgrass.search.types import GroupInfo
from oatgrass.search.depth import LEVEL_EDITION, LEVEL_ENCODING, LEVEL_GROUP, LEVEL_MEDIA, Depth, describe_beyond_depth, describe_depth_requirement, describe_level, keep_level
from oatgrass.search.formatters import format_group_pair
from oatgrass.search.parsers import build_search_context, group_id
from oatgrass.search.url_utils import torrent_url
from oatgrass.tracker_profile import behaves_as, tracker_needs_policy_enrichment
from oatgrass import run_record
from oatgrass.run_record import recorder


_LEVEL_ORDER = (LEVEL_GROUP, LEVEL_MEDIA, LEVEL_EDITION, LEVEL_ENCODING)
_PLURALS = {"new edition": "new editions", "new encoding": "new encodings", "new group": "new groups"}


def _format_candidate_breakdown(candidates: list[UploadCandidate]) -> str:
    """``1 new edition, 2 new media``: what kind of gap each candidate fills."""
    counts = Counter(candidate.level for candidate in candidates)
    order = [level for level in _LEVEL_ORDER if counts[level]]
    order += sorted(level for level in counts if level not in _LEVEL_ORDER)
    parts = []
    for level in order:
        name = describe_level(level) if level else "unclassified"
        parts.append(f"{counts[level]} {_PLURALS.get(name, name) if counts[level] != 1 else name}")
    return ", ".join(parts)


FoundPriorities = dict[int, tuple[int, str]]


def found_priorities(candidates: list[UploadCandidate]) -> FoundPriorities:
    """Each candidate's priority and level before policy, by torrent ID."""
    return {c.source_torrent.torrent_id: (c.priority, c.level) for c in candidates}


def describe_priority(candidate: UploadCandidate, found: FoundPriorities) -> tuple[str, dict]:
    """``priority 30: new edition 50, not perfect −20`` and its parts.

    A missing edition whose first leader the policy rejected re-elects another
    of its torrents to the edition level (+40, see ``elect_edition_leaders``).
    That belongs to what was found, so the policy part is only the policy's
    own adjustment.
    """
    priority, level = found.get(candidate.source_torrent.torrent_id, (candidate.priority, candidate.level))
    base = priority + (40 if candidate.level == LEVEL_EDITION and level != LEVEL_EDITION else 0)
    adjustment = candidate.priority - base
    text = f"priority {candidate.priority}: {describe_level(candidate.level)} {base}"
    if adjustment > 0:
        text += f", perfect +{adjustment}"
    elif adjustment < 0:
        text += f", not perfect −{-adjustment}"
    return text, {"found": base, "policy": adjustment}


def note_policy_outcome(
    policy_outcome, found: FoundPriorities | None = None, policy: CandidatePolicy = CandidatePolicy.STANDARD
) -> None:
    """Record the final status of every torrent the policy kept or suppressed."""
    found = found or {}
    for item in policy_outcome.suppressed:
        recorder.note_torrent(
            item.candidate.source_torrent,
            status=run_record.STATUS_SUPPRESSED,
            reason=item.status(policy), reason_code=item.reason_code,
            priority=item.candidate.priority,
            level=item.candidate.level,
        )
    for c in policy_outcome.candidates:
        _text, parts = describe_priority(c, found)
        recorder.note_torrent(
            c.source_torrent, status=run_record.STATUS_CANDIDATE, priority=c.priority, level=c.level,
            priority_parts=parts,
        )


async def load_target_group(client: GazelleServiceAdapter, hit: dict, tracker_name: str) -> GroupInfo:
    """The album that a search found, with its editions. Raises if the tracker's answers don't say what it holds."""
    # RED's search results lack edition details. So does any result that doesn't say what the torrents are.
    if behaves_as(tracker_name) != "red" and torrents_known(hit.get("torrents")):
        return parse_group_from_browse(hit, tracker_name.upper())
    group_id = int(hit["groupId"])
    group, torrents = group_and_torrents(
        await client.get_group(group_id), "Target group", group_id, hit.get("torrents")
    )
    return parse_group_hybrid(group, torrents, hit, tracker_name.upper())


async def load_source_group(entry: dict, source_tracker: TrackerConfig, source_client: GazelleServiceAdapter) -> GroupInfo:
    """The source album with its editions. Raises if the tracker's answers don't say what it holds."""
    is_red = behaves_as(source_tracker.name) == "red"
    if not is_red:
        # OPS: the collage entry already carries every torrent with its media and
        # remaster fields, so build the group from it. Each OPS call is costly;
        # this skips a torrentgroup.
        if (listed := parse_group_from_collage_entry(entry, source_tracker.name.upper())) is not None:
            return listed

    # RED: the full torrentgroup. OPS, when the entry has no usable torrent list: ask for this very
    # group. A search by name could find another album, or nothing, and costs more on OPS (10,000 units, not 6,000).
    source_gid = group_id(entry)
    group, torrents = group_and_torrents(
        await source_client.get_group(source_gid), "Source group", source_gid, entry.get("torrents")
    )
    browse_result = None
    if is_red and any(torrent.get("editionId") is None for torrent in torrents):
        # A search adds the missing edition IDs
        context = build_search_context(entry)
        browse = await source_client.search(artistname=context.artist, groupname=context.album, year=context.year)
        browse_result = next(
            (row for row in music_search_results(browse) if str(row.get("groupId")) == str(source_gid)), None
        )
    return parse_group_hybrid(group, torrents, browse_result, source_tracker.name.upper())


def _note_compared_torrents(comparisons: list[EditionComparison], target_name: str) -> tuple[int, int]:
    """Record every torrent that is no candidate. Returns how many are skipped as lossy, and how many are uncertain.

    A missing lossy copy and a conflicting size are both distinct from a match.
    """
    skipped_lossy = uncertain = 0
    for comp in comparisons:
        for media_comp in comp.media_comparisons:
            for enc in media_comp.encodings:
                if enc.source_torrent is None or enc.is_upload_candidate:
                    continue
                target = enc.target_torrent or enc.other_edition
                if target is None:
                    status = run_record.STATUS_NOT_NEEDED
                    skipped_lossy += 1
                elif enc.size_match in ("different", "unknown"):
                    status = run_record.STATUS_UNCERTAIN
                    uncertain += 1
                else:
                    status = run_record.STATUS_ON_TARGET
                recorder.note_torrent(
                    enc.source_torrent, status=status, reason=status_text(enc, target_name),
                    reason_code="lossless_available" if not target else "other_edition" if enc.other_edition else "paired",
                    target_id=target.torrent_id if target else None, size_match=enc.size_match,
                )
    return skipped_lossy, uncertain


async def process_entry_edition_aware(
    entry: dict,
    source_tracker: TrackerConfig,
    opposite_tracker: TrackerConfig,
    source_client: GazelleServiceAdapter,
    target_client: GazelleServiceAdapter,
    emit_func,
    abbrev: bool,
    target_result: dict,
    candidate_policy: CandidatePolicy = CandidatePolicy.STANDARD,
    enrichment_cache: dict[int, dict] | None = None,
    emit_result_candidate_func=None,
    emit_result_duplicate_func=None,
    emit_result_filtered_func=None,
    depth: Depth = Depth.EDITIONS,
    emit_result_possible_func=None,
) -> tuple[int, list[tuple[str, int, str]], list[str], PolicySummary]:
    """Compare one album edition by edition with ``target_result``, the album that the search found.

    Returns:
        (target_group_id, list_of_(url, priority, level)_tuples, suppression_messages, policy_summary)
    """
    source_group = await load_source_group(entry, source_tracker, source_client)
    target_group = await load_target_group(target_client, target_result, opposite_tracker.name)

    # Match editions and find candidates
    matches = match_editions(source_group, target_group, min_confidence=25)
    comparisons = compare_editions(matches, target_group)
    # Depth chooses which results count; filtering here, before policy lookups, also
    # spares the policy any work on results that would be dropped. Candidates of a
    # missing edition stay in until after policy: if the policy rejects the edition's
    # leader, another torrent of that edition is promoted (and then depth-filtered).
    found = find_upload_candidates(comparisons)
    target_name = opposite_tracker.name.upper()
    # Final status of every torrent the comparison called a candidate, decided
    # after depth and policy: the tree and the verdict must tell the same story.
    final_statuses: dict[int, str] = {}
    beyond_depth = 0

    def drop_beyond_depth(candidate: UploadCandidate) -> None:
        nonlocal beyond_depth
        beyond_depth += 1
        status = describe_beyond_depth(candidate.level, depth)
        final_statuses[candidate.source_torrent.torrent_id] = status
        recorder.note_torrent(
            candidate.source_torrent, status=run_record.STATUS_BEYOND_DEPTH, reason=status, level=candidate.level
        )

    skipped_lossy, uncertain = _note_compared_torrents(comparisons, target_name)
    candidates = []
    for c in found:
        if c.edition_missing or keep_level(c.level, depth):
            candidates.append(c)
        else:
            drop_beyond_depth(c)
    if candidate_policy != CandidatePolicy.STANDARD and tracker_needs_policy_enrichment(source_tracker.name):
        await enrich_red_policy_fields(source_client, candidates, torrent_payload_cache=enrichment_cache)
    found_priority = found_priorities(candidates)
    policy_outcome = apply_candidate_policy(candidates, policy=candidate_policy)
    for item in policy_outcome.suppressed:
        final_statuses[item.candidate.source_torrent.torrent_id] = item.status(candidate_policy)
    kept = []
    for c in elect_edition_leaders(policy_outcome.candidates):
        if keep_level(c.level, depth):
            kept.append(c)
            final_statuses[c.source_torrent.torrent_id] = (
                f"Candidate ({describe_priority(c, found_priority)[0]})"
            )
        else:
            drop_beyond_depth(c)
    policy_outcome = replace(policy_outcome, candidates=kept)
    recorder.note_editions(target_group, comparisons)
    note_policy_outcome(policy_outcome, found_priority, candidate_policy)
    recorder.set_target(target_name, target_group.group_id)
    suppression_messages = [
        item.message(torrent_url(source_tracker, item.candidate.source_torrent.torrent_id))
        for item in policy_outcome.suppressed
    ]

    # Normal/debug mode: show detailed edition analysis (compact mode skips it)
    if not abbrev:
        emit_func(
            format_group_pair(source_tracker.name, group_id(entry), opposite_tracker.name, target_group.group_id),
            indent=3,
        )

        emit_func("")
        emit_func("Edition Matching:", indent=3)
        display_edition_matches(matches, min_confidence=25, emit_func=emit_func, base_indent=3)

        emit_func("")
        emit_func("Media/Encoding Comparison:", indent=3)
        display_edition_comparisons(
            comparisons,
            source_tracker.name.upper(),
            target_name,
            emit_func=emit_func,
            base_indent=3,
            show_tracker_summary=False,
            final_statuses=final_statuses,
        )

    if policy_outcome.candidates:
        urls_with_priority = [
            (torrent_url(source_tracker, c.source_torrent.torrent_id), c.priority, c.level)
            for c in policy_outcome.candidates
        ]
        recorder.set_result(run_record.CANDIDATE, candidates=urls_with_priority)
        if not abbrev:
            # A found upload candidate is a positive result, not a warning
            # about the run -- gets the same [Result: candidate] vocabulary
            # group_search.py uses for its own match verdicts.
            (emit_result_candidate_func or emit_func)(
                f"Found match. Candidates: {_format_candidate_breakdown(policy_outcome.candidates)}.",
                indent=3,
            )
        return target_group.group_id, urls_with_priority, suppression_messages, policy_outcome.summary

    if uncertain:
        recorder.set_result(run_record.POSSIBLE_CANDIDATE, reason_code="uncertain_size")
        if emit_result_possible_func or not abbrev:
            noun = "torrent" if uncertain == 1 else "torrents"
            (emit_result_possible_func or emit_func)(
                f"Check {uncertain} {noun} by hand. Sizes differ or are unknown.", indent=3
            )
    elif found or skipped_lossy:
        recorder.set_result(run_record.FILTERED)
        if not abbrev:
            reasons = []
            if beyond_depth:
                reasons.append(f"{beyond_depth} skipped ({describe_depth_requirement(depth)})")
            if policy_outcome.suppressed:
                by = "by policy" if beyond_depth else "skipped by policy"
                reasons.append(f"{len(policy_outcome.suppressed)} {by} ({candidate_policy.value})")
            if skipped_lossy:
                noun = "torrent" if skipped_lossy == 1 else "torrents"
                reasons.append(f"{skipped_lossy} lossy {noun} skipped because a lossless copy exists")
            (emit_result_filtered_func or emit_func)(
                f"Found match. No candidates: {', '.join(reasons)}.", indent=3
            )
    else:
        recorder.set_result(run_record.DUPLICATE)
        if not abbrev:
            (emit_result_duplicate_func or emit_func)(
                f"All compared torrents match on {target_name} within the size tolerance.", indent=3
            )
    return target_group.group_id, [], suppression_messages, policy_outcome.summary
