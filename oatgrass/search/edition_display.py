"""Format edition data for display (Stage 3)."""

from __future__ import annotations

from typing import Callable, List

from oatgrass.search.edition_matcher import EditionMatch


EmitFunc = Callable[..., None]


def display_edition_matches(
    matches: List[EditionMatch],
    min_confidence: int,
    emit_func: EmitFunc,
    base_indent: int = 0,
) -> None:
    """Display edition matching results (Stage 4)."""
    emit_func(f"Minimum edition score: {min_confidence} points", indent=base_indent)

    matched_count = sum(1 for m in matches if m.target_edition is not None)

    for idx, match in enumerate(matches, 1):
        if match.target_edition:
            emit_func(f"Source Edition {idx}: matches target", indent=base_indent)
            emit_func(
                f"Edition score: {match.confidence} points ({_format_contributions(match.contributions)})",
                indent=base_indent + 4,
            )
        else:
            emit_func(f"Source Edition {idx}: no match in target", indent=base_indent)

    emit_func(f"Matched ({matched_count}/{len(matches)}) Editions", indent=base_indent)


def _format_contributions(contributions: dict) -> str:
    """Format confidence contributions breakdown."""
    parts = []
    if "year" in contributions:
        parts.append(f"Year {contributions['year']}/50")
    if "title" in contributions:
        parts.append(f"Title {contributions['title']}/25")
    if "catalog" in contributions:
        parts.append(f"Catalog {contributions['catalog']}/15")
    if "label" in contributions:
        parts.append(f"Label {contributions['label']}/10")
    if contributions.get("size_bonus", 0) > 0:
        parts.append(f"Size +{contributions['size_bonus']}")
    return "; ".join(parts)
