"""Policy rules for candidate eligibility, suppression, and score adjustments."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import re

from oatgrass.search.upload_candidates import UploadCandidate


class CandidatePolicy(str, Enum):
    STANDARD = "standard"
    PERFECT = "perfect"
    PERFECTER = "perfecter"


@dataclass(frozen=True)
class SuppressedCandidate:
    candidate: UploadCandidate
    reason_code: str
    reason_text: str
    # Why, in a few words: "not FLAC", "SACD", "16-bit vinyl, 24-bit exists".
    short_reason: str

    def status(self, policy: "CandidatePolicy") -> str:
        """``Skipped: not FLAC (perfecter)``."""
        return f"Skipped: {self.short_reason} ({policy.value})"

    def message(self, url: str) -> str:
        """The line that names the torrent, by its link, and the whole reason."""
        return f"Suppressed: {url} ({self.reason_text.removeprefix('Suppressed: ')})"


@dataclass
class PolicySummary:
    promoted: int = 0
    demoted: int = 0
    excluded_by_policy: int = 0
    duplicate_24bit: int = 0

    @property
    def suppressed_total(self) -> int:
        return self.excluded_by_policy + self.duplicate_24bit

    def lines(self) -> list[str]:
        return [
            f"Promoted: {self.promoted}",
            f"Demoted: {self.demoted}",
            f"Excluded by policy: {self.excluded_by_policy}",
            f"Dropped duplicate 24-bit Vinyl: {self.duplicate_24bit}",
            f"Suppressed total: {self.suppressed_total}",
        ]

    def merge(self, other: "PolicySummary") -> None:
        self.promoted += other.promoted
        self.demoted += other.demoted
        self.excluded_by_policy += other.excluded_by_policy
        self.duplicate_24bit += other.duplicate_24bit


@dataclass(frozen=True)
class PolicyOutcome:
    candidates: list[UploadCandidate]
    suppressed: list[SuppressedCandidate]
    summary: PolicySummary


_MISSING_LINEAGE_RE = re.compile(r"(missing lineage|lineage missing|no[\s_-]*lineage)", re.IGNORECASE)
_BAD_NO_CHECKSUM_RE = re.compile(r"(bad[\s_-]*no[\s_-]*checksum|no[\s_-]*checksum)", re.IGNORECASE)
_PERFECT_LINEAGE_MEDIA = {"vinyl", "sacd", "dat", "cassette"}
_PERFECTER_ALLOWED_MEDIA = {"cd", "vinyl"}


def parse_candidate_policy(*, perfect: bool, perfecter: bool) -> CandidatePolicy:
    """Resolve policy from CLI-style flags. perfecter wins when both are set."""
    if perfecter:
        return CandidatePolicy.PERFECTER
    if perfect:
        return CandidatePolicy.PERFECT
    return CandidatePolicy.STANDARD


def apply_candidate_policy(
    candidates: list[UploadCandidate],
    *,
    policy: CandidatePolicy,
) -> PolicyOutcome:
    if policy == CandidatePolicy.STANDARD:
        sorted_candidates = sorted(candidates, key=lambda c: c.priority, reverse=True)
        return PolicyOutcome(candidates=sorted_candidates, suppressed=[], summary=PolicySummary())

    suppressed: list[SuppressedCandidate] = []
    scored: list[tuple[UploadCandidate, bool]] = []
    for candidate in candidates:
        exclusion = _exclusion(candidate, policy)
        if exclusion is not None:
            suppressed.append(exclusion)
            continue
        is_perfect = _is_perfect(candidate, policy)
        priority = candidate.priority + (20 if is_perfect else -20)
        scored.append((replace(candidate, priority=priority), is_perfect))

    if policy == CandidatePolicy.PERFECTER:
        dropped = _apply_perfecter_vinyl_rules([candidate for candidate, _ in scored])
        suppressed.extend(dropped)
        drop_ids = {item.candidate.source_torrent.torrent_id for item in dropped}
        scored = [item for item in scored if item[0].source_torrent.torrent_id not in drop_ids]

    promoted = sum(is_perfect for _, is_perfect in scored)
    duplicates = sum(item.reason_code == "duplicate_vinyl_24bit" for item in suppressed)
    summary = PolicySummary(
        promoted=promoted,
        demoted=len(scored) - promoted,
        excluded_by_policy=len(suppressed) - duplicates,
        duplicate_24bit=duplicates,
    )
    accepted = sorted((candidate for candidate, _ in scored), key=lambda c: c.priority, reverse=True)
    return PolicyOutcome(candidates=accepted, suppressed=suppressed, summary=summary)


def _media(candidate: UploadCandidate) -> str:
    return (candidate.media or "").strip().lower()


def _exclusion(candidate: UploadCandidate, policy: CandidatePolicy) -> SuppressedCandidate | None:
    """Why the candidate alone, whatever else was found, is not wanted; None if it may stay."""
    if not is_flac(candidate):
        return SuppressedCandidate(
            candidate=candidate,
            reason_code="excluded_non_flac",
            reason_text="Suppressed: non-FLAC encoding is excluded by policy.",
            short_reason="not FLAC",
        )
    if policy == CandidatePolicy.PERFECTER and _media(candidate) not in _PERFECTER_ALLOWED_MEDIA:
        return SuppressedCandidate(
            candidate=candidate,
            reason_code="excluded_media",
            reason_text=f"Suppressed: media '{candidate.media}' is excluded in perfecter mode.",
            short_reason=candidate.media or "media not allowed",
        )
    return None


def _is_perfect(candidate: UploadCandidate, policy: CandidatePolicy) -> bool:
    media = _media(candidate)
    if media == "cd":
        return _is_perfect_cd(candidate)
    if media not in _PERFECT_LINEAGE_MEDIA:
        # WEB FLAC is allowed in perfect mode but does not count as perfect quality.
        return False
    if policy == CandidatePolicy.PERFECTER and media == "vinyl" and not _is_24bit(candidate):
        # Perfecter prefers 24-bit Vinyl, but 16-bit Vinyl can remain when no 24-bit exists.
        return False
    return not _has_missing_lineage(candidate.source_torrent)


def needs_vinyl_editions(candidates: list[UploadCandidate]) -> bool:
    """Does Perfecter need more than the artist page to tell vinyl pressings apart?"""
    vinyl = [c for c in candidates if c.media.strip().lower() == "vinyl" and is_flac(c)]
    return len(vinyl) > 1 and any(_is_24bit(c) for c in vinyl) and any(c.edition_id is None for c in vinyl)


def _apply_perfecter_vinyl_rules(candidates: list[UploadCandidate]) -> list[SuppressedCandidate]:
    """The vinyl to leave out: all but the best 24-bit rip of each edition that has one."""
    vinyl_by_edition: dict[tuple, list[UploadCandidate]] = {}
    for candidate in candidates:
        if _media(candidate) == "vinyl":
            vinyl_by_edition.setdefault(_edition_key(candidate), []).append(candidate)

    suppressed: list[SuppressedCandidate] = []
    for group in vinyl_by_edition.values():
        vinyl_24bit = [candidate for candidate in group if _is_24bit(candidate)]
        if not vinyl_24bit:
            continue

        for candidate in group:
            if _is_24bit(candidate):
                continue
            suppressed.append(
                SuppressedCandidate(
                    candidate=candidate,
                    reason_code="excluded_vinyl_not_24bit",
                    reason_text="Suppressed: vinyl is not 24-bit and 24-bit Vinyl exists in the same edition.",
                    short_reason="16-bit vinyl, 24-bit exists",
                )
            )

        winner = max(vinyl_24bit, key=lambda c: (c.priority, c.size, -c.source_torrent.torrent_id))
        winner_id = winner.source_torrent.torrent_id
        for candidate in vinyl_24bit:
            if candidate.source_torrent.torrent_id == winner_id:
                continue
            suppressed.append(
                SuppressedCandidate(
                    candidate=candidate,
                    reason_code="duplicate_vinyl_24bit",
                    reason_text=f"Suppressed: duplicate 24-bit Vinyl in the same edition; kept torrent #{winner_id}.",
                    short_reason=f"duplicate 24-bit vinyl, kept #{winner_id}",
                )
            )
    return suppressed


def _edition_key(candidate: UploadCandidate) -> tuple[int | None, int, str, str, str]:
    # Label and catalogue number keep editions apart when edition_id is None
    # (editions rebuilt from a collage entry carry no tracker edition ID).
    if candidate.edition_id is not None:
        # A real tracker edition ID is authoritative; torrents that share it are one
        # edition even if their raw remaster fields differ.
        return (candidate.edition_id, 0, "", "", "")
    source = candidate.source_torrent
    return (
        candidate.edition_id,
        candidate.edition_year,
        candidate.edition_title,
        (source.remaster_label or "").strip(),
        (source.remaster_catalog or "").strip(),
    )


def is_flac(candidate: UploadCandidate) -> bool:
    return "flac" in (candidate.source_torrent.format or "").lower()


def _is_24bit(candidate: UploadCandidate) -> bool:
    return "24bit" in (candidate.encoding or "").replace("-", "").lower()


def _is_perfect_cd(candidate: UploadCandidate) -> bool:
    source = candidate.source_torrent
    if _is_24bit(candidate):
        return False
    return (
        bool(source.has_log)
        and bool(source.has_cue)
        and int(source.log_score or 0) == 100
        and _has_cd_checksum(source)
    )


def _has_missing_lineage(source_torrent) -> bool:
    texts = [*(source_torrent.trumpable_reasons or []), source_torrent.description or ""]
    return any(_MISSING_LINEAGE_RE.search(str(text)) for text in texts)


def _has_cd_checksum(source_torrent) -> bool:
    if source_torrent.log_checksum is not None:
        return bool(source_torrent.log_checksum)

    if any(_BAD_NO_CHECKSUM_RE.search(str(reason)) for reason in source_torrent.trumpable_reasons or []):
        return False

    # RED may omit logChecksum while still exposing overall trumpable status.
    return source_torrent.trumpable is False


def entry_fully_excluded_by_policy(entry: dict, policy: CandidatePolicy) -> int:
    """How many source torrents a collage entry lists when policy rejects them all, else 0.

    Lets a scan skip the target search for an album that could not yield a
    candidate: every torrent the entry lists is hard-excluded by policy (not
    FLAC, or media Perfecter does not allow). Only those two rules are used
    because the entry alone decides them. Rules that merely adjust priority,
    or that need a log or trumpable lookup, never exclude here. Anything
    unknown (no torrent list, a torrent that is not an object) returns 0, so
    the album is searched as before.
    """
    if policy == CandidatePolicy.STANDARD:
        return 0
    torrents = entry.get("torrents") if isinstance(entry, dict) else None
    if not isinstance(torrents, list) or not torrents:
        return 0
    for torrent in torrents:
        if not isinstance(torrent, dict):
            return 0
        fmt = str(torrent.get("format") or "").strip().lower()
        media = str(torrent.get("media") or "").strip().lower()
        if not fmt:
            return 0  # unknown format: do not guess, search as before
        if "flac" not in fmt:
            continue
        if policy == CandidatePolicy.PERFECTER:
            if not media:
                return 0
            if media not in _PERFECTER_ALLOWED_MEDIA:
                continue
        return 0
    return len(torrents)
