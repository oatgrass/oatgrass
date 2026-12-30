from __future__ import annotations

import asyncio
import html
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from functools import partial
from typing import AsyncIterator, Awaitable, Callable, TypeVar
from urllib.parse import parse_qs, urlparse

from pathlib import Path

from oatgrass.config import OatgrassConfig, TrackerConfig
from oatgrass import rate_limits
from oatgrass.activity import activity
from oatgrass import run_record
from oatgrass.network_wait import NetworkLost, waits_for_network
from oatgrass.run_record import recorder
from oatgrass.__version__ import __version__
from oatgrass.progress_timing import (
    TICKER_INTERVAL_SECONDS,
    build_task_timing_phrase,
    format_elapsed_clock,
    format_progress_bar,
    format_remaining,
)
from oatgrass.search.formatters import (
    emit as _emit,
    emit_error as _emit_error,
    emit_success as _emit_success,
    emit_warning as _emit_warning,
    emit_result_candidate as _emit_result_candidate,
    emit_result_possible_candidate as _emit_result_possible_candidate,
    emit_result_duplicate as _emit_result_duplicate,
    emit_result_filtered as _emit_result_filtered,
    emit_progress as _emit_progress,
    display_value as _display_value,
    format_compact_result as _format_compact_result,
    format_group_pair as _format_group_pair,
    format_album_label as _format_album_label,
    format_task_line as _format_task_line,
    format_compact_candidates as _format_compact_candidates,
    format_size as _format_size,
)
from oatgrass.search import edition_aware_mode
from oatgrass.search.parsers import (
    as_int as _as_group_id,
    PARTIAL_TORRENTS_KEY,
    SearchContext,
    build_search_context as _build_search_context,
    collage_max_size as _collage_max_size,
    extract_search_max as _extract_search_max,
    group_id as _group_id,
    artist_entries as _artist_entries,
    parse_artist_url as _parse_artist_url,
    parse_collage_url as _parse_collage_url,
)
from oatgrass.search.url_utils import (
    cross_upload_url as _cross_upload_url,
    find_tracker_by_url as _find_tracker_by_url,
    default_source_key,
    is_artist_url as _is_artist_url,
    is_group_url as _is_group_url,
    is_url as _is_url,
    source_link as _source_link,
    pick_target_tracker,
)
from oatgrass.tracker_profile import has_tagged_artist_names
from oatgrass.search.gazelle_client import GazelleServiceAdapter
from oatgrass.search.resilience import (
    MAX_ATTEMPTS,
    ServerUnreachable,
    describe_exception,
    group_and_torrents,
    says_which_album,
    require_list,
    required_list_of_dicts,
    response_payload,
    run_ending_reason,
    run_with_retries,
)
from oatgrass.search.tier_search_service import FOUND_BY_TIER_KEY, OTHER_CREDIT_KEY, UNSURE_TITLE_KEY, search_with_tiers
from oatgrass.search.candidate_policy import (
    CandidatePolicy,
    PolicySummary,
    entry_fully_excluded_by_policy,
    needs_vinyl_editions,
)
from oatgrass.search.policy_candidate_resolution import (
    build_no_match_candidates_from_entry,
    resolve_policy_candidates,
)
from oatgrass import logger
from oatgrass.text import fold, plain
from oatgrass.redaction import redact
from oatgrass.ledger import ledger
from oatgrass.search.depth import LEVEL_GROUP, Depth, describe_level, effort_for_flags
from oatgrass.response_cache import cache as response_cache

class ScanOutcome(str, Enum):
    """How a collage/group scan ended, for callers that record history.

    COMPLETED: every entry was processed (zero candidates still counts).
    FAILED: the input could not be loaded, or at least one entry failed after
    its retries, so the scan is not a trustworthy "done".
    CANCELED: the user interrupted the run. run_group_search_workflow lets
    KeyboardInterrupt propagate; callers map it to CANCELED.
    STOPPED: the time limit was reached before every entry was processed. Not a
    "done": a collage stays eligible for another run.
    """

    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"
    STOPPED = "stopped"


# How often Compact mode redraws its progress line so the elapsed clock keeps
# ticking through long pacing waits.
COMPACT_TICKER_INTERVAL_SECONDS = TICKER_INTERVAL_SECONDS


@dataclass(frozen=True)
class EntryStepPlan:
    """The stages one entry can go through, for "step j/X" in Compact mode.

    X is the most stages the entry could need. A stage that turns out not to
    be needed (for example no Discogs lookup because a match was found) is
    simply skipped, so j can jump ahead.
    """

    steps: tuple[tuple[str, str], ...]  # (kind, default label), in order

    @property
    def total(self) -> int:
        return len(self.steps)

    def position(self, kind: str) -> int:
        return next(i for i, (k, _label) in enumerate(self.steps, start=1) if k == kind)

    def label(self, kind: str) -> str:
        return next(label for k, label in self.steps if k == kind)


def build_entry_step_plan(
    *,
    target_name: str,
    strict: bool,
    discogs_possible: bool,
    basic: bool,
    candidate_policy: CandidatePolicy,
) -> EntryStepPlan:
    steps: list[tuple[str, str]] = [("search", f"Searching {target_name}")]
    if discogs_possible and not strict:
        steps.append(("discogs", "Discogs name variations"))
    if not basic or candidate_policy != CandidatePolicy.STANDARD:
        steps.append(("compare", "Comparing editions"))
    return EntryStepPlan(tuple(steps))


COMPACT_TICKER_ITEM_MAX_CHARS = 48


def format_entry_item(artist: str | None, album: str | None, max_chars: int = COMPACT_TICKER_ITEM_MAX_CHARS) -> str:
    """"Artist — Album" for the ticker, shortened with an ellipsis, or "" if neither is known."""
    text = _format_album_label(artist, album)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


# Show a remaining-time estimate once this many albums have finished. One is enough
# to project from, and Normal mode shows one from the first album too; raise it to
# wait for a steadier average.
COMPACT_ESTIMATE_MIN_ALBUMS = 1


def format_compact_ticker(
    *,
    idx: int,
    total: int,
    started_at: float,
    item: str = "",
    now_wall: datetime | None = None,
) -> str:
    """The album line of Compact mode's progress display, replaced in place.

    ``[Album 3/27 · 7%] [█∙∙…] Artist — Album · 4:12 elapsed · ~52m left (ETA 11:46)``

    Albums and steps are deliberately kept apart. This line counts albums only:
    the bar and percent are albums *finished* out of N (so on album 3 it reads
    2 of 27). What the current album is doing lives on the step line under it
    (see ``format_compact_step``).

    The remaining time is the elapsed time scaled by the albums still to do, shown
    once ``COMPACT_ESTIMATE_MIN_ALBUMS`` have finished and marked "~" as a rough
    figure. Before that it shows elapsed alone instead of an "unknown" placeholder.
    The ETA is the local clock time the remaining estimate points to, in the same
    ``(ETA HH:MM)`` form the per-album result lines use, so the two can be compared.
    """
    done = max(0, idx - 1)
    fraction = done / total if total else 0.0
    percent = int(fraction * 100)
    bar = format_progress_bar(fraction, width=18)
    timing_phrase = build_task_timing_phrase(
        total=total,
        completed=done if done >= COMPACT_ESTIMATE_MIN_ALBUMS else 0,
        started_at=started_at,
        now_wall=now_wall,
    )
    head = f"[Album {idx}/{total} · {percent}%] {bar}"
    if item:
        head = f"{head} {item}"
    return f"{head} · {timing_phrase}"


def format_compact_step(*, step: int, step_total: int, label: str, activity_text: str = "") -> str:
    """The step line under the album line.

    ``Step 2/3: Discogs name variations · waiting on DISCOGS database/search · 6s``

    The trailing phrase is the live HTTP activity (see oatgrass/activity.py). Its
    seconds restart whenever a request starts or finishes, so it shows whether the
    program is waiting on a server, held back by the rate limiter, backing off, or
    between requests.
    """
    text = f"Step {step}/{step_total}: {label}"
    return f"{text} · {activity_text}" if activity_text else text


async def _refresh_live_until(stop: asyncio.Event, log: object, interval: float = COMPACT_TICKER_INTERVAL_SECONDS) -> None:
    """Redraw the live region every ``interval`` seconds until ``stop`` is set.

    Waits on the event with a timeout rather than asyncio.sleep, so it neither
    busy-loops nor depends on sleep being patched in tests.
    """
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            refresh = getattr(log, "refresh_live", None)
            if refresh is not None:
                refresh()


SEARCH_ENTRY_MAX_ATTEMPTS = 3

_T = TypeVar("_T")


async def _with_retries(operation: Callable[[], Awaitable[_T]], failure: str) -> _T:
    """Try again after a passing error. ``failure`` names it in the log: "group fetch failure (RED group #1)"."""
    return await run_with_retries(
        operation,
        max_attempts=SEARCH_ENTRY_MAX_ATTEMPTS,
        on_retry=lambda attempt, max_attempts, delay, exc: logger.warning(
            f"Transient {failure}; "
            f"retrying in {delay}s (attempt {attempt}/{max_attempts}): {describe_exception(exc)}"
        ),
    )


async def _search_entry_with_retries(
    client: GazelleServiceAdapter,
    wanted: SearchContext,
    *,
    source_tracker_name: str,
    source_group_label: str,
    max_tier: int,
    discogs_variant: bool = False,
) -> dict | None:
    return await _with_retries(
        lambda: search_with_tiers(
            client,
            wanted.artist,
            wanted.album,
            wanted.year,
            wanted.release_type,
            wanted.media,
            max_tier=max_tier,
            strip_artist_suffix=has_tagged_artist_names(source_tracker_name),
            ledger_variant=discogs_variant,
            other_artists=wanted.other_artists,
        ),
        f"entry failure ({source_tracker_name} group #{source_group_label})",
    )


async def _fetch_group_entries_with_retries(tracker: TrackerConfig, group_id: int) -> list[dict]:
    async def _fetch_and_parse() -> list[dict]:
        group_response = await _fetch_torrent_group(tracker, group_id)
        group, torrents = group_and_torrents(group_response, "Group", group_id)
        return [{"group": group, "torrents": torrents}]

    return await _with_retries(_fetch_and_parse, f"group fetch failure ({tracker.name.upper()} group #{group_id})")


_RUN_FILE_RE = re.compile(r"run(\d+)\.")


def _next_run_path(output_dir: Path = Path("."), suffix: str = ".txt") -> Path:
    """A new, empty ``runN`` file. Creating it reserves the number, so two runs never share one."""
    output_dir.mkdir(parents=True, exist_ok=True)
    used = [int(m.group(1)) for path in output_dir.iterdir() if (m := _RUN_FILE_RE.match(path.name))]
    number = max(used, default=0) + 1
    while True:
        path = output_dir / f"run{number}{suffix}"
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            number += 1
        else:
            return path


def _has_alnum_text(value: str | None) -> bool:
    return any(ch.isalnum() for ch in value or "")


def _is_placeholder_only_search_context(search_context: SearchContext) -> bool:
    return not _has_alnum_text(search_context.artist) and not _has_alnum_text(search_context.album)


async def _evaluate_no_match_policy_candidates(
    entry: dict,
    *,
    source_tracker: TrackerConfig,
    source_client: GazelleServiceAdapter,
    policy: CandidatePolicy,
    enrichment_cache: dict[int, dict] | None = None,
) -> tuple[list[tuple[str, int]], list[str], PolicySummary]:
    candidates = build_no_match_candidates_from_entry(entry)
    # A missing target group still needs reliable source rows. Artist pages can
    # omit the catalogue numbers that distinguish two vinyl pressings.
    if not candidates or (
        policy == CandidatePolicy.PERFECTER and entry.get(PARTIAL_TORRENTS_KEY) and needs_vinyl_editions(candidates)
    ):
        gid = _group_id(entry)
        _, torrents = group_and_torrents(await source_client.get_group(gid), "Source group", gid, entry.get("torrents"))
        candidates = build_no_match_candidates_from_entry({**entry, "torrents": torrents})
    return await resolve_policy_candidates(
        candidates,
        source_tracker=source_tracker,
        source_client=source_client,
        policy=policy,
        enrichment_cache=enrichment_cache,
    )


@asynccontextmanager
async def _client_for(tracker: TrackerConfig, timeout: int) -> AsyncIterator[GazelleServiceAdapter]:
    """A client for one request, closed afterwards."""
    adapter = GazelleServiceAdapter(tracker, timeout=timeout)
    try:
        yield adapter
    finally:
        await adapter.close()


async def _fetch_collage(tracker: TrackerConfig, collage_id: int, page: int) -> dict:
    async with _client_for(tracker, timeout=20) as client:
        return await client.get_collage(collage_id, page)


def _parse_total_collage_pages(collage_response_payload: dict) -> int | None:
    pages_value = collage_response_payload.get("pages")
    try:
        pages = int(pages_value) if pages_value is not None else None
    except (TypeError, ValueError):
        return None
    if pages is None or pages <= 0:
        return None
    return pages


def _collage_page_text(tracker_name: str, page: int, total_pages: int | None, started_at: float) -> str:
    """The task line while a collage's pages are read.

    Called on every render, so elapsed keeps ticking for as long as this line is on
    screen -- including while a wait line is braced under it, which can itself run
    for tens of seconds.
    """
    elapsed_text = format_elapsed_clock(time.monotonic() - started_at)
    participant_count = rate_limits.get_last_known_participant_count(tracker_name)
    session_word = "session" if participant_count == 1 else "sessions"
    # The remaining-time figure is projected from the tracker's own pacing scheme
    # (requests/window * remaining pages * last-known participant count) rather than
    # this call's historical throughput -- a blended average of fetch latency and
    # pacing waits reacts far too slowly to a real regime change (e.g. other
    # OATGRASS sessions joining mid-run).
    # Until the first page says how many there are, there is only the pace of one page.
    wait = rate_limits.estimate_pacing_wait_seconds(
        tracker_name,
        "collage",
        remaining_requests=total_pages - page + 1 if total_pages else 1,
        active_participant_count=participant_count,
    )
    if total_pages:
        page_label = f"[Page {page} of {total_pages}]"
        pace_text = f"~{format_remaining(wait)} left" if wait is not None else "pace unknown"
        # Narrower than the default (25): this line's budget also
        # has to fit page/session numbers that can run to several
        # digits, unlike the wait line's fixed-width wording.
        bar = f" {format_progress_bar((page - 1) / total_pages, width=18)}"
    else:
        page_label = f"[Page {page}]"
        pace_text = f"~{round(wait)}s/page" if wait is not None else "pace unknown"
        bar = ""
    return f"{page_label} · {elapsed_text} elapsed · {pace_text} ({participant_count} {session_word}){bar}"


async def _fetch_collage_entries(
    tracker: TrackerConfig,
    collage_id: int,
    start_page: int = 1,
    on_fetched: Callable[[dict], None] | None = None,
) -> list[dict]:
    """Fetch collage entries across all pages from start_page onward.

    on_fetched, when given, is called with the parsed ``response`` dict after
    each page that was fetched successfully (used to raise the saved collage
    ceiling). It must not raise; failures inside it are the caller's to absorb.
    """
    entries: list[dict] = []
    page = max(1, start_page)
    total_pages: int | None = None
    log = logger.get_logger()
    started_at = time.monotonic()
    # Multi-page collages can take a long time under heavy pacing (each page
    # is its own paced request) with nothing else printed between pages --
    # without this, a large collage looks completely frozen until every page
    # has been fetched. live_progress() renders a task line (this page, its
    # projected remaining time) and, only while a wait is actually in
    # progress, a braced "waiting" line under it -- two separate facts
    # instead of one long line straining to say both, and Rich's Live tracks
    # its own rendered height so a wrap on a narrow terminal can't corrupt
    # it the way the old single-row "\r" overwrite could.
    with log.live_progress():
        while True:
            log.set_live_task(partial(_collage_page_text, tracker.name, page, total_pages, started_at))

            async def _fetch_and_parse_page() -> tuple[list[dict], int | None]:
                collage_response = await _fetch_collage(tracker, collage_id, page)
                response = response_payload(collage_response, "Collage")
                page_entries = required_list_of_dicts(response, "torrentgroups", "Collage")
                if on_fetched is not None:
                    on_fetched(response)
                return page_entries, _parse_total_collage_pages(response)

            page_entries, total_pages = await _with_retries(
                _fetch_and_parse_page,
                f"collage fetch failure ({tracker.name.upper()} collage #{collage_id} page {page})",
            )
            if not page_entries:
                break
            if not entries:
                log.debug(f"First collage entry shape: {describe_entry_shape(page_entries[0])}")
            entries.extend(page_entries)
            if total_pages is None or page >= total_pages:
                break
            page += 1
    return entries

def _note_collage_fetched(config: OatgrassConfig, tracker_key: str, collage_id: int, response: dict) -> None:
    """Raise the saved collage ceiling after a successful, valid collage fetch.

    Every route that fetches a collage reaches this (the scan workflow here,
    and Random collage's own lookups call the same helper), so a collage newer
    than the saved ceiling moves the ceiling up no matter how it was reached.
    A preferences problem must never break a scan, so it is only logged.
    """
    try:
        from oatgrass.collage_draw import note_valid_collage_fetch

        note_valid_collage_fetch(config, tracker_key, collage_id, response)
    except Exception as exc:  # pragma: no cover - defensive, see docstring
        logger.warning(f"Could not update the saved highest collage ID: {exc}")


def _resolve_tracker_by_key(trackers: dict[str, TrackerConfig], key: str) -> TrackerConfig:
    normalized_key = key.lower()
    for name, tracker in trackers.items():
        if name.lower() == normalized_key:
            return tracker
    raise KeyError(f"Tracker '{key}' not found in configuration")


async def _fetch_torrent_group(tracker: TrackerConfig, group_id: int) -> dict:
    async with _client_for(tracker, timeout=20) as client:
        return await client.get_group(group_id)


async def _fetch_artist_entries(tracker: TrackerConfig, artist: int | str) -> list[dict]:
    """One artist page (main-artist groups only), by ID or name, as collage-shaped entries."""
    site = tracker.name.upper()
    label = f'"{artist}"' if isinstance(artist, str) else f"#{artist}"

    async def _fetch_and_parse() -> list[dict]:
        async with _client_for(tracker, timeout=30) as client:
            artist_response = await client.get_artist(artist)
        if isinstance(artist, int):
            page = response_payload(artist_response, "Artist")
            require_list(page, "torrentgroup", "Artist")
            return _artist_entries(page)
        try:
            page = response_payload(artist_response, "Artist")
        except ValueError:
            page = {}
        listed_as = plain(page.get("name")).strip()
        if not listed_as:
            raise ValueError(f"{site} has no artist page for {label}. Check the spelling, or give the artist's URL.")
        require_list(page, "torrentgroup", "Artist")
        if fold(listed_as) != fold(artist):
            logger.info(f'{site} lists {label} as "{listed_as}".')
        return _artist_entries(page)

    return await _with_retries(_fetch_and_parse, f"artist fetch failure ({site} artist {label})")


async def _load_entries_for_target(
    config: OatgrassConfig,
    target: str,
    tracker_key: str | None,
    target_key: str | None = None,
) -> tuple[list[dict], str | None, TrackerConfig, TrackerConfig]:
    collage_url: str | None = None

    if _is_url(target):
        if _is_group_url(urlparse(target).path):
            group_id_candidates = parse_qs(urlparse(target).query).get("id")
            if not group_id_candidates:
                raise ValueError("Group URL must include an id parameter")
            group_id = int(group_id_candidates[0])
            source_key, source_tracker = _find_tracker_by_url(config.trackers, target)
            _, opposite_tracker = pick_target_tracker(config.trackers, source_key, target_key)
            entries = await _fetch_group_entries_with_retries(source_tracker, group_id)
        elif _is_artist_url(urlparse(target).path):
            # The URL is reported as the source, like a collage's.
            collage_url = target
            artist = _parse_artist_url(target)
            source_key, source_tracker = _find_tracker_by_url(config.trackers, target)
            _, opposite_tracker = pick_target_tracker(config.trackers, source_key, target_key)
            entries = await _fetch_artist_entries(source_tracker, artist)
        else:
            collage_url = target
            collage_id, page = _parse_collage_url(collage_url)
            source_key, source_tracker = _find_tracker_by_url(config.trackers, collage_url)
            _, opposite_tracker = pick_target_tracker(config.trackers, source_key, target_key)
            entries = await _fetch_collage_entries(
                source_tracker,
                collage_id,
                page,
                on_fetched=lambda response: _note_collage_fetched(config, source_key, collage_id, response),
            )
    else:
        try:
            group_id = int(target)
        except ValueError as exc:
            raise ValueError("Group id must be numeric") from exc
        source_key = tracker_key or default_source_key(config.trackers)
        source_tracker = _resolve_tracker_by_key(config.trackers, source_key)
        _, opposite_tracker = pick_target_tracker(config.trackers, source_key, target_key)
        entries = await _fetch_group_entries_with_retries(source_tracker, group_id)

    return entries, collage_url, source_tracker, opposite_tracker


def _same_name(text: str) -> str:
    """A name reduced to what the tracker search can tell apart: unescaped, lowercased, spaces collapsed."""
    return " ".join(html.unescape(str(text or "")).lower().split())


def distinct_artist_variants(original: str | None, variants: list) -> list[str]:
    """Discogs name variants worth a tracker search.

    Discogs lists its canonical name first, and that is very often the name that was
    just searched (run123: 4 of 7 variants), so a variant that matches the original,
    or an earlier variant, apart from case and spacing, is dropped: searching it
    again can only return what the first search did.
    """
    seen = {_same_name(original or "")}
    kept: list[str] = []
    for variant in variants or []:
        if not isinstance(variant, str) or not variant.strip():
            continue
        key = _same_name(variant)
        if key in seen:
            continue
        seen.add(key)
        kept.append(variant)
    return kept


def _discogs_failure(exc: BaseException) -> str:
    """Why a Discogs lookup failed, for the user. Never the key, or the address (it holds the artist)."""
    status = getattr(exc, "status", None)
    if status is not None:
        why = f"HTTP {status} {getattr(exc, 'message', '')}".strip()
    elif isinstance(exc, asyncio.TimeoutError):
        why = "no reply"
    else:
        why = str(exc) or type(exc).__name__
    if status == 401:
        return redact(
            f"Discogs did not accept your key ({why}). Check discogs_key in your config file. "
            "The scan goes on without Discogs name variations."
        )
    if status == 429:
        return f"Discogs refused {MAX_ATTEMPTS} calls in a row ({why}). The scan goes on without Discogs name variations."
    return redact(
        f"Discogs lookups are failing: {why.rstrip('.')}. "
        "An album whose lookup fails is searched without name variations."
    )


def _emit_run_summary() -> None:
    """What the run spent: calls, budget units, waiting, search tiers."""
    lines = ledger.summary_lines()
    if not lines:
        return
    _emit("")
    _emit("[Run summary]")
    for line in lines:
        _emit(line, indent=3 if not line.startswith("   ") else 0)


def describe_entry_shape(entry: object) -> str:
    """Key names (never values) of one collage entry, so a payload's shape can be read from a log."""
    if not isinstance(entry, dict):
        return f"entry is {type(entry).__name__}"
    group = entry.get("group")
    torrents = entry.get("torrents")
    first = torrents[0] if isinstance(torrents, list) and torrents and isinstance(torrents[0], dict) else None
    parts = [f"entry keys={sorted(entry)}"]
    if isinstance(group, dict):
        parts.append(f"group keys={sorted(group)}")
        music_info = group.get("musicInfo")
        parts.append(f"musicInfo={type(music_info).__name__}")
    if isinstance(torrents, list):
        parts.append(f"torrents={len(torrents)}")
    if first is not None:
        parts.append(f"torrent keys={sorted(first)}")
    return "; ".join(parts)


def _emit_final_candidates(
    entries: list[dict],
    cross_upload_candidates: list[tuple[str, int, str]],
    policy_summary: PolicySummary | None = None,
    placeholder_skipped: int = 0,
    possible: int = 0,
    failure: str = "",
    incomplete: bool = False,
    stopped: bool = False,
) -> None:
    """``failure``: why the whole scan failed. ``incomplete``: some albums could not be checked. ``stopped``: by the user or the time limit."""
    if not cross_upload_candidates and not entries:
        return

    _emit("")
    _emit_progress("[End of Run]")
    if failure:
        _emit("The scan failed before it was finished, so this is not a full result.", indent=3)
        # The screen shows the reason last, after the summary
        logger.get_logger().file_only(f"   [ERROR] {failure}")
    elif stopped:
        _emit("The scan was stopped before all albums were checked, so this is not a full result.", indent=3)
    elif incomplete:
        _emit("Not all albums could be checked, so this is not a full result.", indent=3)

    if cross_upload_candidates:
        _emit("Explore the following candidates for possible upload:", indent=3)

        by_reason: dict[tuple[int, str], list[str]] = {}
        for url, priority, level in cross_upload_candidates:
            reason = "missing group" if level == LEVEL_GROUP else describe_level(level)
            by_reason.setdefault((priority, reason), []).append(url)

        for priority, reason in sorted(by_reason, reverse=True):
            _emit(f"Priority {priority} ({reason}):", indent=3)
            for url in by_reason[priority, reason]:
                _emit(url, indent=6)
    elif entries and not possible and not failure:
        _emit("No candidates so far." if incomplete or stopped else "No cross-upload candidates found.", indent=3)
    if possible:
        noun = "album needs" if possible == 1 else "albums need"
        _emit(f"{possible} {noun} a manual check. See the possible candidates above.", indent=3)

    if policy_summary is not None:
        _emit("Policy summary:", indent=3)
        for line in policy_summary.lines():
            _emit(line, indent=6)
    if placeholder_skipped > 0:
        _emit(
            f"Skipped {placeholder_skipped} item(s), not searched: the artist and album have no letters or digits.",
            indent=3,
        )


def _how_to_continue() -> str:
    if response_cache.enabled:
        return (
            "Run it again to continue: answers saved from this run are reused for a few hours, so the finished part is much cheaper."
        )
    return "The next run starts from the beginning, because answers can't be saved."


@dataclass
class _Album:
    """One album of the scan: what is searched for, and what is said about it."""

    idx: int
    entry: dict
    context: SearchContext
    source_gid: int | None
    label: str
    timing_phrase: str
    # The album's name in Compact mode's progress line, and the stages shown under it
    ticker_item: str
    step_plan: EntryStepPlan

    @property
    def gid_text(self) -> str:
        return "?" if self.source_gid is None else str(self.source_gid)


@dataclass
class _Scan:
    """One run: its settings, its trackers, and what it has found so far. ``run`` goes through the steps in order."""

    strict: bool
    abbrev: bool
    debug: bool
    basic: bool
    no_discogs: bool
    policy: CandidatePolicy
    depth: Depth
    max_minutes: float | None
    text_file: str | None
    # The time limit counts from here, so loading the input pages and any pacing waits
    # while loading use it up too. It is still checked between albums, not inside one.
    limit_started_at: float

    # What there is to scan. The label is None until it is loaded.
    source_label: str | None = None
    entries: list[dict] = field(default_factory=list)
    source_tracker: TrackerConfig | None = None
    target_tracker: TrackerConfig | None = None
    source_client: GazelleServiceAdapter | None = None
    target_client: GazelleServiceAdapter | None = None

    discogs_service: object | None = None
    discogs_cache: dict[str, list[str]] = field(default_factory=dict)
    discogs_failure_said: bool = False
    enrichment_cache: dict[int, dict] = field(default_factory=dict)

    started_at: float = 0.0
    candidates: list[tuple[str, int, str]] = field(default_factory=list)
    policy_summary: PolicySummary | None = None
    possible: int = 0
    placeholder_skipped: int = 0
    entries_failed: int = 0
    comparisons_failed: int = 0
    # The time limit ended the run
    stopped_early: bool = False
    # An error ended the run, and it has said so and why
    ended_early: bool = False

    @property
    def total(self) -> int:
        return len(self.entries)

    @property
    def reported_policy(self) -> PolicySummary | None:
        """What the policy did. None for the standard policy, and if the run ended before the first album."""
        return self.policy_summary if self.policy != CandidatePolicy.STANDARD else None

    def options(self) -> dict[str, str]:
        return {
            "output": "debug" if self.debug else "compact" if self.abbrev else "normal",
            "policy": self.policy.value,
            "depth": Depth.GROUPS.value if self.basic else self.depth.value,
            "effort": effort_for_flags(self.strict, self.no_discogs).value,
        }

    # ---- the run's record (.jsonl)

    def write_header(self) -> None:
        def described(tracker: TrackerConfig | None) -> dict | None:
            return {"name": tracker.name.upper(), "url": tracker.url.rstrip("/")} if tracker else None

        recorder.write_run(
            version=__version__,
            source_input=self.source_label,
            source_tracker=described(self.source_tracker),
            target_tracker=described(self.target_tracker),
            options={**self.options(), "time_limit_min": self.max_minutes},
            cache_hours=(response_cache.ttl_seconds / 3600) if response_cache.enabled else None,
            entries=self.total if self.source_label is not None else None,
            text_file=self.text_file,
        )

    def finish_record(self, outcome: ScanOutcome) -> None:
        if not recorder.active:
            return
        if self.source_label is None:
            self.write_header()
        policy = self.reported_policy
        recorder.write_summary(
            outcome=outcome.value,
            candidates=self.candidates,
            policy=(
                {
                    "promoted": policy.promoted,
                    "demoted": policy.demoted,
                    "excluded_by_policy": policy.excluded_by_policy,
                    "duplicate_24bit_vinyl": policy.duplicate_24bit,
                    "suppressed_total": policy.suppressed_total,
                }
                if policy is not None
                else None
            ),
            entries_failed=self.entries_failed,
            comparisons_failed=self.comparisons_failed,
        )
        recorder.close()

    async def close_clients(self) -> None:
        if self.source_client is not None:
            await self.source_client.close()
        if self.target_client is not None:
            await self.target_client.close()

    # ---- the whole run

    async def run(
        self, config: OatgrassConfig, target: str, tracker_key: str | None, target_key: str | None
    ) -> ScanOutcome:
        # Always announce (not describe_slow_mode_once()): this run gets its
        # own fresh log file and must document its own settings regardless of
        # whether a prior menu screen already showed the notice elsewhere.
        if slow_mode_note := rate_limits.describe_slow_mode():
            logger.info(slow_mode_note)
        try:
            self.entries, collage_url, self.source_tracker, self.target_tracker = await _load_entries_for_target(
                config, target, tracker_key, target_key
            )
        except (ValueError, ServerUnreachable, rate_limits.PacingCoordinationUnavailable) as exc:
            _emit_error(str(exc))
            return ScanOutcome.FAILED
        except Exception as exc:  # pragma: no cover
            _emit_error(f"Could not read the input: {run_ending_reason(exc) or str(exc) or type(exc).__name__}")
            return ScanOutcome.FAILED

        self.source_label = _source_link(self.source_tracker, target) if _is_url(target) else f"group {target}"
        self.write_header()
        if not self.entries:
            # The fetch itself succeeded (failures return above), so there is
            # simply nothing to scan: a completed scan with zero candidates.
            _emit_warning("Nothing to scan: no albums at this address.")
            return ScanOutcome.COMPLETED

        self.emit_start(collage_url)
        try:
            self.target_client = GazelleServiceAdapter(self.target_tracker)
            self.source_client = GazelleServiceAdapter(self.source_tracker)
        except ValueError as exc:
            _emit_error(f"Could not initialize Gazelle client: {exc}")
            return ScanOutcome.FAILED

        if config.api_keys.discogs_key and not self.no_discogs:
            try:
                from oatgrass.search.discogs_service import DiscogsService
                self.discogs_service = DiscogsService(config.api_keys.discogs_key)
            except Exception as e:
                _emit_warning(f"Discogs initialization failed: {e}. Tier 5 search will be skipped.")

        await self.scan_albums()

        if self.entries_failed and not self.ended_early:
            which = "1 album was" if self.entries_failed == 1 else f"{self.entries_failed} albums were"
            _emit_warning(f"{which} not fully checked, because of errors. The warnings above say why. This scan is not counted as complete.")
        if self.comparisons_failed:
            _emit_warning(
                f"{self.comparisons_failed} album(s) were only checked at group level because the edition "
                "comparison failed; this scan is not counted as complete."
            )
        if self.entries_failed or self.comparisons_failed:
            return ScanOutcome.FAILED
        return ScanOutcome.STOPPED if self.stopped_early else ScanOutcome.COMPLETED

    def emit_start(self, collage_url: str | None) -> None:
        _emit("Search mode: find cross-upload candidates")
        _emit(f"Source input: {self.source_label}")
        _emit(f"Source tracker: {self.source_tracker.name}")
        _emit(f"Target tracker: {self.target_tracker.name}")
        time_limit = f"{self.max_minutes:g} min" if self.max_minutes else "none"
        options = {**self.options(), "time limit": time_limit}
        _emit("Options: " + ", ".join(f"{name}={value}" for name, value in options.items()))
        if (cache_line := response_cache.header_line()) is not None:
            _emit(cache_line)
        if self.policy != CandidatePolicy.STANDARD:
            total_source_torrents = sum(
                len(item.get("torrents") or []) for item in self.entries if isinstance(item, dict)
            )
            _emit(f"Candidate policy: {self.policy.value}")
            _emit(f"Policy rules: evaluating {total_source_torrents} source torrent(s) at startup.")
        if collage_url and _is_artist_url(urlparse(collage_url).path):
            artist_name = _build_search_context(self.entries[0]).artist
            _emit(f"Albums by {artist_name or 'this artist'} (as main artist) to process: {self.total}")
        elif collage_url:
            _emit(f"Collage entries to process: {self.total}")
        else:
            _emit(f"Groups to process: {self.total}")
        if self.abbrev:
            _emit("Compact mode: albums with nothing to report are not listed.")

    async def scan_albums(self) -> None:
        self.policy_summary = PolicySummary()
        failure = ""
        interrupted = False
        self.started_at = time.monotonic()
        # Compact mode prints no per-entry header, so its one replaced-in-place
        # ticker line is the only sign of life. Keep its clock ticking.
        ticker_stop = asyncio.Event()
        ticker_task: asyncio.Task | None = None
        if self.abbrev:
            activity.reset()  # a new run shows no history from the last one
            ticker_task = asyncio.create_task(_refresh_live_until(ticker_stop, logger.get_logger()))

        try:
            with logger.get_logger().live_progress():
                for idx, entry in enumerate(self.entries, start=1):
                    if self.max_minutes and time.monotonic() - self.limit_started_at >= self.max_minutes * 60:
                        self.stopped_early = True
                        _emit("")
                        _emit_warning(
                            f"Time limit of {self.max_minutes:g} min reached: {idx - 1} of {self.total} scanned, "
                            f"{self.total - idx + 1} left. {_how_to_continue()}"
                        )
                        break
                    if not await self.scan_album(self.start_album(idx, entry)):
                        break
                    if idx < self.total:
                        await asyncio.sleep(0.005)
        except Exception as exc:
            failure = describe_exception(exc)
            raise
        except (KeyboardInterrupt, asyncio.CancelledError):
            interrupted = True
            raise
        finally:
            ticker_stop.set()
            if ticker_task is not None:
                ticker_task.cancel()
            _emit_final_candidates(
                self.entries,
                self.candidates,
                self.reported_policy,
                placeholder_skipped=self.placeholder_skipped, possible=self.possible,
                failure=failure, incomplete=bool(self.entries_failed or self.comparisons_failed or self.ended_early),
                stopped=self.stopped_early or interrupted,
            )
            _emit_run_summary()

    # ---- one album

    def start_album(self, idx: int, entry: dict) -> _Album:
        context = _build_search_context(entry)
        source_gid = _group_id(entry)
        recorder.start_entry(
            task=idx, total=self.total, artist=context.artist, album=context.album,
            year=context.year, source_tracker=self.source_tracker.name.upper(),
            source_group_id=source_gid, entry=entry,
        )
        album = _Album(
            idx=idx,
            entry=entry,
            context=context,
            source_gid=source_gid,
            label=_format_album_label(context.artist, context.album, context.year),
            # Compact mode has no header for each album, but its one-line results show the same timing.
            timing_phrase=build_task_timing_phrase(
                total=self.total, completed=idx - 1, started_at=self.started_at
            ),
            ticker_item=format_entry_item(context.artist, context.album),
            step_plan=build_entry_step_plan(
                target_name=self.target_tracker.name.upper(),
                strict=self.strict,
                discogs_possible=bool(self.discogs_service and context.artist and context.album),
                basic=self.basic,
                candidate_policy=self.policy,
            ),
        )
        if not self.abbrev:
            _emit("")
            _emit_progress(_format_task_line(idx, self.total, album.timing_phrase, album.label))
            # The header just printed is the task line: the live area
            # holds only the "└" sub-line (a pacing wait) under it,
            # never a second copy of the header.
            logger.get_logger().set_live_task("")
        return album

    async def scan_album(self, album: _Album) -> bool:
        """Scan one album and report the result. False if the run must end here."""
        if self.skipped_by_policy(album):
            return True
        self.show_step(album, "search")
        try:
            if _is_placeholder_only_search_context(album.context):
                self.skip_placeholder(album)
            else:
                await self.search_and_compare(album)
        except Exception as exc:
            return not self.report_failure(album, exc)
        return True

    def show_step(self, album: _Album, kind: str, label: str | None = None) -> None:
        """Compact mode: replace the ticker line with this album's current step."""
        plan = album.step_plan
        if not self.abbrev or kind not in dict(plan.steps):
            return
        step_label = label or plan.label(kind)
        log = logger.get_logger()
        log.set_live_task(
            lambda: format_compact_ticker(
                idx=album.idx, total=self.total, started_at=self.started_at, item=album.ticker_item
            )
        )
        log.set_live_step(
            lambda: format_compact_step(
                step=plan.position(kind),
                step_total=plan.total,
                label=step_label,
                activity_text=activity.describe(),
            )
        )

    def emit_group_pair(self, album: _Album, target_gid: int | None, *, searched: bool = True) -> None:
        if not self.abbrev:
            _emit(
                _format_group_pair(
                    self.source_tracker.name, album.source_gid, self.target_tracker.name, target_gid, searched=searched
                ),
                indent=3,
            )

    def emit_compact_candidates(self, album: _Album, target_gid: int | None, candidates: list[tuple]) -> None:
        """Compact mode: report candidates now instead of holding them until [End of Run]."""
        if self.abbrev and candidates:
            _emit_result_candidate(
                _format_compact_candidates(
                    album.idx, self.total, album.timing_phrase, self.source_tracker, album.source_gid,
                    self.target_tracker, target_gid, candidates, item=album.label,
                )
            )

    def skipped_by_policy(self, album: _Album) -> bool:
        """Whether the policy rejects every listed torrent: no candidate is possible, so a search would be wasted."""
        excluded_count = entry_fully_excluded_by_policy(album.entry, self.policy)
        if not excluded_count:
            return False
        self.policy_summary.excluded_by_policy += excluded_count
        ledger.record_policy_skip()
        why = f"all {excluded_count} source torrent(s) are excluded by the {self.policy.value} policy"
        recorder.set_result(run_record.SKIPPED, reason_code="policy")
        recorder.add_note(f"not searched: {why}")
        self.emit_group_pair(album, None, searched=False)
        if not self.abbrev:
            _emit(f"Skipped search: {why}.", indent=3)
        return True

    def skip_placeholder(self, album: _Album) -> None:
        # Never asked, so nothing is known: not a candidate.
        self.placeholder_skipped += 1
        recorder.set_result(run_record.SKIPPED, reason_code="placeholder")
        recorder.add_note("target not searched: artist/album metadata is placeholder-only")
        self.emit_group_pair(album, None, searched=False)
        if not self.abbrev:
            _emit_warning("Skipping target search: source artist/album metadata is placeholder-only.", indent=3)

    def report_failure(self, album: _Album, exc: Exception) -> bool:
        """Say that the album failed, and why. True if the run must end: no later album could do better."""
        why = run_ending_reason(exc)
        if why is not None:
            recorder.set_result(run_record.ERROR, reason_code="run_ended")
            recorder.add_note(f"scan ended here: {why[:300]}")
            self.stopped_early = isinstance(exc, NetworkLost) and exc.time_limit
            if not self.stopped_early:
                self.entries_failed += 1
            self.ended_early = True
            _emit("")
            (_emit_warning if self.stopped_early else _emit_error)(
                f"Scan ended at album {album.idx} of {self.total}. {why} "
                f"Results so far are kept. {_how_to_continue()}"
            )
            return True
        if isinstance(exc, rate_limits.PacingCoordinationUnavailable):
            raise exc
        self.entries_failed += 1
        recorder.set_result(run_record.ERROR, reason_code="entry_failed")
        recorder.add_note(f"failed after retries ({type(exc).__name__}): {str(exc)[:300]}")
        if not logger.was_reported(exc):
            logger.warning(
                f"Entry failed after retries ({self.source_tracker.name.upper()} group #{album.gid_text}): {exc}"
            )
        if not self.abbrev:
            _emit_warning("Entry failed after retry attempts; skipping this entry.", indent=3)
        return False

    # ---- searching the target

    async def search_and_compare(self, album: _Album) -> None:
        if album.source_gid is not None and not says_which_album(album.entry):
            await self.read_album_details(album)
        hit, used_tier, artist_variant = await self.find_on_target(album)
        recorder.set_target(
            self.target_tracker.name.upper(), _as_group_id(hit.get("groupId")) if hit else None, used_tier
        )
        source_max = _collage_max_size(album.entry)
        target_max = _extract_search_max(hit) if hit else None
        # A title that may mean another album is settled by an equal largest torrent.
        flagged = hit is not None and UNSURE_TITLE_KEY in hit
        recorder.note_search(
            hit, source_max, target_max, uncertain_title=flagged, variant=artist_variant,
            other_credit=hit is not None and OTHER_CREDIT_KEY in hit,
        )
        unsure = flagged and (source_max is None or source_max != target_max)
        if hit is None:
            await self.report_missing(album)
            return
        if not self.basic and album.source_gid and not unsure and await self.compare_editions(album, hit):
            return
        self.report_group_level(album, hit, used_tier, source_max, target_max, unsure)

    async def read_album_details(self, album: _Album) -> None:
        """Replace an entry that lacks the title or the artists with the album's own page."""
        [album.entry] = await _fetch_group_entries_with_retries(self.source_tracker, album.source_gid)
        if not says_which_album(album.entry):
            raise ValueError(
                f"{self.source_tracker.name.upper()} doesn't say what album {album.source_gid} is: "
                "its answer has no title or credits nobody"
            )
        context = album.context = _build_search_context(album.entry)
        recorder.refresh_source(context, album.entry)
        album.label = _format_album_label(context.artist, context.album, context.year)

    async def find_on_target(self, album: _Album) -> tuple[dict | None, int | None, str | None]:
        """The album on the target, the tier that found it, and the Discogs name that did, if one was needed."""
        context = album.context
        if self.strict and not self.abbrev:
            _emit(
                f"Tier 1 search: artist='{context.artist}', album='{context.album}', year={context.year}",
                indent=3,
            )

        async def search(wanted: SearchContext, max_tier: int, discogs_variant: bool = False) -> dict | None:
            return await _search_entry_with_retries(
                self.target_client, wanted, max_tier=max_tier, discogs_variant=discogs_variant,
                source_tracker_name=self.source_tracker.name.upper(), source_group_label=album.gid_text,
            )

        if hit := await search(context, max_tier=1 if self.strict else 4):
            return hit, hit.get(FOUND_BY_TIER_KEY, 1), None
        if self.strict or not self.discogs_service or not context.artist or not context.album:
            return None, None, None

        self.show_step(album, "discogs")
        if not self.abbrev:
            _emit("Tier 5 Discogs search: querying artist variations", indent=3)
        for artist_variant in distinct_artist_variants(context.artist, await self.discogs_names(context)):
            if not self.abbrev:
                _emit(f"Tier 5 tracker search: artist='{artist_variant}', album='{context.album}'", indent=3)
            wanted = replace(context, artist=artist_variant, release_type=None, media=None)
            if hit := await search(wanted, max_tier=4, discogs_variant=True):
                if not self.abbrev:
                    _emit_success("Tier 5 match found", indent=3)
                return hit, 5, artist_variant
            await asyncio.sleep(0.5)
        return None, None, None

    async def discogs_names(self, context: SearchContext) -> list[str]:
        """The names Discogs has for the artist, asked once per album; empty if the lookup fails."""
        cache_key = f"{context.artist}|{context.album}"
        if cache_key in self.discogs_cache:
            return self.discogs_cache[cache_key]
        if not self.abbrev:
            # One external network round-trip with nothing else
            # printed around it -- without this, it can look
            # frozen between the static "querying" line above
            # and whatever prints next.
            logger.get_logger().status(f"   Querying Discogs for '{context.artist}' name variations...")
        names: list[str] = []
        try:
            names = await self.discogs_service.get_artist_variations(context.artist, context.album, context.year)
        except Exception as exc:
            refused = getattr(exc, "status", None) in (401, 429)
            if refused:
                self.discogs_service = None  # no later album asks again
            if refused or not self.discogs_failure_said:
                self.discogs_failure_said = True
                _emit_warning(_discogs_failure(exc), indent=3)
        self.discogs_cache[cache_key] = names
        return names

    # ---- the result

    async def compare_editions(self, album: _Album, hit: dict) -> bool:
        """Compare the album edition by edition. False if that failed: then only the group level can be reported."""
        self.show_step(album, "compare")

        def emit_possible(message: str, indent: int = 0) -> None:
            self.possible += 1
            if self.abbrev:
                task = _format_task_line(album.idx, self.total, album.timing_phrase, album.label)
                pair = _format_group_pair(
                    self.source_tracker.name, album.source_gid, self.target_tracker.name, hit.get("groupId")
                )
                message = f"{task} · {pair} · {message}"
            _emit_result_possible_candidate(message, indent=indent)

        try:
            target_gid, candidates, suppression_messages, summary = await edition_aware_mode.process_entry_edition_aware(
                album.entry, self.source_tracker, self.target_tracker,
                self.source_client, self.target_client,
                _emit,
                self.abbrev,
                target_result=hit,
                candidate_policy=self.policy,
                enrichment_cache=self.enrichment_cache,
                emit_result_candidate_func=_emit_result_candidate,
                emit_result_duplicate_func=_emit_result_duplicate,
                emit_result_filtered_func=_emit_result_filtered,
                emit_result_possible_func=emit_possible,
                depth=self.depth,
            )
            self.policy_summary.merge(summary)
            if not self.abbrev:
                for message in suppression_messages:
                    _emit(message, indent=3)
            self.emit_compact_candidates(album, target_gid, candidates)
            self.candidates.extend(candidates)
            return True
        except rate_limits.PacingCoordinationUnavailable:
            raise  # a pacing failure must stop the run, not degrade one entry
        except Exception as exc:
            if run_ending_reason(exc):
                raise  # handled in report_failure: no later album could do better
            self.report_failed_comparison(exc)
            return False

    def report_failed_comparison(self, exc: Exception) -> None:
        # The target group was found but could not be compared edition by
        # edition: the group-level result is a degraded answer, so the scan
        # is not a trustworthy "done" (see ScanOutcome.FAILED).
        self.comparisons_failed += 1
        recorder.note_fallback()
        recorder.add_note(f"edition comparison failed ({type(exc).__name__}); checked at group level only")
        why = describe_exception(exc)
        if self.abbrev:
            reason = f"Edition comparison failed: {why}"
            # Once on the screen; the log has each
            if self.comparisons_failed == 1:
                _emit_warning(reason)
            else:
                logger.get_logger().file_only(f"[WARNING] {reason}")
        elif logger.is_internal_defect(exc):
            # Distinguish a genuine internal bug from a routine failure (throttle, network
            # hiccup), so a real defect isn't shown with the same reassuring
            # "falling back to basic mode" wording as expected pacing pushback.
            _emit_warning(
                f"Edition-aware processing hit an unexpected internal error "
                f"({type(exc).__name__}: {why}); falling back to basic mode.",
                indent=3,
            )
        else:
            _emit_warning(f"Edition-aware processing failed ({why}); falling back to basic mode.", indent=3)

    async def report_missing(self, album: _Album) -> None:
        """The target doesn't have the album: suggest it, or those of its torrents that the policy accepts."""
        if album.source_gid is None:
            recorder.set_result(run_record.NOT_FOUND, reason_code="missing_source_id")
            self.emit_group_pair(album, None)
            if not self.abbrev:
                _emit_warning("No matching group found on the target tracker.", indent=3)
            return
        if self.policy != CandidatePolicy.STANDARD:
            await self.report_missing_by_policy(album)
            return

        suggestion = _cross_upload_url(self.source_tracker, album.source_gid)
        candidate = (suggestion, 100, LEVEL_GROUP)
        recorder.set_result(run_record.CANDIDATE, candidates=[candidate], reason_code="missing_group")
        self.candidates.append(candidate)
        if self.abbrev:
            _emit(
                _format_compact_result(
                    album.idx, self.total, album.timing_phrase, self.source_tracker, album.source_gid,
                    self.target_tracker, None, None, None, cross_upload_url=suggestion, item=album.label,
                )
            )
            return
        self.emit_group_pair(album, None)
        # No group at all on the target tracker is the clearest possible
        # verdict: this is a candidate, not a warning about the run.
        _emit_result_candidate("No matching group found on the target tracker.", indent=3)
        _emit("Suggestion:", indent=3)
        _emit(
            f"  Explore {suggestion} for possible cross-upload to {self.target_tracker.name.upper()}",
            indent=3,
        )

    async def report_missing_by_policy(self, album: _Album) -> None:
        self.show_step(album, "compare", "Evaluating policy")
        candidates, suppression_messages, summary = await _evaluate_no_match_policy_candidates(
            album.entry,
            source_tracker=self.source_tracker,
            source_client=self.source_client,
            policy=self.policy,
            enrichment_cache=self.enrichment_cache,
        )
        self.policy_summary.merge(summary)
        recorder.set_result(
            run_record.CANDIDATE if candidates else run_record.NOT_FOUND,
            candidates=candidates,
            reason_code="missing_group" if candidates else "no_eligible_torrents",
        )
        self.emit_group_pair(album, None)
        if not self.abbrev:
            _emit("No matching group found on the target tracker.", indent=3)
            for message in suppression_messages:
                _emit(message, indent=3)
            if candidates:
                _emit_result_candidate(f"No matching group found. {len(candidates)} candidate(s).", indent=3)
            else:
                _emit(f"No matching group found. No candidates: all skipped by policy ({self.policy.value}).", indent=3)
        self.emit_compact_candidates(album, None, candidates)
        self.candidates.extend((*found, LEVEL_GROUP) for found in candidates)

    def report_group_level(
        self, album: _Album, hit: dict, used_tier: int, source_max: int | None, target_max: int | None, unsure: bool
    ) -> None:
        """Group level only: the largest torrent's size is the whole comparison."""
        hit_group_id = hit.get("groupId")
        hit_title = hit.get("groupName", "Unknown")
        sizes_known = source_max is not None and target_max is not None
        same_size = sizes_known and source_max == target_max
        if same_size:
            recorder.set_result(run_record.SIZE_MATCH)
        else:
            self.possible += 1
            recorder.set_result(
                run_record.POSSIBLE_CANDIDATE, reason_code="uncertain_title" if unsure else "uncertain_size"
            )
            recorder.add_note("largest torrent sizes differ" if sizes_known else "largest torrent size unknown")
        if unsure:
            recorder.add_note(f'may be another album: the title there is "{plain(hit_title)}"')

        if self.abbrev:
            compact = _format_compact_result(
                album.idx, self.total, album.timing_phrase, self.source_tracker, album.source_gid or 0,
                self.target_tracker, hit_group_id, source_max, target_max, used_tier, item=album.label,
            )
            if unsure:
                compact += f' · may be another album, "{plain(hit_title)}": check by hand'
            (_emit if same_size else _emit_result_possible_candidate)(compact)
            return

        self.emit_group_pair(album, hit_group_id)
        source_tag = f"[Source, {self.source_tracker.name.upper()}]"
        target_tag = f"[Target, {self.target_tracker.name.upper()}]"
        _emit(f"{target_tag} Found group: {hit_title} (ID {hit_group_id})", indent=3)
        if unsure:
            _emit_warning("The titles differ, so this may be another album. Check it by hand.", indent=3)
        for tag, size in ((source_tag, source_max), (target_tag, target_max)):
            _emit(_display_value(f"{tag} Largest torrent:", _format_size(size)), indent=3)

        if not sizes_known:
            _emit_result_possible_candidate("Largest torrent size unknown. Check by hand.", indent=3)
        elif same_size:
            _emit("[Result: size match] The largest sizes match. Editions were not compared.", indent=3)
        else:
            # Group exists but this size doesn't -- ambiguous
            # (could be a genuine gap, could be mislabeled),
            # worth a human look. Not an operational warning.
            _emit_result_possible_candidate(f"{target_tag} Max size mismatch.", indent=3)


@waits_for_network
async def run_group_search_workflow(
    config: OatgrassConfig,
    target: str,
    tracker_key: str | None = None,
    strict: bool = False,
    log: bool = True,
    abbrev: bool = False,
    debug: bool = False,
    basic: bool = False,
    no_discogs: bool = False,
    candidate_policy: CandidatePolicy = CandidatePolicy.STANDARD,
    output_dir: Path | None = None,
    depth: Depth = Depth.EDITIONS,
    max_minutes: float | None = None,
    target_key: str | None = None,
) -> ScanOutcome:
    log_path = _next_run_path(output_dir or Path("output")) if log else None
    logger.set_logger(logger.OatgrassLogger(log_path, debug=debug, show_pacing_status=not abbrev))
    if log_path:
        recorder.open(log_path.with_suffix(".jsonl"))

    ledger.reset()  # a new run starts with an empty tally
    scan = _Scan(
        strict=strict,
        abbrev=abbrev,
        debug=debug,
        basic=basic,
        no_discogs=no_discogs,
        policy=candidate_policy,
        depth=depth,
        max_minutes=max_minutes,
        text_file=log_path.name if log_path else None,
        limit_started_at=time.monotonic(),
    )
    outcome = ScanOutcome.FAILED  # what the record says if an error ends the run
    try:
        outcome = await scan.run(config, target, tracker_key, target_key)
        return outcome
    except (KeyboardInterrupt, asyncio.CancelledError):  # Ctrl-C arrives as either
        outcome = ScanOutcome.STOPPED
        raise
    finally:
        scan.finish_record(outcome)
        await scan.close_clients()
        if log_path:
            logger.get_logger().log(f"Output mirrored to {log_path}", "[INFO] ")
        logger.get_logger().close()
