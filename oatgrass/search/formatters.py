from __future__ import annotations

from rich.text import Text

from oatgrass.config import TrackerConfig
from oatgrass import logger


def _plain(message: str) -> str:
    """Strip any Rich markup (e.g. a leftover [bold] emphasis tag, or a
    literal bracketed label like "[Target, OPS]" that Rich leaves untouched
    since it isn't a real style name) down to plain text. Severity is no
    longer inferred from tags here -- callers state it explicitly by which
    emit_* function they call, so a stray markup tag can't silently pick the
    wrong color the way a [red]/[yellow]/[green] tag used to."""
    return Text.from_markup(message).plain


def emit(message: str, indent: int = 0) -> None:
    """Emit a plain/info-level message to screen and log file via logger."""
    logger.get_logger().info(_plain(message), indent=indent)


def emit_warning(message: str, indent: int = 0) -> None:
    logger.get_logger().warning(_plain(message), indent=indent)


def emit_error(message: str, indent: int = 0) -> None:
    logger.get_logger().error(_plain(message), indent=indent)


def emit_success(message: str, indent: int = 0) -> None:
    logger.get_logger().success(_plain(message), indent=indent)


def emit_result_candidate(message: str, indent: int = 0) -> None:
    logger.get_logger().result_candidate(_plain(message), indent=indent)


def emit_result_possible_candidate(message: str, indent: int = 0) -> None:
    logger.get_logger().result_possible_candidate(_plain(message), indent=indent)


def emit_result_duplicate(message: str, indent: int = 0) -> None:
    logger.get_logger().result_duplicate(_plain(message), indent=indent)


def emit_result_filtered(message: str, indent: int = 0) -> None:
    logger.get_logger().result_filtered(_plain(message), indent=indent)


def emit_progress(message: str, indent: int = 0) -> None:
    logger.get_logger().progress(_plain(message), indent=indent)


def format_group_pair(
    source_tracker_name: str,
    source_gid: int | str | None,
    target_tracker_name: str,
    target_gid: int | None,
    *, searched: bool = True,
) -> str:
    """``RED group 104288 → OPS group 676698`` (or ``→ OPS: not found``): one form for both modes."""
    source = f"{source_tracker_name.upper()} group {source_gid if source_gid is not None else '?'}"
    if target_gid is None:
        result = "not found" if searched else "not searched"
        return f"{source} → {target_tracker_name.upper()}: {result}"
    return f"{source} → {target_tracker_name.upper()} group {target_gid}"


def format_album_label(artist: str | None, album: str | None, year: object = None) -> str:
    """``Artist — Album (1988)`` for the log, in full; "" when nothing is known."""
    artist_text = " ".join(str(artist or "").split())
    album_text = " ".join(str(album or "").split())
    text = f"{artist_text} — {album_text}" if artist_text and album_text else artist_text or album_text
    if text and year not in (None, "", 0):
        text = f"{text} ({year})"
    return text


def format_task_line(idx: int, total: int, timing_phrase: str, item: str = "") -> str:
    """``[Task 20 of 1566] Artist — Album (1988) · 3:19 elapsed · ~4h left (ETA 17:38)``."""
    head = f"[Task {idx} of {total}]"
    if item:
        head = f"{head} {item}"
    return f"{head} · {timing_phrase}"


def format_size(size: int | None) -> str:
    if size is None:
        return "unknown"
    return f"{size:,}"


def display_value(label: str, value: str) -> str:
    target_col = 40
    value_width = 15
    if len(label) >= target_col:
        return f"{label} {value.rjust(value_width)}"
    return f"{label.ljust(target_col)}{value.rjust(value_width)}"


def format_compact_candidates(
    idx: int,
    total: int,
    timing_phrase: str,
    source_tracker: TrackerConfig,
    source_gid: int | None,
    opposite_tracker: TrackerConfig,
    target_gid: int | None,
    candidates: list[tuple],
    item: str = "",
) -> str:
    """One compact line announcing the upload candidates found for an entry.

    ``[Task 61 of 274] Artist — Album (1999) · 16:30 elapsed · ~58m left (ETA 11:43) ·
    RED group 1334269 → OPS group 612878 · 1 candidate: URL (priority 30)``
    """
    pair = format_group_pair(source_tracker.name, source_gid, opposite_tracker.name, target_gid)
    noun = "candidate" if len(candidates) == 1 else "candidates"
    listing = ", ".join(f"{url} (priority {priority})" for url, priority, *_ in candidates)
    return f"{format_task_line(idx, total, timing_phrase, item)} · {pair} · {len(candidates)} {noun}: {listing}"


def format_compact_result(
    idx: int,
    total: int,
    timing_phrase: str,
    source_tracker: TrackerConfig,
    source_gid: int,
    opposite_tracker: TrackerConfig,
    target_gid: int | None,
    source_max: int | None,
    target_max: int | None,
    tier_used: int = 1,
    cross_upload_url: str | None = None,
    item: str = "",
) -> str:
    """One compact line for a group-level (basic) result.

    Compact mode is a density trade (one line per entry), not an information
    cut: it carries the same names, timing and group IDs as Normal mode.
    """
    head = f"{format_task_line(idx, total, timing_phrase, item)} · "
    head += format_group_pair(source_tracker.name, source_gid, opposite_tracker.name, target_gid)
    if tier_used > 1 and target_gid is not None:
        head += f" (found by tier {tier_used})"

    if target_gid is None:
        return f"{head} · explore {cross_upload_url}"
    if source_max is None or target_max is None:
        return f"{head} · largest torrent size unknown"
    if source_max == target_max:
        return f"{head} · largest torrent {format_size(source_max)} bytes on both (equal)"
    relation = "smaller" if source_max > target_max else "larger"
    return (
        f"{head} · largest torrent {format_size(source_max)} vs {format_size(target_max)} bytes "
        f"({relation} on {opposite_tracker.name.upper()})"
    )
