#!/usr/bin/env python3
"""Entry point for Oatgrass -- feed the gazelles."""

from __future__ import annotations

import sys

# Dependency-free (stdlib only), so safe to import ahead of the risky
# block below -- lets the version print even if a required package is missing.
from oatgrass.__version__ import __version__

try:
    import asyncio
    import argparse
    import codecs
    import json
    import re
    import time
    import traceback
    from dataclasses import asdict, dataclass, field
    from datetime import datetime
    from pathlib import Path
    from rich.prompt import Prompt
    from rich.table import Table
    from typing import Literal, NoReturn, cast
    from oatgrass import logger
    from .config import OatgrassConfig, TrackerConfig, load_config, resolve_config_path
    from .api_verification import verify_api_keys, API_SERVICES
    from .pacing_cli import COMMAND_WORDS, normalize_slow_argv
    from .rate_limits import (
        describe_slow_mode_once,
        GAZELLE_MIN_INTERVAL_SECONDS,
        get_effective_interval,
        PacingCoordinationUnavailable,
        set_budget_min_interval,
        set_high_priority,
        set_slow_mode_concurrent_runs,
    )
    from .response_cache import TTL_RECHECK_SECONDS, cache as response_cache, configure_from_settings
    from .search.resilience import ServerUnreachable
    from .profile.menu_service import ProfileMenuService, build_profile_summary, render_profile_summaries
    from .profile.retriever import (
        ListType,
        ProfileTorrent,
        format_list_label,
    )
    from .profile.profile_search import run_profile_search_workflow
    from .profile.session_state import ProfileSessionState
    from .profile.tracker_selection import configured_profile_trackers, resolve_profile_tracker
    from .search.group_search import run_group_search_workflow, _next_run_path, ScanOutcome
    from .search.url_utils import (
        artist_name_url,
        check_scan_target,
        default_source_key,
        pick_target_tracker,
        resolve_source_key,
        scan_source_key,
        target_choices,
    )
    from .search.gazelle_client import GazelleServiceAdapter
    from .redaction import redact, without_private_fields
    from .preferences import (
        OUTCOME_COMPLETED,
        OUTCOME_SKIPPED,
        PreferencesError,
        PreferencesStore,
        parse_positive_int,
        preferences_path_for,
        refused_on,
    )
    from .collage_draw import (
        DRAW_MODE_LABELS,
        MISS_STREAK,
        CollageDrawer,
        DrawFilters,
        DrawMode,
        DrawResult,
        category_table,
        collage_url,
    )
    from .search.candidate_policy import CandidatePolicy, PolicySummary, parse_candidate_policy
    from .search.depth import (
        Depth,
        Effort,
        from_legacy_flags,
        parse_depth,
        parse_effort,
        parse_minutes,
        search_flags,
    )
    from .tracker_profile import behaves_as, resolve_tracker_profile
except ImportError as e:
    print(f"Error: Missing required dependency: {e}")
    print("Please install required dependencies: pip install -r requirements.txt")
    print("Consider using venv and `source .venv/bin/activate`")
    sys.exit(1)

class _SharedConsoleProxy:
    """Forwards attribute access to the current shared logger's Console
    rather than holding a fixed instance of its own -- cli.py previously
    kept its own separate Console() for menu/table rendering, meaning two
    live Console objects existed at once (this one, and logger.py's shared
    one) even after api_verification.py and formatters.py were routed onto
    the shared one. logger.set_logger() can also swap the active logger
    mid-session (when a search workflow starts), so caching a single
    Console reference here would go stale; this always resolves fresh.
    """

    def __getattr__(self, name):
        return getattr(logger.get_logger().console, name)


console = _SharedConsoleProxy()
PROFILE_SEARCH_BEST_CASE_CALLS_PER_ROW = 3
_CLI_SESSION_START_MONOTONIC = time.monotonic()
MAIN_MENU_SECTIONS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Search for cross-upload candidates",
        (
            ("S", "Search a collage, artist or album"),
            ("R", "Random collage"),
        ),
    ),
    (
        "Look up a list",
        (
            ("F", "Forage: look up a list of albums"),
        ),
    ),
    (
        "Search using your profile",
        (
            ("1", "Get my profile lists (snatched, uploaded, ...)"),
            ("2", "Search a saved profile list"),
        ),
    ),
    (
        "Tools",
        (
            ("V", "Verify API keys"),
            ("P", "Preferences"),
        ),
    ),
    (
        "Oatgrass",
        (
            ("Q", "Quit"),
        ),
    ),
)

def _ui_info(message: str) -> None:
    logger.log(message, "[INFO] ")


def _ui_warn(message: str) -> None:
    logger.warning(message)


def _ui_error(message: str) -> None:
    logger.error(message)


# Shared with group_search.py's edition-processing-failure catch, which needs
# the same "expected failure vs. likely bug" distinction.
_is_internal_defect = logger.is_internal_defect


def _write_crash_report() -> Path | None:
    """Best-effort durable copy of the current exception's full traceback.

    Must be called from inside an except block. A search workflow's own
    finally block already closes its OatgrassLogger (and thus its run log
    file) before an uncaught exception reaches this top-level handler, so
    that file is not available to append to by the time we get here -- this
    writes a small standalone file instead, so the traceback survives past
    the terminal scrollback the screen message points at.
    """
    try:
        output_dir = Path("output")
        output_dir.mkdir(parents=True, exist_ok=True)
        crash_path = output_dir / f"crash-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
        crash_path.write_text(redact(traceback.format_exc()), encoding="utf-8")
        return crash_path
    except OSError:
        return None


def _exit_with_error(message: str, code: int) -> NoReturn:
    _ui_error(message)
    sys.exit(code)


def _emit_slow_mode_info_once() -> None:
    # Delegates to rate_limits' shared once-flag so the interactive menu and
    # whichever search workflow runs afterward don't each print their own
    # copy of the same session-level notice.
    if (description := describe_slow_mode_once()) is not None:
        _ui_info(description)


def _ui_prompt(label: str, default: str | None = None) -> str:
    if default is None:
        return Prompt.ask(label)
    if default == "":
        # Shown, an empty default reads "()" after the label.
        return Prompt.ask(label, default="", show_default=False)
    return Prompt.ask(label, default=default)


def _strip_surrounding_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _ui_prompt_yesno(
    label: str,
    *,
    default_yes: bool,
    allow_cancel: bool = False,
) -> bool:
    suffix = ("[Y/n" if default_yes else "[y/N") + (", c=cancel]" if allow_cancel else "]")

    choice = _ui_prompt(f"{label} {suffix}", default="Y" if default_yes else "N").strip().lower()
    if not choice:
        return default_yes
    first = choice[0]
    if first == "y":
        return True
    if first == "n":
        return False
    if allow_cancel and first in {"c", "x"}:
        return False
    _ui_warn(f"'{choice}' not recognized; using default ({'yes' if default_yes else 'no'}).")
    return default_yes


def _resolve_candidate_policy_from_flags(args: argparse.Namespace) -> CandidatePolicy:
    if args.perfect and args.perfecter:
        _ui_warn("Both --perfect and --perfecter were provided; using --perfecter.")
    return parse_candidate_policy(perfect=args.perfect, perfecter=args.perfecter)


def _reset_cli_session_timer() -> None:
    global _CLI_SESSION_START_MONOTONIC
    _CLI_SESSION_START_MONOTONIC = time.monotonic()


def _format_elapsed_runtime(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    if seconds < 3_600:
        return f"{seconds / 60:.1f}m"
    if seconds < 86_400:
        return f"{seconds / 3_600:.1f}h"
    return f"{seconds / 86_400:.1f}d"


def _ui_goodbye_with_elapsed() -> None:
    elapsed = max(0.0, time.monotonic() - _CLI_SESSION_START_MONOTONIC)
    _ui_info(f"Goodbye! Elapsed {_format_elapsed_runtime(elapsed)}")


def _key_status(key: str) -> str:
    return "✓ Set" if key else "✗ Not set"


def display_config_table(config: OatgrassConfig):
    """Display current API key configuration status"""
    _ui_info(f'Config loaded: "{config.config_path}"')

    table = Table(title="API configuration")
    table.add_column("Service", style="cyan")
    table.add_column("Status", style="green")
    for service, key in config.api_keys.model_dump().items():
        display_name = API_SERVICES.get(service, (None, service.replace("_", " ").title()))[1]
        table.add_row(display_name, _key_status(key))
    for tracker_name, tracker in config.trackers.items():
        table.add_row(f"{tracker_name.upper()} Tracker", "✗ Refused" if refused_on(tracker) else _key_status(tracker.api_key))
    console.print(table)
    console.print()
    console.print()


def _response_cache_in_use() -> bool:
    return response_cache.enabled


def main_menu(config: OatgrassConfig):
    """Main menu for Oatgrass API Key Verifier"""
    cache = ProfileSessionState()

    while True:
        _render_main_menu(config)
        # No default: an accidental Enter only redraws the menu, never sends API calls.
        try:
            choice = Prompt.ask("Choice", default="", show_default=False).strip().upper()
        except EOFError:  # Ctrl-D quits like Q
            choice = "Q"
        if not choice:
            continue
        if not _handle_main_menu_choice(config, cache, choice):
            return


def _render_main_menu(config: OatgrassConfig) -> None:
    console.clear()
    from rich.panel import Panel

    console.print(Panel("[bold blue]OATGRASS - Feed the Gazelles[/bold blue]\nFind candidates for cross-uploading"))
    console.print()
    _emit_slow_mode_info_once()
    display_config_table(config)
    for section_title, items in MAIN_MENU_SECTIONS:
        console.print(section_title)
        for key, label in items:
            console.print(f"    [{key}] {label}")
        console.print()


def _handle_main_menu_choice(config: OatgrassConfig, cache: ProfileSessionState, choice: str) -> bool:
    choice = {"G": "1", "M": "2"}.get(choice, choice)
    if choice == "Q":
        _ui_goodbye_with_elapsed()
        return False

    handlers = {
        "1": lambda: _handle_profile_summary_action(config, cache),
        "2": lambda: _handle_profile_search_action(config, cache),
        "V": lambda: asyncio.run(verify_api_keys(config)),
        "S": lambda: _run_group_search_prompt(config),
        "R": lambda: _run_random_collage(config),
        "P": lambda: _run_preferences(config),
        # The places of these two before the preferences screen; both keys still work.
        "H": lambda: _run_set_highest_collage_id(config),
        "C": lambda: _run_set_cache_hours(config),
        "F": lambda: _run_forage_prompt(config),
    }
    handler = handlers.get(choice)
    if handler is None:
        _ui_warn("Unknown choice. Please select a listed option.")
        _ui_prompt("Press Enter to continue", default="")
        return True
    try:
        result = handler()
    except (PacingCoordinationUnavailable, ServerUnreachable, OSError) as exc:
        # An expected failure (network, pacing state, a file): say so and stay in the menu.
        _ui_error(str(exc) or type(exc).__name__)
        _ui_prompt("Press Enter to continue", default="")
        return True
    if choice == "S":
        ended = {
            ScanOutcome.COMPLETED: "Scan finished.",
            ScanOutcome.STOPPED: "Scan stopped at the time limit; run it again to continue.",
            ScanOutcome.FAILED: "Scan did not finish; see the messages above.",
        }.get(result)
        if ended:
            (_ui_warn if result is ScanOutcome.FAILED else _ui_info)(ended)
    # The other handlers ask for Enter themselves, only where there is something to read.
    if choice in {"1", "2", "S", "V"} and result != _BACK:
        _ui_prompt("Press Enter to continue", default="")
    return True


ProfileListSelection = ListType | Literal["all"]


def _select_profile_list_action(
    config: OatgrassConfig,
    cache: ProfileSessionState,
) -> tuple[str, TrackerConfig, list[ListType]] | None:
    tracker_choice = _prompt_source_tracker_choice(config, cache.tracker_key, allow_load_from_disk=True)
    selected = (
        _load_profile_lists_into_cache_from_disk(config, cache)
        if tracker_choice == "disk"
        else resolve_profile_tracker(config, tracker_choice)
    )
    if selected is None:
        return None
    tracker_key, tracker = selected

    available_list_types = cast(list[ListType], list(resolve_tracker_profile(tracker.name).list_types))
    if tracker_choice == "disk":
        available_list_types = [list_type for list_type in available_list_types if cache.has_list(tracker_key, list_type)]
        if not available_list_types:
            _ui_warn("No non-empty lists were found in the loaded snapshot.")
            return None

    list_choice = _prompt_profile_list_choice(available_list_types)
    if list_choice is None:
        return None
    selected_lists = available_list_types if list_choice == "all" else [list_choice]
    if tracker_choice != "disk" and not _ensure_cache_for_followup_action(config, cache, selected_lists, tracker_key):
        return None
    return tracker_key, tracker, selected_lists


def _handle_profile_summary_action(config: OatgrassConfig, cache: ProfileSessionState) -> None:
    try:
        tracker_key = _prompt_source_tracker_choice(config, cache.tracker_key)
        tracker_key, lists = asyncio.run(_run_profile_summary_menu(config, tracker_key=tracker_key))
        cache.set_snapshot(tracker_key, lists)
    except Exception as exc:
        _ui_error(f"Profile summary failed: {exc}")
    else:
        _ui_info("Profile summary complete.")


def _handle_profile_search_action(config: OatgrassConfig, cache: ProfileSessionState) -> None:
    selected = _select_profile_list_action(config, cache)
    if selected is None:
        return

    tracker_key, _tracker, list_types = selected
    selected_with_rows = [list_type for list_type in list_types if cache.has_list(tracker_key, list_type)]
    if not selected_with_rows:
        _ui_warn("Nothing saved in that list yet. Get it first with 1.")
        return

    if len(selected_with_rows) > 1:
        _ui_info(f"Selected lists: {', '.join(selected_with_rows)}")
    total_rows = sum(len(cache.get_list(tracker_key, list_type)) for list_type in selected_with_rows)
    target_key = _prompt_target_tracker(config, tracker_key)
    _show_profile_search_estimate(config, tracker_key, selected_with_rows[0], total_rows, target_key)
    candidate_policy = _prompt_candidate_policy(_saved_candidate_policy(config))
    if not _ui_prompt_yesno("Continue profile search?", default_yes=True, allow_cancel=True):
        return

    # Once for all its lists: forget answers held from an earlier search, whatever their age.
    response_cache.begin_scan(fresh=response_cache.fresh)
    total_processed = 0
    total_skipped = 0
    all_candidates: list[tuple[str, int]] = []
    aggregate_policy_summary = PolicySummary()
    for list_type in selected_with_rows:
        entries = cache.get_list(tracker_key, list_type)
        _ui_info(f"Running profile search for '{list_type}' ({len(entries)} row(s))")
        result = asyncio.run(
            run_profile_search_workflow(
                config=config,
                source_tracker_key=tracker_key,
                list_type=list_type,
                entries=entries,
                candidate_policy=candidate_policy,
                target_key=target_key,
            )
        )
        total_processed += result.processed
        total_skipped += result.skipped
        all_candidates.extend(result.candidate_urls)
        aggregate_policy_summary.merge(getattr(result, "policy_summary", PolicySummary()))

    deduped_candidates = list(dict.fromkeys(all_candidates))
    _display_profile_search_result(
        deduped_candidates,
        total_processed,
        total_skipped,
        aggregate_policy_summary if candidate_policy != CandidatePolicy.STANDARD else None,
    )


async def _run_profile_summary_menu(
    config: OatgrassConfig,
    tracker_key: str | None = None,
    list_types: list[ListType] | None = None,
):
    tracker_key, tracker = resolve_profile_tracker(config, tracker_key)
    service = ProfileMenuService(tracker)
    try:
        lists = await service.fetch_all_lists(list_types)
        summaries = [build_profile_summary(list_type, entries) for list_type, entries in lists.items()]
        render_profile_summaries(console, tracker.name.upper(), summaries)
        saved_path = _persist_profile_lists(lists, tracker.name.upper())
        _ui_info(f"Saved your profile lists to {saved_path}")
        return tracker_key, lists
    finally:
        await service.close()


def _persist_profile_lists(
    lists: dict[ListType, list[ProfileTorrent]],
    tracker_name: str,
    output_dir: Path | None = None,
) -> Path:
    json_path = _next_run_path(output_dir or Path("output"), ".profile-lists.json")
    payload = {
        "tracker": tracker_name,
        "lists": {list_type: [asdict(entry) for entry in entries] for list_type, entries in lists.items()},
    }
    json_path.write_text(json.dumps(without_private_fields(payload), indent=2), encoding="utf-8")
    return json_path


def _prompt_profile_list_choice(
    available_lists: list[ListType],
) -> ProfileListSelection | None:
    if not available_lists:
        raise ValueError("No available profile lists to choose from.")

    console.print("\nAvailable profile lists:")
    for idx, list_type in enumerate(available_lists, start=1):
        label = format_list_label(list_type)
        console.print(f"  [{idx}] {label} ({list_type})")
    console.print("  [A] All lists")

    choice = _ui_prompt("List").strip().lower()
    if choice.isdigit() and 1 <= int(choice) <= len(available_lists):
        return available_lists[int(choice) - 1]
    if choice in {"a", "all"}:
        return "all"

    aliases: dict[str, ListType] = {}
    for list_type in available_lists:
        label = format_list_label(list_type).lower()
        aliases[list_type.lower()] = list_type
        aliases[label] = list_type
        aliases.setdefault(list_type[0].lower(), list_type)
        aliases.setdefault(label[0], list_type)
    if choice in aliases:
        return aliases[choice]
    _ui_warn("Invalid profile list choice.")
    return None


def _ensure_cache_for_followup_action(
    config: OatgrassConfig,
    cache: ProfileSessionState,
    list_types: list[ListType],
    tracker_key: str,
) -> bool:
    has_cached = any(cache.has_list(tracker_key, list_type) for list_type in list_types)
    source = _prompt_profile_source_choice(has_cached)
    if source is None:
        return False
    if source == "cached":
        if not has_cached:
            _ui_warn(
                "Nothing has been cached for this list since Oatgrass started. "
                "To use a list saved by an earlier run, choose [L] Load from file at \"Source tracker\"."
            )
        return has_cached
    tracker_key, lists = asyncio.run(
        _run_profile_summary_menu(config, tracker_key=tracker_key, list_types=list_types)
    )
    cache.set_snapshot(tracker_key, lists)

    available = [list_type for list_type in list_types if cache.has_list(tracker_key, list_type)]
    if not available:
        _ui_warn(f"Selected list(s) [{', '.join(list_types)}] are empty after source selection.")
        return False
    missing = [list_type for list_type in list_types if list_type not in available]
    if missing:
        _ui_warn(f"Some selected lists are empty and will be skipped: {', '.join(missing)}")
    return True


def _prompt_profile_source_choice(has_cached: bool) -> str | None:
    console.print("\nProfile source:")
    console.print("  [F] Fetch now")
    if has_cached:
        console.print("  [C] Use cached")
    else:
        console.print("  [C] Use cached (not available: nothing cached since Oatgrass started)", style="dim")
    choice = _ui_prompt("Source", default="C" if has_cached else "F").strip().lower()
    if choice not in {"f", "fetch", "c", "cached", "cache"}:
        _ui_warn("Invalid profile source choice.")
        return None
    return "fetch" if choice in {"f", "fetch"} else "cached"


def _load_profile_lists_into_cache_from_disk(
    config: OatgrassConfig,
    cache: ProfileSessionState,
) -> tuple[str, TrackerConfig] | None:
    path_raw = _ui_prompt("Profile list JSON path").strip()
    if not path_raw:
        _ui_warn("Path is required.")
        return None

    snapshot_path = Path(path_raw).expanduser()
    for tracker_key, tracker in configured_profile_trackers(config):
        try:
            loaded = _load_profile_lists_from_disk(
                snapshot_path,
                tracker_name=tracker.name.upper(),
                allowed_list_types=resolve_tracker_profile(tracker.name).list_types,
            )
        except ValueError as exc:
            if str(exc).startswith("Snapshot tracker must match"):
                continue
            _ui_warn(f"Invalid profile list format: {exc}")
            return None
        cache.set_snapshot(tracker_key, loaded)
        _ui_info(f"Profile lists loaded from disk for {tracker.name.upper()}.")
        return tracker_key, tracker
    _ui_warn("Invalid profile list format: Snapshot tracker is not configured with an API key.")
    return None


def _load_profile_lists_from_disk(
    path: Path,
    *,
    tracker_name: str,
    allowed_list_types: tuple[str, ...],
) -> dict[ListType, list[ProfileTorrent]]:
    if not path.exists() or not path.is_file():
        raise ValueError(f"File not found: {path}")
    try:
        payload = json.loads(path.read_text())
    except Exception as exc:
        raise ValueError(f"Failed to read JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Root must be an object")
    payload_tracker = payload.get("tracker")
    if not isinstance(payload_tracker, str) or payload_tracker.upper() != tracker_name.upper():
        raise ValueError(f"Snapshot tracker must match '{tracker_name}'")
    raw_lists = payload.get("lists")
    if not isinstance(raw_lists, dict):
        raise ValueError("Missing 'lists' object")

    parsed: dict[ListType, list[ProfileTorrent]] = {}
    allowed = set(allowed_list_types)
    for list_name, rows in raw_lists.items():
        if list_name not in allowed:
            raise ValueError(f"Unknown list type '{list_name}'")
        if not isinstance(rows, list):
            raise ValueError(f"List '{list_name}' must be an array")
        parsed_rows: list[ProfileTorrent] = []
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError(f"List '{list_name}' entry {idx} must be an object")
            try:
                entry = ProfileTorrent(**row)
            except TypeError as exc:
                raise ValueError(f"List '{list_name}' entry {idx} has unexpected schema") from exc
            if entry.tracker.upper() != tracker_name.upper():
                raise ValueError(f"List '{list_name}' entry {idx} tracker mismatch")
            if entry.list_type != list_name:
                raise ValueError(f"List '{list_name}' entry {idx} list_type mismatch")
            if not isinstance(entry.metadata, dict):
                raise ValueError(f"List '{list_name}' entry {idx} metadata must be an object")
            if entry.group_id is None and entry.torrent_id is None:
                raise ValueError(f"List '{list_name}' entry {idx} missing both group_id and torrent_id")
            parsed_rows.append(entry)
        parsed[cast(ListType, list_name)] = parsed_rows

    for list_name in allowed_list_types:
        parsed.setdefault(cast(ListType, list_name), [])
    return parsed


def _prompt_source_tracker_choice(
    config: OatgrassConfig,
    cached_tracker: str | None,
    *,
    allow_load_from_disk: bool = False,
) -> str:
    trackers = configured_profile_trackers(config)
    if not trackers:
        raise ValueError("No configured tracker with API key found.")
    default_choice = trackers[0][0].upper()
    if cached_tracker:
        default_choice = next(
            (key.upper() for key, _ in trackers if key.lower() == cached_tracker.lower()),
            default_choice,
        )

    console.print("\nSource tracker:")
    for key, tracker in trackers:
        console.print(f"  [{key.upper()}] {tracker.label}")
    if allow_load_from_disk:
        console.print("  [L] Load from file")
    selected = _ui_prompt("Source tracker", default=default_choice).strip()
    if allow_load_from_disk and selected.lower() in {"l", "load"}:
        return "disk"
    return resolve_profile_tracker(config, selected)[0]


def _prompt_target_tracker(config: OatgrassConfig, source_key: str) -> str | None:
    """Ask which tracker to search, if there is a choice. None: the only possible one."""
    choices = target_choices(config.trackers, source_key)
    if not choices or (len(choices) == 1 and choices[0][1].like is None):
        return None
    keys = {key.upper(): key for key, _tracker in choices}
    answer = _prompt_menu_choice(
        f"Compare {config.trackers[source_key].name.upper()} with",
        "Tracker to search",
        [(key.upper(), tracker.label) for key, tracker in choices],
        default=next(iter(keys)),
    )
    return keys[answer]


def _prompt_menu_choice(
    title: str,
    prompt_label: str,
    options: list[tuple[str, str]],
    *,
    default: str,
) -> str:
    console.print(f"\n{title}:")
    for key, label in options:
        console.print(f"  [{key}] {label}")
    keys = [key.upper() for key, _label in options]
    while True:
        answer = _ui_prompt(prompt_label, default=default).strip().upper() or default.upper()
        if answer in keys:
            return answer
        # Ask again rather than guess: a wrong guess can scan the wrong thing.
        _ui_warn(f"'{answer}' is not one of the choices. Type {' or '.join(filter(None, [', '.join(keys[:-1]), keys[-1]]))}.")


_POLICY_CHOICES: tuple[tuple[str, CandidatePolicy, str, str], ...] = (
    ("A", CandidatePolicy.STANDARD, "All", "every valid candidate; recommended for new users"),
    ("P", CandidatePolicy.PERFECT, "Perfect", "FLAC only: no MP3 or AAC"),
    (
        "R",
        CandidatePolicy.PERFECTER,
        "Perfecter",
        "FLAC from CD or vinyl only: no WEB, MP3 or AAC; some upper-class users may prefer this",
    ),
)


def _saved_candidate_policy(config: OatgrassConfig) -> CandidatePolicy:
    return PreferencesStore(preferences_path_for(config)).get_candidate_policy()


def _prompt_candidate_policy(default: CandidatePolicy, title: str = "Candidate policy") -> CandidatePolicy:
    choice = _prompt_menu_choice(
        title,
        "Candidate policy",
        [
            (key, f"{name}{' (default)' if policy is default else ''} - {what}")
            for key, policy, name, what in _POLICY_CHOICES
        ],
        default=next(key for key, policy, _name, _what in _POLICY_CHOICES if policy is default),
    )
    return next(policy for key, policy, _name, _what in _POLICY_CHOICES if key == choice)


def _run_forage_prompt(config: OatgrassConfig) -> None:
    """Menu: forage a list (one 'Artist - Album' per line) on the trackers that have keys."""
    from .forage.cli import ForageError, ForageOptions, run_forage

    text = _strip_surrounding_quotes(_ui_prompt("List file (one 'Artist - Album' per line; blank to go back)", default="").strip())
    if not text:
        return
    path = Path(text).expanduser()
    if not path.is_file():
        _ui_warn(f"File not found: {path}")
        _ui_prompt("Press Enter to continue", default="")
        return
    keyed = {key.upper(): tracker for key, tracker in config.trackers.items() if tracker.api_key}
    tracker_choice: str | None = None
    if len(keyed) > 1 or any(t.like for t in keyed.values()):
        # A tracker with ``like`` is only searched if named
        names = ", ".join(t.name.upper() for t in keyed.values() if t.like is None)
        choice = _prompt_menu_choice(
            "Trackers",
            "Trackers",
            [
                *([("A", f"All: {names} (default)")] if names else []),
                *((key, f"{t.name.upper()} only") for key, t in keyed.items()),
            ],
            default="A" if names else next(iter(keyed)),
        )
        if choice in keyed:
            tracker_choice = keyed[choice].name
    try:
        outcome = run_forage(config, path, ForageOptions(tracker=tracker_choice))
    except ForageError as exc:
        _ui_error(str(exc))
    else:
        if outcome.code == 130:
            _ui_info("Forage stopped; results so far are saved.")
    _ui_prompt("Press Enter to continue", default="")


_BACK = "back"  # the user left a prompt blank to return to the menu


def _run_group_search_prompt(config: OatgrassConfig) -> object:
    """Ask for a target and the scan options, then scan. Returns the ScanOutcome, or None if nothing ran."""
    if not config.trackers:
        _ui_warn("Your config file has no tracker with an api_key, so there is nothing to scan.")
        return None
    search_mode_target = _strip_surrounding_quotes(
        _ui_prompt("Collage, artist or album URL, an ID, or an artist's name (blank to go back)", default="").strip()
    )
    if not search_mode_target:
        return _BACK

    tracker_key: str | None = None
    if not search_mode_target.startswith(("http://", "https://")):
        if re.fullmatch(r"-\d+|0+", search_mode_target):
            _ui_warn(f"Not a URL or an ID: {search_mode_target}. An ID is a positive number.")
            return None
        if ".php" in search_mode_target.lower():  # a link without its https://, not a name
            _ui_warn(f"Not a full URL: {search_mode_target}. Start it with https://")
            return None

        id_type = "N"
        if search_mode_target.isdigit():
            id_type = _prompt_menu_choice(
                f"What is {search_mode_target}?",
                "ID type",
                [
                    ("G", "An album (group) ID (default)"),
                    ("C", "A collage ID"),
                    ("A", "An artist ID"),
                    ("N", "An artist's name"),
                ],
                default="G",
            )

        tracker_lookup = {key.upper(): key for key in config.trackers}
        ordinary = [key for key in config.trackers if config.trackers[key].like is None]
        default_tracker = (default_source_key(config.trackers) if ordinary else next(iter(config.trackers))).upper()
        tracker_choice = _prompt_menu_choice(
            f'Which tracker is the artist "{search_mode_target}" on?' if id_type == "N" else "Which tracker is it on?",
            "Tracker",
            [(upper, config.trackers[key].label) for upper, key in tracker_lookup.items()],
            default=default_tracker,
        )
        selected_tracker_key = tracker_lookup[tracker_choice]
        tracker = config.trackers[selected_tracker_key]

        if id_type == "C":
            search_mode_target = collage_url(tracker.url, search_mode_target)
        elif id_type == "A":
            search_mode_target = f"{tracker.url.rstrip('/')}/artist.php?id={search_mode_target}"
        elif id_type == "N":
            search_mode_target = artist_name_url(tracker, search_mode_target)
        else:
            tracker_key = selected_tracker_key

    try:
        source_key = scan_source_key(config.trackers, search_mode_target, tracker_key)
        target_key = _prompt_target_tracker(config, source_key)
        check_scan_target(config.trackers, search_mode_target, tracker_key, target_key)
    except ValueError as exc:  # before the option questions, so a typo costs nothing
        _ui_warn(str(exc))
        return None
    options = _prompt_group_search_options(config)
    return _launch_group_search(config, search_mode_target, tracker_key, options, target_key)


@dataclass(frozen=True)
class GroupSearchOptions:
    """The answers to the scan-options prompts (output, policy, depth, effort, time limit, saved results).

    ``strict`` / ``basic`` / ``no_discogs`` are what depth and effort mean to the workflow
    (see search/depth.py); ``depth`` also chooses which results are kept."""

    strict: bool
    abbrev: bool
    debug: bool
    basic: bool
    no_discogs: bool
    candidate_policy: CandidatePolicy
    depth: Depth = Depth.EDITIONS
    max_minutes: float | None = None
    fresh: bool = False


def _prompt_group_search_options(config: OatgrassConfig) -> GroupSearchOptions:
    output_choice = _prompt_menu_choice(
        "Output mode",
        "Output mode",
        [
            ("N", "Normal (default) - full edition details and confidence scores"),
            ("C", "Compact - one line per album"),
            ("D", "Debug - every API call, reply and timestamp"),
        ],
        default="N",
    )
    candidate_policy = _prompt_candidate_policy(_saved_candidate_policy(config))

    depth_choice = _prompt_menu_choice(
        "How deep to look",
        "Depth",
        [
            ("G", "Groups - albums missing on the other tracker (fastest)"),
            ("M", "Media - plus media it lacks (CD, vinyl, ...)"),
            ("E", "Editions (default) - plus editions it lacks"),
            ("A", "All - plus encoding gaps in media it already has"),
        ],
        default="E",
    )
    depth = parse_depth(depth_choice)

    has_discogs = bool(getattr(getattr(config, "api_keys", None), "discogs_key", ""))
    effort_choice = _prompt_menu_choice(
        "How hard to search the other tracker",
        "Effort",
        [
            (
                "T",
                "Thorough (default) - Standard, plus Discogs name variations"
                + ("" if has_discogs else " (no Discogs key set, so the same as Standard)"),
            ),
            ("S", "Standard - name variations, no Discogs"),
            ("Q", "Quick - the name as written, one try (may miss matches)"),
        ],
        default="T",
    )
    effort = parse_effort(effort_choice)

    minutes_text = _ui_prompt("Time limit in minutes (blank for none)", default="").strip()
    max_minutes = parse_minutes(minutes_text)
    if minutes_text and max_minutes is None:
        _ui_warn(f"'{minutes_text}' is not a number of minutes; no time limit.")

    fresh = False
    if _response_cache_in_use():
        saved_choice = _prompt_menu_choice(
            "Saved answers (from the trackers in the last few hours)",
            "Saved answers",
            [
                ("R", "Reuse them (default)"),
                ("A", "Ask the trackers again"),
            ],
            default="R",
        )
        fresh = saved_choice == "A"

    strict, basic, no_discogs = search_flags(depth, effort, has_discogs_key=has_discogs)
    return GroupSearchOptions(
        strict=strict,
        abbrev=output_choice == "C",
        debug=output_choice == "D",
        basic=basic,
        no_discogs=no_discogs,
        candidate_policy=candidate_policy,
        depth=depth,
        max_minutes=max_minutes,
        fresh=fresh,
    )


def _launch_group_search(
    config: OatgrassConfig,
    target: str,
    tracker_key: str | None,
    options: GroupSearchOptions,
    target_key: str | None = None,
) -> object:
    """Run the existing group/collage search workflow. Returns its ScanOutcome."""
    fresh_before = response_cache.fresh
    response_cache.begin_scan(fresh=options.fresh)
    try:
        return asyncio.run(run_group_search_workflow(
            config,
            target,
            tracker_key=tracker_key,
            strict=options.strict,
            abbrev=options.abbrev,
            debug=options.debug,
            basic=options.basic,
            no_discogs=options.no_discogs,
            candidate_policy=options.candidate_policy,
            depth=options.depth,
            max_minutes=options.max_minutes,
            target_key=target_key,
        ))
    finally:
        # The choice was for this scan, not for what the menu runs next
        response_cache.fresh = fresh_before


# --------------------------------------------------------------- Random collage
#
# Draws an existing collage from a source tracker (API lookups between 1 and the
# saved "highest collage ID"; see collage_draw.py) and hands the chosen URL to
# the same scan workflow as entering it by hand.


@dataclass
class RandomCollageSession:
    """Process-lifetime state for Random collage. Nothing here is saved."""

    drawers: dict[str, CollageDrawer] = field(default_factory=dict)
    scan_options: GroupSearchOptions | None = None
    last_tracker_key: str | None = None


_RANDOM_COLLAGE_SESSION = RandomCollageSession()


def _prompt_highest_collage_id(tracker: TrackerConfig, *, current: int | None) -> int | None:
    """Ask for the highest collage ID, saying where to find it if none is saved. None means the user pressed Enter (cancel / keep)."""
    if current is None:
        _ui_info(f"Random collage needs the highest collage ID on {tracker.name.upper()}.")
        _ui_info(
            f"Open {tracker.url.rstrip('/')}/collages.php in your browser and note the ID in the newest "
            "collage's link (collages.php?id=NUMBER). Oatgrass never loads that page itself."
        )
    label = "Highest collage ID (Enter to cancel)" if current is None else f"Highest collage ID (Enter keeps {current})"
    while True:
        text = _ui_prompt(label, default="").strip()
        if not text:
            return None
        value = parse_positive_int(text)
        if value is not None:
            return value
        _ui_warn("Enter a whole number greater than 0 (for example 12345).")


def _ensure_collage_ceiling(store: PreferencesStore, tracker_key: str, tracker: TrackerConfig) -> int | None:
    """The saved highest collage ID, asking only when needed. None = cancelled."""
    record, warning = store.get_ceiling(tracker_key)
    if warning:
        _ui_warn(warning)
    current = record.max_id if record else None
    value = None
    if current is not None:
        if not store.needs_confirmation(tracker_key):
            return current
        if _ui_prompt_yesno(f"Your highest collage ID is {current}. Still correct?", default_yes=True):
            value = current
    if value is None:
        value = _prompt_highest_collage_id(tracker, current=current) or current
    if value is not None:
        store.set_ceiling(tracker_key, value, confirm=value == current)
    return value


def _run_preferences(config: OatgrassConfig) -> None:
    """Tools menu: every setting saved in preferences.json, with its value. Enter goes back."""
    store = PreferencesStore(preferences_path_for(config))
    while True:
        try:
            records = {key: store.get_ceiling(key)[0] for key in config.trackers}
        except PreferencesError as exc:
            _ui_error(str(exc))
            _ui_prompt("Press Enter to continue", default="")
            return
        ids = [f"{config.trackers[key].name.upper()} {record.max_id if record else 'unset'}" for key, record in records.items()]
        policy = store.get_candidate_policy()
        name = next(label for _key, value, label, _what in _POLICY_CHOICES if value is policy)
        enabled, hours = store.get_cache_settings()
        console.print("\nPreferences:")
        console.print(f"  [H] Highest collage ID, for Random collage: {', '.join(ids)}")
        console.print(f"  [D] Default candidate policy: {name}")
        console.print(f"  [C] Saved tracker answers are kept for {hours:g} hours{'' if enabled else ' (the cache is off)'}")
        choice = _ui_prompt("Change which (Enter to go back)", default="").strip().upper()
        if not choice:
            return
        if choice == "H":
            _run_set_highest_collage_id(config)
        elif choice == "D":
            _run_set_candidate_policy(config)
        elif choice == "C":
            _run_set_cache_hours(config)
        else:
            _ui_warn(f"'{choice}' is not one of the choices. Type H, D or C, or press Enter to go back.")


def _run_set_candidate_policy(config: OatgrassConfig) -> None:
    """Preferences: what Enter chooses for the candidate policy in the menu."""
    store = PreferencesStore(preferences_path_for(config))
    current = store.get_candidate_policy()
    chosen = _prompt_candidate_policy(current, "Default candidate policy, for searches started from the menu")
    if chosen is current:
        _ui_info("Unchanged.")
        return
    try:
        store.set_candidate_policy(chosen)
    except PreferencesError as exc:
        _ui_error(str(exc))
        return
    name = next(label for _key, value, label, _what in _POLICY_CHOICES if value is chosen)
    _ui_info(f"Saved: {name} is now the default. Each search still asks, and Enter picks it.")


def _run_set_highest_collage_id(config: OatgrassConfig) -> None:
    """Preferences: set the highest collage ID for a tracker."""
    try:
        tracker_key = _prompt_source_tracker_choice(config, _RANDOM_COLLAGE_SESSION.last_tracker_key)
    except ValueError as exc:
        _ui_warn(str(exc))
        _ui_prompt("Press Enter to continue", default="")
        return
    tracker = config.trackers[tracker_key]
    store = PreferencesStore(preferences_path_for(config))
    try:
        record, warning = store.get_ceiling(tracker_key)
        if warning:
            _ui_warn(warning)
        _ui_info(f"{tracker.name.upper()} highest collage ID: {record.max_id if record else 'not set'}")
        value = _prompt_highest_collage_id(tracker, current=record.max_id if record else None)
        if value is None:
            _ui_info("Unchanged.")
        else:
            store.set_ceiling(tracker_key, value)
            _ui_info(f"Saved highest collage ID {value} for {tracker.name.upper()}.")
    except PreferencesError as exc:
        _ui_error(str(exc))
    _ui_prompt("Press Enter to continue", default="")


def _run_set_cache_hours(config: OatgrassConfig) -> None:
    """Preferences: how long saved tracker answers are kept, for every session.

    Saved in preferences.json; Oatgrass sessions running from the same folder
    (including scans already under way) switch to it within a minute.
    """
    store = PreferencesStore(preferences_path_for(config))
    enabled, hours = store.get_cache_settings()
    _ui_info(f"Saved tracker answers are kept for {hours:g} hours." + ("" if enabled else " (The cache is off.)"))
    text = _ui_prompt("Hours to keep them (blank to keep the current time)", default="").strip()
    if not text:
        _ui_info("Unchanged.")
    else:
        try:
            value = float(text)
            store.set_cache_settings(ttl_hours=value)
        except ValueError:
            _ui_warn(f"'{text}' is not a usable number of hours (more than 0, at most 720). Unchanged.")
        except PreferencesError as exc:
            _ui_error(str(exc))
        else:
            response_cache.refresh_ttl(force=True)
            _ui_info(
                f"Saved: {value:g} hours. Sessions already running from this folder switch to it "
                f"within {TTL_RECHECK_SECONDS:g} seconds; new sessions start with it."
            )
    _ui_prompt("Press Enter to continue", default="")


def _parse_category_numbers(text: str, table: dict[int, str]) -> set[int] | None:
    chosen: set[int] = set()
    for part in text.replace(",", " ").split():
        if not part.isdigit() or int(part) not in table:
            return None
        chosen.add(int(part))
    return chosen or None


def _prompt_draw_filters(tracker_key: str) -> DrawFilters:
    table = category_table(tracker_key)
    category_ids: frozenset[int] | None = None
    if table is None:
        _ui_info("No built-in category list for this tracker, so the category filter is unavailable.")
    else:
        console.print("\nCategory filter (Artist collages hold artists, not albums, and are never drawn):")
        console.print("  " + "   ".join(f"[{cid}] {name}" for cid, name in sorted(table.items())))
        while True:
            text = _ui_prompt("Categories (numbers separated by commas; Enter for any)", default="").strip()
            if not text:
                break
            parsed = _parse_category_numbers(text, table)
            if parsed is not None:
                category_ids = frozenset(parsed)
                break
            _ui_warn("Use category numbers from the list, separated by commas.")
    min_albums: int | None = None
    while True:
        text = _ui_prompt("Only collages with MORE than this many albums (Enter for any)", default="").strip()
        if not text:
            break
        if text.isascii() and text.isdigit():
            min_albums = int(text)
            break
        _ui_warn("Enter a whole number, or press Enter for no size filter.")
    return DrawFilters(category_ids=category_ids, min_albums=min_albums)


def _prompt_draw_mode() -> DrawMode:
    console.print("\nDraw mode (newest to oldest):")
    for mode in DrawMode:
        suffix = "  (R also works; Enter picks this)" if mode is DrawMode.RANDOM else ""
        console.print(f"  [{int(mode)}] {DRAW_MODE_LABELS[mode]}{suffix}")
    text = _ui_prompt("Draw mode", default=str(int(DrawMode.RANDOM))).strip().upper()
    if text == "R":
        return DrawMode.RANDOM
    if text.isascii() and text.isdigit() and int(text) in {int(m) for m in DrawMode}:
        return DrawMode(int(text))
    _ui_warn(f"'{text}' is not a draw mode; using Random.")
    return DrawMode.RANDOM


def _draw_blocking(tracker: TrackerConfig, drawer: CollageDrawer, mode: DrawMode, filters: DrawFilters, ceiling: int) -> DrawResult:
    """One draw. Every lookup goes through the Gazelle client's shared pacing."""

    # A Compact (abbrev) scan leaves behind a process-wide logger that hides
    # pacing waits. A draw can wait about a minute per lookup on a budgeted
    # tracker, so without this it would look hung. Always show the waits.
    logger.get_logger().show_pacing_status = True

    def _report(candidate: int, done: int | None, entry) -> None:
        if entry.info is None:
            outcome = f"no collage ({entry.miss_reason})"
        else:
            category = entry.info.category_name or "unknown category"
            outcome = f"{entry.info.name or '(untitled)'} [{category}]"
        step = "saved answer" if done is None else f"lookup {done}/{drawer.attempt_cap}"
        _ui_info(f"  {step}: collage {candidate}: {outcome}")

    async def _run() -> DrawResult:
        adapter = GazelleServiceAdapter(tracker, timeout=20)
        try:
            return await drawer.draw(adapter, mode, filters, ceiling, on_lookup=_report)
        finally:
            await adapter.close()

    return asyncio.run(_run())


def _preview_collage(
    config: OatgrassConfig, tracker_key: str, tracker: TrackerConfig, info, target_key: str | None = None
) -> None:
    table = category_table(tracker_key) or {}
    try:
        _, target = pick_target_tracker(config.trackers, tracker_key, target_key)
        direction = f"{tracker.name.upper()} -> {target.name.upper()}"
    except ValueError:
        direction = tracker.name.upper()
    category = info.category_name or table.get(info.category_id if info.category_id is not None else -1, "unknown")
    console.print()
    _ui_info(f"Direction: {direction}")
    _ui_info(f"Collage:   {info.name or '(untitled)'}")
    _ui_info(f"URL:       {collage_url(tracker.url, info.collage_id)}")
    _ui_info(f"Category:  {category}")
    _ui_info(f"Albums:    {'unknown' if info.album_count is None else info.album_count}")


def _prompt_action(*actions: tuple[str, str]) -> str:
    """One line of (key, name) choices. Returns the key; Enter means the first one."""
    console.print("\n  " + "   ".join(f"[{key}] {name}" for key, name in actions))
    label = ", ".join(name for _key, name in actions[:-1]) + f", or {actions[-1][1]}"
    hints = [f"{key} ({name.lower()})" for key, name in actions]
    while True:
        text = _ui_prompt(label, default=actions[0][0]).strip().lower()
        for key, name in actions:
            if text in {key.lower(), name.lower()}:
                return key
        _ui_warn(f"Choose {', '.join(hints[:-1])} or {hints[-1]}.")


def _run_random_collage_scan(
    config: OatgrassConfig, url: str, options: GroupSearchOptions, target_key: str | None = None
) -> ScanOutcome:
    """Run the normal scan workflow on a URL and report how it ended."""
    try:
        result = _launch_group_search(config, url, None, options, target_key)
    except KeyboardInterrupt:
        _ui_warn("Scan interrupted.")
        return ScanOutcome.CANCELED
    except Exception as exc:
        _ui_error(f"Scan failed: {exc}")
        return ScanOutcome.FAILED
    return result if isinstance(result, ScanOutcome) else ScanOutcome.FAILED


def _confirm_and_clear_history(store: PreferencesStore, tracker_key: str, tracker: TrackerConfig) -> None:
    if not _ui_prompt_yesno(
        f"Clear skipped/completed history for {tracker.name.upper()}? (other trackers are kept)",
        default_yes=False,
    ):
        return
    try:
        removed = store.clear_history(tracker_key)
    except PreferencesError as exc:
        _ui_error(str(exc))
        return
    _ui_info(f"Cleared {removed} entr{'y' if removed == 1 else 'ies'} for {tracker.name.upper()}.")


def _save_outcome(store: PreferencesStore, tracker_key: str, collage_id: int, outcome: str, saved_text: str) -> bool:
    """Record a skipped or completed collage. False if it could not be saved."""
    try:
        store.record_outcome(tracker_key, collage_id, outcome)
    except PreferencesError as exc:
        _ui_error(str(exc))
        return False
    _ui_info(saved_text)
    return True


def _run_random_collage(config: OatgrassConfig) -> None:
    session = _RANDOM_COLLAGE_SESSION
    if len(config.trackers) < 2:
        _ui_warn("Random collage needs two configured trackers (a source and a target).")
        _ui_prompt("Press Enter to continue", default="")
        return
    try:
        tracker_key = _prompt_source_tracker_choice(config, session.last_tracker_key)
    except ValueError as exc:
        _ui_warn(str(exc))
        _ui_prompt("Press Enter to continue", default="")
        return
    session.last_tracker_key = tracker_key
    tracker = config.trackers[tracker_key]
    store = PreferencesStore(preferences_path_for(config))
    try:
        ceiling = _ensure_collage_ceiling(store, tracker_key, tracker)
        if ceiling is None:
            return
        handled = len(store.handled_ids(tracker_key))
        drawer = session.drawers.get(tracker_key)
        if drawer is None or drawer.base_url != tracker.url:  # Verify can change the url
            drawer = session.drawers[tracker_key] = CollageDrawer(tracker_key=tracker_key, store=store, base_url=tracker.url)
            drawer.load_notes(ceiling)
        if handled:
            _ui_info(f"{handled} collage(s) already skipped or completed on {tracker.name.upper()} will not be offered.")
            if _ui_prompt(f"Press Enter to continue, or C to clear {tracker.name.upper()} history", default="").strip().lower() == "c":
                _confirm_and_clear_history(store, tracker_key, tracker)
    except PreferencesError as exc:
        _ui_error(str(exc))
        _ui_prompt("Press Enter to continue", default="")
        return

    target_key = _prompt_target_tracker(config, tracker_key)
    filters = _prompt_draw_filters(tracker_key)
    mode = _prompt_draw_mode()
    _random_collage_loop(config, session, store, drawer, tracker_key, tracker, mode, filters, ceiling, target_key)


def _random_collage_loop(
    config: OatgrassConfig,
    session: RandomCollageSession,
    store: PreferencesStore,
    drawer: CollageDrawer,
    tracker_key: str,
    tracker: TrackerConfig,
    mode: DrawMode,
    filters: DrawFilters,
    ceiling: int,
    target_key: str | None = None,
) -> None:
    table = category_table(tracker_key)
    name = tracker.name.upper()
    while True:
        try:
            record, _warning = store.get_ceiling(tracker_key)
            if record is not None:
                ceiling = max(ceiling, record.max_id)  # a scan may have raised it
            _ui_info(f"Drawing from {name} (up to {drawer.attempt_cap} lookups; Oatgrass waits between them to stay inside the API limits, so this can take a while)...")
            result = _draw_blocking(tracker, drawer, mode, filters, ceiling)
        except KeyboardInterrupt:
            _ui_info("Draw canceled.")
            return
        except PreferencesError as exc:
            _ui_error(str(exc))
            _ui_prompt("Press Enter to continue", default="")
            return
        except Exception as exc:
            _ui_error(f"Lookup failed: {exc}")
            if _ui_prompt_yesno("Try again?", default_yes=True):
                continue
            return

        ceiling = result.ceiling
        if result.raised_ceiling:
            _ui_info(f"Saved highest collage ID raised to {ceiling}.")
        if result.ceiling_warning:
            _ui_warn(
                f"{MISS_STREAK} lookups in a row found no collage. The saved highest collage ID ({ceiling}) "
                "may be too high; change it under Tools > Preferences."
            )
        if result.skipped_unknown_size:
            _ui_info(f"{result.skipped_unknown_size} collage(s) skipped: size could not be determined.")

        if result.info is not None:
            info = result.info
            _preview_collage(config, tracker_key, tracker, info, target_key)
            action = _prompt_action(("S", "Scan"), ("K", "Skip"), ("C", "Cancel"))
            if action == "C":
                return
            if action == "K":
                skipped_text = "Skipped; this collage will not be offered again."
                if not _save_outcome(store, tracker_key, info.collage_id, OUTCOME_SKIPPED, skipped_text):
                    return
                continue
            if session.scan_options is None:
                session.scan_options = _prompt_group_search_options(config)
            url = collage_url(tracker.url, info.collage_id)
            _ui_info(f"Scanning {url}")
            outcome = _run_random_collage_scan(config, url, session.scan_options, target_key)
            if outcome is ScanOutcome.COMPLETED:
                completed_text = "Scan complete; this collage will not be offered again."
                if not _save_outcome(store, tracker_key, info.collage_id, OUTCOME_COMPLETED, completed_text):
                    return
            else:
                _ui_warn(f"Scan {outcome.value}; this collage stays eligible.")
            if not _ui_prompt_yesno("Draw another collage?", default_yes=True):
                return
            continue

        _ui_info(f"{result.reason} Active filters: {filters.describe(table)}.")
        action = _prompt_action(("K", "Keep looking"), ("H", "Clear history"), ("C", "Cancel"))
        if action == "C":
            return
        if action == "H":
            _confirm_and_clear_history(store, tracker_key, tracker)


def _display_profile_search_result(
    candidate_urls: list[tuple[str, int]],
    processed: int,
    skipped: int,
    policy_summary: PolicySummary | None = None,
) -> None:
    _ui_info(f"Profile search processed={processed}, skipped={skipped}")
    if not candidate_urls:
        _ui_info("No cross-upload candidates found for cached rows.")
    else:
        _ui_info("Candidate source torrents to review:")
        for url, priority in sorted(candidate_urls, key=lambda item: item[1], reverse=True):
            console.print(f"  Priority {priority}: {url}")
    if policy_summary is not None:
        _ui_info(
            "Policy summary: "
            f"promoted={policy_summary.promoted}, "
            f"demoted={policy_summary.demoted}, "
            f"excluded_by_policy={policy_summary.excluded_by_policy}, "
            f"duplicate_24bit={policy_summary.duplicate_24bit}, "
            f"suppressed_total={policy_summary.suppressed_total}"
        )


def _show_profile_search_estimate(
    config: OatgrassConfig,
    source_tracker_key: str,
    list_type: ListType,
    entry_count: int,
    target_key: str | None = None,
) -> None:
    per_row_calls = PROFILE_SEARCH_BEST_CASE_CALLS_PER_ROW
    per_call_seconds = get_effective_interval(GAZELLE_MIN_INTERVAL_SECONDS)
    try:
        source_key, source_tracker = resolve_profile_tracker(config, source_tracker_key)
        _, target_tracker = pick_target_tracker(config.trackers, source_key, target_key)
        # The slower tracker sets the pace.
        slowest = max(
            resolve_tracker_profile(t.name).pacing.min_interval for t in (source_tracker, target_tracker)
        )
        per_call_seconds = get_effective_interval(max(GAZELLE_MIN_INTERVAL_SECONDS, slowest))
        # RED target requires one additional group-detail call in the current flow.
        if behaves_as(target_tracker.name) == "red":
            per_row_calls += 1
    except Exception:
        pass

    best_case_seconds = entry_count * per_row_calls * per_call_seconds
    if best_case_seconds < 60:
        return
    per_row_seconds = per_row_calls * per_call_seconds
    duration_value, duration_unit = _largest_duration_unit(best_case_seconds)
    _ui_info("Estimated time required:")
    _ui_info(f"     {entry_count:,} rows,  about {_format_seconds_value(per_row_seconds)} seconds each")
    _ui_info(f"     = {duration_value:.1f} {duration_unit}")


def _largest_duration_unit(total_seconds: float) -> tuple[float, str]:
    if total_seconds >= 86_400:
        return total_seconds / 86_400, "days"
    if total_seconds >= 3_600:
        return total_seconds / 3_600, "hours"
    return total_seconds / 60, "minutes"


def _format_seconds_value(seconds: float) -> str:
    if float(seconds).is_integer():
        return f"{seconds:.0f}"
    return f"{seconds:.1f}"


def _help_header() -> str:
    return f"OATGRASS v{__version__} - Find candidates for cross-uploading"


COMMANDS: tuple[tuple[str, str], ...] = (
    ("(none)", "Open the menu"),
    ("scan URL_OR_ID", "Search a collage, artist or album for cross-upload candidates"),
    ("forage FILE", "Look up a list of albums on your trackers"),
    ("verify", "Check your API keys"),
    ("pacing [pause|resume|reset]", "Show shared rate limiting, or change it; pause and resume all calls"),
)


def show_help(parser: argparse.ArgumentParser, command: str | None = None) -> None:
    print(_help_header())
    print()
    parser.print_help()
    if command is not None:
        return
    print()
    print("commands:")
    for name, text in COMMANDS:
        print(f"  {name:<22} {text}")
    print()
    print("Run 'oatgrass COMMAND --help' for a command's own options. Options may come before or after the command.")
    print("Older forms still work: 'oatgrass URL_OR_ID' scans, 'oatgrass --verify' verifies.")


def _resolve_depth_effort_from_flags(args: argparse.Namespace) -> tuple[Depth, Effort, float | None]:
    """Depth, effort and time limit from the command line.

    The newer --depth / --effort win; the older flags (--search-groups,
    --no-fallback, --no-discogs) map onto the same control. Raises ValueError
    with a message for the user when flags conflict or a value is unknown.
    """
    if args.search_editions and args.search_groups:
        raise ValueError("Cannot use both --search-editions and --search-groups")
    depth, legacy_effort = from_legacy_flags(
        search_groups=args.search_groups,
        no_fallback=args.no_fallback,
        no_discogs=args.no_discogs,
    )
    if args.depth is not None:
        parsed = parse_depth(args.depth)
        if parsed is None:
            raise ValueError(f"--depth must be groups, media, editions or all (got '{args.depth}')")
        if args.search_groups and parsed is not Depth.GROUPS:
            raise ValueError("--search-groups conflicts with --depth " + parsed.value)
        if args.search_editions and parsed is not Depth.EDITIONS:
            raise ValueError("--search-editions conflicts with --depth " + parsed.value)
        depth = parsed
    effort = legacy_effort
    if args.effort is not None:
        parsed_effort = parse_effort(args.effort)
        if parsed_effort is None:
            raise ValueError(f"--effort must be quick, standard or thorough (got '{args.effort}')")
        if (args.no_fallback or args.no_discogs) and parsed_effort is not legacy_effort:
            raise ValueError("--no-fallback / --no-discogs conflict with --effort " + parsed_effort.value)
        effort = parsed_effort
    if args.max_minutes is not None and not (0 < args.max_minutes < float("inf")):
        raise ValueError("--max-minutes must be a number greater than 0")
    return depth, effort, args.max_minutes


def _resolve_cli_output_modes(args: argparse.Namespace) -> tuple[bool, bool]:
    """Resolve output flags to (abbrev, debug).

    Oatgrass has three real output levels, one flag each: no flag = normal
    (default, full per-entry detail), -q/--quiet = compact (one line per
    entry), -d/--debug = debug. No synonyms, no legacy aliases -- the
    previous four-level model (plus -qq/--quieter, -a/--abbrev, -n/--normal,
    -v/--verbose as deprecated no-op aliases) has been fully removed.

    There is no third "verbose" return value: normal output always shows
    full per-entry detail, so "verbose" was never anything but a synonym for
    "not abbrev" once the four-level model collapsed to three -- carrying it
    as its own parameter through every downstream function was dead weight,
    so it has been removed from the whole call chain, not just from here.
    """
    if args.debug and args.quiet:
        raise ValueError("Cannot combine output modes; choose one of --debug or -q/--quiet")
    return args.quiet, args.debug


def _build_parser(command: str | None) -> argparse.ArgumentParser:
    """The parser for ``oatgrass scan``, ``oatgrass verify``, or plain ``oatgrass``.

    Plain ``oatgrass`` still takes every scan option and ``--verify`` so the
    older forms keep working, but its help shows only the shared options:
    each command's own options are under ``oatgrass COMMAND --help``.
    """
    top = command is None
    hidden = argparse.SUPPRESS
    usages = {
        None: "oatgrass [COMMAND] [-h] [--version] [-c PATH] [--fresh] [--slow [T]] [--unseen N] [--priority]",
        "scan": (
            "oatgrass scan [-h] [-c PATH] [-o DIR] [--from TRACKER] [--to TRACKER] [--fresh] [--slow [T]] [--unseen N] [--priority] "
            "[--depth LEVEL] [--effort LEVEL] [--max-minutes N] [--perfect|--perfecter] "
            "[--debug | -q] (URL_OR_ID | --artist NAME)"
        ),
        "verify": "oatgrass verify [-h] [-c PATH] [--slow [T]] [--unseen N] [--priority]",
    }
    parser = argparse.ArgumentParser(
        prog="oatgrass" if top else f"oatgrass {command}",
        usage=usages[command],
        add_help=False,
        formatter_class=lambda prog: argparse.HelpFormatter(prog, max_help_position=25),
    )
    # What main() reads for every command, for the commands that don't take the option
    parser.set_defaults(
        version=False, verify=command == "verify", fresh=False, artist=None, source=None, url_or_id=None
    )
    general = parser.add_argument_group("options" if top else f"{command} options")
    general.add_argument("-h", "--help", action="store_true", help="Show help")
    if top:
        general.add_argument("--version", action="store_true", help="Show version and exit")
        general.add_argument("--verify", action="store_true", help=hidden)
    general.add_argument("-c", "--config", metavar="PATH", help="Path to config.toml (file or directory)")
    if command != "verify":
        general.add_argument(
            "-o", "--output", metavar="DIR",
            help=hidden if top else "Output directory for run logs (default: ./output)",
        )
        general.add_argument(
            "--fresh",
            action="store_true",
            help="Ignore saved answers and ask the trackers again (new answers are still saved)",
        )
    general.add_argument(
        "--slow",
        nargs="?",
        type=int,
        const=2,
        metavar="T",
        help="Leave room for other tools: T is how many share this account, this run included (bare --slow means 2)",
    )
    general.add_argument(
        "--unseen",
        type=int,
        metavar="N",
        help="How many of them don't share Oatgrass's rate limiting (default: all but this run)",
    )
    general.add_argument(
        "--priority",
        action="store_true",
        help="Go ahead of other runs' calls, except those that have waited over a minute",
    )
    if command == "verify":
        return parser

    def scan_help(text: str) -> str:
        return hidden if top else text

    search_behavior = parser.add_argument_group("search behavior") if not top else parser
    search_behavior.add_argument(
        "--artist",
        metavar="NAME",
        help=scan_help("Scan the albums of this artist, spelled as on the tracker, in place of URL_OR_ID"),
    )
    search_behavior.add_argument(
        "--from",
        dest="source",
        metavar="TRACKER",
        help=scan_help("Tracker that --artist or an ID is on, such as ops (default: RED)"),
    )
    search_behavior.add_argument(
        "--to",
        metavar="TRACKER",
        help=scan_help("Tracker to compare with: candidates are what this tracker lacks (default: OPS for RED, RED for OPS)"),
    )
    search_behavior.add_argument(
        "--depth",
        metavar="LEVEL",
        help=scan_help("How deep to look: groups, media, editions (default) or all (adds encoding gaps)"),
    )
    search_behavior.add_argument(
        "--effort",
        metavar="LEVEL",
        help=scan_help("How hard to search: quick, standard or thorough (default; adds Discogs name variations)"),
    )
    search_behavior.add_argument(
        "--max-minutes",
        metavar="N",
        type=float,
        help=scan_help(
            "Stop starting new albums after N minutes (counted from the start, loading included; "
            "an album already under way finishes); rerun to continue"
        ),
    )
    # Older spellings, still accepted
    for older in ("--search-editions", "--search-groups", "--no-discogs", "--no-fallback"):
        search_behavior.add_argument(older, action="store_true", help=hidden)
    search_behavior.add_argument(
        "--perfect",
        action="store_true",
        help=scan_help("List FLAC candidates only (no MP3 or AAC): better rips move up, weaker ones down"),
    )
    search_behavior.add_argument(
        "--perfecter",
        action="store_true",
        help=scan_help("Like --perfect, but only FLAC from CD or vinyl (no WEB)"),
    )

    output_mode = parser.add_argument_group("output mode (choose one; default is normal)") if not top else parser
    output_mode.add_argument("-q", "--quiet", action="store_true", help=scan_help("Compact output: one line per entry"))
    output_mode.add_argument(
        "-d", "--debug", action="store_true", help=scan_help("Debug output: API calls, JSON responses, timestamps")
    )
    parser.add_argument(
        "url_or_id",
        nargs="?",
        metavar="URL_OR_ID",
        help=hidden if top else "Collage, artist or album URL, or an album (group) ID (read from RED; for another tracker, add --from)",
    )
    return parser


# Options that take a value, so the word after them is never the command.
_OPTIONS_WITH_VALUE = ("-c", "--config", "-o", "--output", "--slow", "--unseen", "--depth", "--effort", "--max-minutes", "--to", "--from", "--artist")


def command_first(argv: list[str]) -> list[str]:
    """Move the command word to the front, so options may come before it.

    ``oatgrass --slow 3 scan URL`` becomes ``oatgrass scan --slow 3 URL``. The
    first plain word decides: a command word moves; anything else (the older
    ``oatgrass URL_OR_ID`` form) leaves the line as it is. Expects a bare
    ``--slow`` already given its value (see normalize_slow_argv).
    """
    skip = False
    for i, token in enumerate(argv):
        if skip:
            skip = False
            continue
        if token in _OPTIONS_WITH_VALUE:
            skip = True
            continue
        if token.startswith("-"):
            continue
        if token in COMMAND_WORDS and i > 0:
            return [token, *argv[:i], *argv[i + 1:]]
        return argv
    return argv


def _exit_on_signal(signum, _frame) -> None:
    """Turn kill/hangup into a normal exit, so this run leaves the shared pacing
    state at once instead of being counted as live for up to 30 minutes."""
    raise SystemExit(128 + signum)


# What to write instead of a character that the output's encoding lacks. Anything else becomes "?".
_PLAIN_CHARACTERS = {"→": "->", "✓": "+", "✗": "x", "└": "`", "≥": ">=", "≤": "<="}


def _plain_characters(error: UnicodeError) -> tuple[str, int]:
    missing = error.object[error.start:error.end]
    return "".join(_PLAIN_CHARACTERS.get(char, "?") for char in missing), error.end


def _make_output_safe() -> None:
    """Keep a file or pipe with a small encoding (cp1252 on Windows) from ending the run.

    A UTF output is left alone. Elsewhere only the characters it lacks are replaced.
    """
    codecs.register_error("oatgrass", _plain_characters)
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower()
        if not encoding.startswith("utf") and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="oatgrass")


def main():
    """Entry point"""
    import signal

    _make_output_safe()

    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _exit_on_signal)

    try:
        argv = command_first(normalize_slow_argv(sys.argv[1:]))
    except ValueError as exc:
        _exit_with_error(str(exc), 2)
    if argv and argv[0] == "forage":
        # Subcommand: everything after "forage" is forage's own command line.
        # A collage URL or bare ID is never the word "forage", so nothing clashes.
        from .forage.cli import main as forage_main

        forage_main(argv[1:], prog="oatgrass forage")
        return
    if argv and argv[0] == "pacing":
        from .pacing_cli import main as pacing_main

        sys.exit(pacing_main(argv[1:], prog="oatgrass pacing"))
    _reset_cli_session_timer()
    command = argv[0] if argv and argv[0] in ("scan", "verify") else None
    parser = _build_parser(command)
    try:
        set_slow_mode_concurrent_runs(None)
        args = parser.parse_args(argv[1:] if command else argv)
        if args.help:
            show_help(parser, command)
            sys.exit(0)
        if args.artist is not None and (args.url_or_id or not args.artist.strip()):
            _exit_with_error("Give --artist one name, and no URL or ID with it.", 2)
        if command == "scan" and not args.url_or_id and args.artist is None:
            _exit_with_error("scan needs a collage, artist or album URL, a group ID, or --artist NAME.", 2)
        if args.source and args.artist is None and not (args.url_or_id or "").isdigit():
            _exit_with_error("--from goes with --artist or an ID. A URL already says which tracker it is on.", 2)
        if command is None and args.url_or_id and not (
            args.url_or_id.startswith(("http://", "https://")) or args.url_or_id.isdigit()
        ):
            # The old "oatgrass URL_OR_ID" form: a word that is neither is a mistyped command.
            _exit_with_error(f"Unknown command: {args.url_or_id}. Commands: {', '.join(COMMAND_WORDS)} (see oatgrass --help).", 2)
        if args.version:
            print(_help_header())
            sys.exit(0)
        try:
            set_slow_mode_concurrent_runs(args.slow, args.unseen)
            set_high_priority(args.priority)
        except ValueError as exc:
            _exit_with_error(str(exc), 1)

        config_path = resolve_config_path(args.config)
        config = load_config(config_path)
        set_budget_min_interval(getattr(getattr(config, "advanced", None), "budget_min_interval_seconds", None))
        configure_from_settings(config, fresh=args.fresh)

        if args.url_or_id or args.artist is not None:
            source_key = None
            try:
                if args.source or args.artist is not None:
                    source_key = resolve_source_key(config.trackers, args.source)
                if args.artist is not None:
                    args.url_or_id = artist_name_url(config.trackers[source_key], args.artist)
                check_scan_target(config.trackers, args.url_or_id, source_key, args.to)
                abbrev, debug = _resolve_cli_output_modes(args)
                depth, effort, max_minutes = _resolve_depth_effort_from_flags(args)
            except ValueError as exc:
                _exit_with_error(str(exc), 1)

            output_dir = Path(args.output).expanduser() if args.output else Path("output")
            strict, basic_mode, no_discogs = search_flags(
                depth, effort, has_discogs_key=bool(getattr(getattr(config, "api_keys", None), "discogs_key", ""))
            )
            candidate_policy = _resolve_candidate_policy_from_flags(args)
            
            outcome = asyncio.run(
                run_group_search_workflow(
                    config,
                    args.url_or_id,
                    tracker_key=source_key,
                    strict=strict,
                    abbrev=abbrev,
                    debug=debug,
                    basic=basic_mode,
                    no_discogs=no_discogs,
                    candidate_policy=candidate_policy,
                    output_dir=output_dir,
                    depth=depth,
                    max_minutes=max_minutes,
                    target_key=args.to,
                )
            )
            sys.exit(1 if outcome == ScanOutcome.FAILED else 0)

        if args.verify:
            _emit_slow_mode_info_once()
            # verify_api_keys() prints its own "Verifying API Keys..." banner;
            # don't duplicate it here.
            result = asyncio.run(verify_api_keys(config))
            sys.exit(0 if result else 1)
        else:
            main_menu(config)
            sys.exit(0)
    except KeyboardInterrupt:
        _ui_goodbye_with_elapsed()
        sys.exit(130)
    except EOFError:  # end of input, not an interrupt
        _ui_goodbye_with_elapsed()
        sys.exit(0)
    except Exception as e:
        if _is_internal_defect(e):
            print(redact(traceback.format_exc()), file=sys.stderr)
            # Also append to the current run's log file if one is still open
            # (an exception raised outside a workflow's own try/finally, e.g.
            # during menu navigation, may not have closed it yet); otherwise
            # fall back to a standalone crash file, since the common case --
            # a defect inside run_group_search_workflow -- already closed the
            # run log via its own finally block before we got here.
            file_handle = getattr(logger.get_logger(), "_file_handle", None)
            if file_handle is not None:
                try:
                    file_handle.write(redact(traceback.format_exc()) + "\n")
                    file_handle.flush()
                except OSError:
                    pass
                crash_path = None
            else:
                crash_path = _write_crash_report()
            location = f" Full traceback saved to {crash_path}." if crash_path else ""
            _ui_error(
                f"Unexpected internal error ({type(e).__name__}: {e}). "
                "This looks like a bug, not a normal failure." + location
            )
        else:
            _ui_error(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
