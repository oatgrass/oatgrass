"""Match editions between source and target trackers (Stage 4)."""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import combinations
from typing import Dict, List, Optional

from oatgrass.search.types import EditionInfo, GroupInfo
from oatgrass.text import fold


@dataclass
class EditionMatch:
    """Matched edition pair with confidence score."""
    source_edition: EditionInfo
    target_edition: Optional[EditionInfo]
    confidence: int
    contributions: Dict[str, int]


def _optimal_pairs(scores: list[list[int]]) -> list[tuple[int, int]]:
    """Maximize total confidence by augmenting the matching one row at a time."""
    if not scores or not scores[0]:
        return []
    # Assign every row on the smaller side, then restore source indices.
    if len(scores) > len(scores[0]):
        return sorted((j, i) for i, j in _optimal_pairs(list(map(list, zip(*scores)))))

    rows, cols = len(scores), len(scores[0])
    row_price = [0] * rows
    col_price = [0] * cols
    row_match = [-1] * rows
    col_match = [-1] * cols

    for start in range(rows):
        distance = [float("inf")] * cols
        parent = [-1] * cols
        visited_rows = []
        visited_cols = []
        # Reverse order and swap removal make ties deterministic. Prefer a
        # free column at equal distance so a constant matrix pairs by index.
        remaining = list(reversed(range(cols)))
        row = start
        cost = 0
        while True:
            visited_rows.append(row)
            best = 0
            for k, col in enumerate(remaining):
                candidate = cost - scores[row][col] - row_price[row] - col_price[col]
                if candidate < distance[col]:
                    distance[col] = candidate
                    parent[col] = row
                if distance[col] < distance[remaining[best]] or (
                    distance[col] == distance[remaining[best]] and col_match[col] == -1
                ):
                    best = k
            col = remaining[best]
            remaining[best] = remaining[-1]
            remaining.pop()
            visited_cols.append(col)
            cost = distance[col]
            if col_match[col] == -1:
                break
            row = col_match[col]

        # Update dual prices so every edge on the shortest path has zero
        # reduced cost, then flip matched and unmatched edges along it.
        row_price[start] += cost
        for i in visited_rows[1:]:
            row_price[i] += cost - distance[row_match[i]]
        for j in visited_cols:
            col_price[j] -= cost - distance[j]
        while col != -1:
            row = parent[col]
            col_match[col] = row
            row_match[row], col = col, row_match[row]

    return list(enumerate(row_match))


def match_editions(
    source_group: GroupInfo,
    target_group: Optional[GroupInfo],
    min_confidence: int = 50
) -> List[EditionMatch]:
    """Match source editions to target editions using optimal assignment.
    
    Uses Hungarian algorithm to find globally optimal edition matching,
    preventing greedy false positives where early matches block better matches.
    
    Args:
        source_group: Source tracker group with editions
        target_group: Target tracker group with editions (or None if not found)
        min_confidence: Minimum confidence threshold (0-100)
    
    Returns:
        List of EditionMatch objects
    """
    sources = source_group.editions
    # Without a target group, all source editions are unmatched
    targets = target_group.editions if target_group else []

    # Score ALL source-target pairs
    scores = [[_score_edition_match(source, target) for target in targets] for source in sources]

    # Apply the threshold after assignment and retain every source in order.
    assigned = dict(_optimal_pairs([[confidence for confidence, _ in row] for row in scores]))
    matches = []
    for i, source in enumerate(sources):
        match = EditionMatch(source, None, 0, {})
        if i in assigned:
            confidence, contributions = scores[i][assigned[i]]
            if confidence >= min_confidence:
                match = EditionMatch(source, targets[assigned[i]], confidence, contributions)
        matches.append(match)

    # Cross-match correction: check if swapping matches improves media alignment
    return _correct_cross_matches(matches, min_confidence)


def _media_types(edition: EditionInfo) -> set[str]:
    return {t.media for t in edition.torrents}


def _shared_media(first: EditionInfo, second: EditionInfo) -> int:
    return len(_media_types(first) & _media_types(second))


def _field_score(source: Optional[str], target: Optional[str], weight: int, both_empty: int) -> int:
    """How far one text field agrees, out of ``weight``. Nothing if only one side has it."""
    if source and target:
        return round(_string_similarity(source, target) * weight)
    return 0 if source or target else both_empty


def _score_edition_match(source: EditionInfo, target: EditionInfo) -> tuple[int, Dict[str, int]]:
    """Score edition match using TABLE 4.1 rubric.
    
    Returns:
        (total_confidence, contributions_dict)
    """
    # MEDIA VETO: If no overlapping media types, veto the match
    if not _shared_media(source, target):
        # No overlapping media - these are different editions
        return 0, {}
    
    contributions: Dict[str, int] = {}
    
    # Year (50% weight)
    year_score = 0
    if source.year and target.year:
        if source.year == target.year:
            year_score = 50
        elif abs(source.year - target.year) == 1:
            year_score = 48
    contributions["year"] = year_score
    
    # Title (25% weight). Both empty: minimal credit (Strategy A: Empty Title Penalty)
    contributions["title"] = _field_score(source.title, target.title, 25, both_empty=5)

    # Catalog Number (15% weight) and label (10% weight). Both empty: perfect match
    catalog_score = _field_score(source.catalog, target.catalog, 15, both_empty=15)
    contributions["catalog"] = catalog_score
    label_score = _field_score(source.label, target.label, 10, both_empty=10)
    contributions["label"] = label_score

    # Torrent Size Bonus (+10% per matching torrent)
    size_bonus = _calculate_size_bonus(source, target)
    contributions["size_bonus"] = size_bonus
    
    # Strategy D: Metadata Match Requirement
    # Require at least ONE of (catalog, label) to score >50% similarity
    catalog_match = catalog_score > 7  # >50% of 15
    label_match = label_score > 5  # >50% of 10
    
    if not (catalog_match or label_match):
        # Neither catalog nor label match sufficiently - veto the match
        return 0, {}

    # YEAR VETO: years apart *and* another catalogue number make another pressing, whatever the
    # label says. A blank number proves nothing: WEB editions often carry the album's first year.
    if (
        source.year and target.year and not year_score and not size_bonus
        and source.catalog and target.catalog
        and _catalog_key(source.catalog) != _catalog_key(target.catalog)
    ):
        return 0, {}

    total = sum(contributions.values())
    return min(total, 150), contributions  # Cap at 150% (100% base + 50% bonus max)


def _catalog_key(catalog: str) -> str:
    """Letters and digits only: trackers write "7599-27391-2" and "7599 27391 2"."""
    return "".join(filter(str.isalnum, fold(catalog)))


def _string_similarity(s1: str, s2: str) -> float:
    """Similarity (0.0 to 1.0), ignoring case, entities, accents and styles of quote and hyphen."""
    s1_norm = fold(s1)
    s2_norm = fold(s2)
    if not s1_norm or not s2_norm:
        return 0.0
    
    if s1_norm == s2_norm:
        return 1.0
    
    return SequenceMatcher(None, s1_norm, s2_norm).ratio()


def sizes_match(size1: int | None, size2: int | None) -> bool:
    """Check if two torrent sizes match (exact or within 0.1% tolerance).

    Returns False if either size is None.
    """
    if size1 is None or size2 is None:
        return False
    if size1 == size2:
        return True
    diff = abs(size1 - size2)
    larger = max(size1, size2)
    return (diff / larger) < 0.001  # 0.1% tolerance


def _size_confidence_bonus(size1: int, size2: int) -> int:
    """Calculate confidence bonus for size matching.
    
    Returns:
        10 for exact match, 8 for fuzzy match (<0.1%), 0 for no match
    """
    if size1 == size2:
        return 10  # Exact match
    if sizes_match(size1, size2):
        return 8  # Fuzzy match (within 0.1%)
    return 0  # No match


def _calculate_size_bonus(source: EditionInfo, target: EditionInfo) -> int:
    """Calculate torrent size matching bonus (10% exact, 8% fuzzy per match, max 50%)."""
    # Sizes of the target's torrents by (media, encoding); there may be several rips of one kind
    target_map: Dict[tuple, List[int]] = {}
    for t in target.torrents:
        key = (t.media.lower(), t.encoding.lower())
        target_map.setdefault(key, []).append(t.size)
    
    # Count matching sizes with bonus scoring
    total_bonus = 0
    for source_torrent in source.torrents:
        key = (source_torrent.media.lower(), source_torrent.encoding.lower())
        if key in target_map:
            total_bonus += max(_size_confidence_bonus(source_torrent.size, size) for size in target_map[key])
    
    return min(total_bonus, 50)  # Cap at 50%


def _correct_cross_matches(matches: List[EditionMatch], min_confidence: int = 0) -> List[EditionMatch]:
    """Check if swapping matched editions improves media alignment.

    Example: If Edition A (CD) matched to Edition X (SACD) and
             Edition B (SACD) matched to Edition Y (CD),
             swap to A->Y and B->X for better media alignment.

    Each pair is judged on the *current* assignment (an earlier swap changes it), so
    the result stays one-to-one. A swapped pair is re-scored with the normal rubric
    and kept only if neither new pair is vetoed or falls below ``min_confidence``.
    """
    candidate_indexes = [i for i, m in enumerate(matches) if m.target_edition and m.confidence >= 80]

    for i, j in combinations(candidate_indexes, 2):
        # live, not a stale snapshot
        source_i, target_i = matches[i].source_edition, matches[i].target_edition
        source_j, target_j = matches[j].source_edition, matches[j].target_edition

        current_total = _shared_media(source_i, target_i) + _shared_media(source_j, target_j)
        swapped_total = _shared_media(source_i, target_j) + _shared_media(source_j, target_i)
        if swapped_total <= current_total:
            continue

        score_i, contributions_i = _score_edition_match(source_i, target_j)
        score_j, contributions_j = _score_edition_match(source_j, target_i)
        if min(score_i, score_j) <= 0 or min(score_i, score_j) < min_confidence:
            continue  # the swap would pair editions the rubric vetoes or rejects

        matches[i] = EditionMatch(source_i, target_j, score_i, contributions_i)
        matches[j] = EditionMatch(source_j, target_i, score_j, contributions_j)

    return matches
