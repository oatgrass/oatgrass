"""``oatgrass forage``: command line and the run shared with the menu.

Everything that touches the tracker is oatgrass's own code: its API client
(retries, 429 handling), its Sagegrass pacing store shared by every oatgrass and
forage session on this machine, OPS's catalog-cost budget, RED's request
window, its config.toml and its progress line. This module only feeds it
the list and writes the results.

Every tracker with an API key is searched at once, one task per tracker:
each tracker has its own pacing budget, so they don't wait on each other.
A line's block is written as soon as every tracker has answered it, in list
order, so the results file always holds everything finished so far.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

import aiohttp

from oatgrass import logger as og_logger
from oatgrass.activity import activity
from oatgrass.config import OatgrassConfig, TrackerConfig, load_config, resolve_config_path
from oatgrass.network_wait import waits_for_network
from oatgrass.progress_timing import TICKER_INTERVAL_SECONDS, build_task_timing_phrase, format_progress_bar
from oatgrass.rate_limits import (
    CostListUnavailable,
    PacingCoordinationUnavailable,
    UnknownBudgetAction,
    set_budget_min_interval,
    set_high_priority,
    set_slow_mode_concurrent_runs,
)
from oatgrass.redaction import redact
from oatgrass.response_cache import cache as response_cache, configure_from_settings
from oatgrass.run_record import JsonlWriter
from oatgrass.search.gazelle_client import GazelleServiceAdapter
from oatgrass.search.resilience import NotAnApiAnswer, ServerUnreachable
from oatgrass.tracker_profile import is_tracker_called
from oatgrass.__version__ import __version__

from .intake import Wanted, read_wanted
from .matcher import DEFAULT_MIN_CONFIDENCE, Finding, find_all, interpretation_warnings
from .output import TrackerColumn, column_record, format_block, open_next, summarize

USER_AGENT = f"Oatgrass/{__version__} (forage)"  # one product to the trackers
REQUEST_TIMEOUT_SECONDS = 30
LABEL_WIDTH = 40


class ForageError(ValueError):
    """A problem with the list or the trackers, found before any search is sent."""


class ForageClient(GazelleServiceAdapter):
    """oatgrass's client; its User-Agent adds that the call comes from forage."""

    def _get_headers(self) -> dict[str, str]:
        headers = super()._get_headers()
        headers["User-Agent"] = USER_AGENT
        return headers


def _parser(prog: str = "oatgrass forage") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        description="Look up 'Artist - Album' lines on your Gazelle trackers (RED, OPS). A simple search: "
        "it reports where each album is, nothing more.",
    )
    p.add_argument("input", type=Path, help="Text file, one 'Artist - Album' per line (numbering like '1.' or '2)' is fine)")
    p.add_argument("-t", "--tracker", help="Search only this tracker from config.toml, e.g. red or ops (default: every tracker with an API key)")
    p.add_argument("-c", "--config", metavar="PATH", help="config.toml, or its folder (default: the same one oatgrass uses)")
    p.add_argument("-o", "--output", metavar="DIR", type=Path, default=Path("output"), help="Where result files go (default: ./output)")
    p.add_argument(
        "--min-confidence",
        type=_whole_number(0, 100),
        default=DEFAULT_MIN_CONFIDENCE,
        metavar="N",
        help=f"Report only hits scoring at least N of 100 (default: {DEFAULT_MIN_CONFIDENCE})",
    )
    p.add_argument("--max-tiers", type=_whole_number(1), metavar="N", help="Send at most N searches per line and tracker, volumes included (default: all tiers, stopping early on a confident hit)")
    p.add_argument("--fresh", action="store_true", help="Ignore saved answers and ask the trackers again")
    p.add_argument("--slow", nargs="?", type=int, const=2, metavar="T", help="Leave room for other tools: T is how many share each tracker account, this run included (bare --slow means 2)")
    p.add_argument("--unseen", type=int, metavar="N", help="How many of them don't share Oatgrass's rate limiting (default: all but this run)")
    p.add_argument("--priority", action="store_true", help="Go ahead of other runs' calls, except those that have waited over a minute")
    p.add_argument("-d", "--debug", action="store_true", help="Log API calls and rate limiting detail")
    return p


def _whole_number(least: int, most: int | None = None) -> Callable[[str], int]:
    """An argparse type: a whole number within these limits."""
    def number(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            value = None
        if value is None or value < least or (most is not None and value > most):
            limits = f"{least} or more" if most is None else f"from {least} to {most}"
            raise argparse.ArgumentTypeError(f"give a whole number, {limits} (not '{text}')")
        return value

    return number


def _pick_trackers(trackers: dict[str, TrackerConfig], wanted: str | None) -> list[TrackerConfig]:
    if wanted:
        for key, tracker in trackers.items():
            if is_tracker_called(wanted, key, tracker.name):
                return [tracker]
        raise ForageError(f"No tracker '{wanted}' in your config file (have: {', '.join(trackers) or 'none'}).")
    usable = [t for t in trackers.values() if t.api_key and t.like is None]
    if not usable:
        if any(t.api_key for t in trackers.values()):
            raise ForageError("Name the tracker to search with --tracker.")
        raise ForageError("No tracker in your config file has an api_key.")
    return usable


def _short(text: str, width: int = LABEL_WIDTH) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


@dataclass
class TrackerRun:
    """One tracker's progress through the list."""

    config: TrackerConfig
    results: dict[int, list[Finding]] = field(default_factory=dict)
    current: str = ""
    tier: str = ""
    stopped: str = ""  # why it stopped before the end; "" while running or once finished
    finished: bool = False

    @property
    def name(self) -> str:
        return self.config.name.upper()

    @property
    def done(self) -> int:
        return len(self.results)


class ResultWriter:
    """Writes each line's block once every tracker has answered it, in list order."""

    def __init__(self, out: TextIO, wanted: list[Wanted], runs: list[TrackerRun], log,
                 record: JsonlWriter | None = None) -> None:
        self.out, self.wanted, self.runs, self.log = out, wanted, runs, log
        self.record = record
        self.next = 0
        self.rows: list[list[TrackerColumn]] = []
        self.warning_count = 0

    def _ready(self, index: int) -> bool:
        return all(index in run.results or run.stopped for run in self.runs)

    def flush(self) -> None:
        while self.next < len(self.wanted) and self._ready(self.next):
            self._write_next(unfinished="")

    def finish(self, unfinished: str) -> None:
        """Write every line not yet written; trackers that never reached one say ``unfinished``."""
        while self.next < len(self.wanted):
            self._write_next(unfinished)

    def _write_next(self, unfinished: str) -> None:
        index = self.next
        item = self.wanted[index]
        columns = [
            TrackerColumn(
                name=run.name,
                base_url=run.config.url,
                findings=run.results.get(index),
                not_searched=run.stopped or unfinished,
            )
            for run in self.runs
        ]
        warnings = [*item.warnings, *interpretation_warnings(item)]
        self.out.write(format_block(item.label, columns, warnings))
        self.out.flush()
        if self.record and self.record.active:
            self.record.write({
                "type": "entry", "task": index + 1, "total": len(self.wanted),
                "line": item.line, "label": item.label, "artist": item.artist, "album": item.album,
                "warnings": warnings, "trackers": [column_record(column) for column in columns],
            })
        for warning in warnings:
            self.log.log(f"{item.label}: {warning}", "[warn] ", style="yellow")
        for column in columns:
            for finding in column.findings or []:
                self.log.debug(
                    f"{column.name} {finding.wanted.label}: confidence {finding.best}, {len(finding.hits)} URL(s); "
                    f"tiers: {', '.join(finding.tiers_tried)}"
                )
        self.rows.append(columns)
        self.warning_count += len(warnings)
        self.next += 1


async def _search_tracker(
    run: TrackerRun, args, wanted: list[Wanted], writer: ResultWriter, log
) -> None:
    # Keep oatgrass's default concurrency: a call nests the budget-catalog fetch
    # inside its own slot, so a limit of 1 deadlocks. Lines are still searched
    # one at a time per tracker, and Sagegrass paces every call regardless.
    client = ForageClient(run.config, timeout=REQUEST_TIMEOUT_SECONDS)
    name = run.name

    def on_tier(label: str) -> None:
        run.tier = label
        log.refresh_live()

    try:
        for index, item in enumerate(wanted):
            run.current, run.tier = item.label, ""
            log.refresh_live()
            run.results[index] = await find_all(
                client, item, min_confidence=args.min_confidence, max_tiers=args.max_tiers, on_tier=on_tier
            )
            writer.flush()
        run.finished = True
    except UnknownBudgetAction as exc:
        log.error(_named(name, exc))
        run.stopped = "unknown budget action"
    except PacingCoordinationUnavailable as exc:
        log.error(_named(name, exc))
        run.stopped = (
            f"{name}'s list of API call costs could not be read" if isinstance(exc, CostListUnavailable) else "shared rate limiting unavailable"
        )
    except ServerUnreachable as exc:  # a lost network, a wrong url or a redirect
        log.error(str(exc))
        run.stopped = f"{name} could not be reached"
    except aiohttp.ClientResponseError as exc:
        hint = {401: " Check its api_key in your config file.", 403: " Check its api_key in your config file.", 404: " Check its url in your config file."}.get(exc.status, "")
        log.error(f"{name} answered HTTP {exc.status}.{hint}")
        run.stopped = f"{name} answered HTTP {exc.status}"
    except (ValueError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
        if not og_logger.was_reported(exc):
            log.error(str(exc) if isinstance(exc, NotAnApiAnswer) else f"{name} search failed: {exc or type(exc).__name__}")
        run.stopped = f"{name} search failed"
    finally:
        await client.close()
        writer.flush()


def _named(name: str, exc: Exception) -> str:
    """The error's text, which often names the tracker already."""
    text = str(exc)
    return text if text.startswith(f"{name}: ") else f"{name}: {text}"


@waits_for_network
async def _run(args, runs: list[TrackerRun], wanted: list[Wanted], writer: ResultWriter) -> None:
    log = og_logger.get_logger()
    total = len(wanted)
    started = time.monotonic()
    width = max(len(run.name) for run in runs)

    def task_line() -> str:
        lines = []
        for run in runs:
            name = run.name.ljust(width)
            if run.finished:
                lines.append(f"{name} done ({total} of {total})")
                continue
            if run.stopped:
                lines.append(f"{name} stopped after {run.done} of {total}: {run.stopped}")
                continue
            fraction = run.done / total if total else 1.0
            timing = build_task_timing_phrase(total, run.done, started)
            step = f" · {run.tier}" if run.tier else ""
            lines.append(
                f"{name} [{min(run.done + 1, total)} of {total}] {format_progress_bar(fraction, width=20)} {timing}"
                f"\n{' ' * (width + 1)}{_short(run.current)}{step}"
            )
        return "\n".join(lines)

    async def ticker() -> None:
        while True:
            await asyncio.sleep(TICKER_INTERVAL_SECONDS)
            log.refresh_live()

    with log.live_progress():
        log.set_live_task(task_line)
        log.set_live_step(lambda: activity.describe() or None)
        tick = asyncio.create_task(ticker())
        try:
            await asyncio.gather(*(_search_tracker(run, args, wanted, writer, log) for run in runs))
        finally:
            tick.cancel()


@dataclass
class ForageOptions:
    tracker: str | None = None  # None: every tracker with an API key
    output: Path = Path("output")
    min_confidence: int = DEFAULT_MIN_CONFIDENCE
    max_tiers: int | None = None
    debug: bool = False


@dataclass
class ForageOutcome:
    code: int  # 0 done, 2 a tracker stopped early, 130 Ctrl-C
    summary: str
    out_path: Path


def check_trackers(config: OatgrassConfig, wanted_tracker: str | None) -> list[TrackerConfig]:
    """The trackers to search, or ForageError saying what to fix in your config file."""
    trackers = _pick_trackers(config.trackers, wanted_tracker)
    for tracker in trackers:
        if not tracker.api_key:
            raise ForageError(f"{tracker.name} has no api_key in your config file.")
    return trackers


def run_forage(config: OatgrassConfig, input_path: Path, options: ForageOptions) -> ForageOutcome:
    """Search one list on the chosen trackers and write the results file.

    Shared by ``oatgrass forage`` and oatgrass's menu. It expects pacing and
    the response cache to be set up already (``main`` does it for the command;
    oatgrass does it at startup) and leaves them as they are. It uses its own
    log file for the run and puts the previous logger back afterwards.
    """
    if input_path.is_dir():
        raise ForageError(f"{input_path} is a folder; give a text file with one album per line.")
    if not input_path.is_file():
        raise ForageError(f"Input file not found: {input_path}")
    trackers = check_trackers(config, options.tracker)
    try:
        wanted = read_wanted(input_path)
    except OSError as exc:
        raise ForageError(f"Can't read {input_path}: {exc.strerror or exc}") from None
    if not wanted:
        raise ForageError(f"Nothing to search in {input_path}.")

    response_cache.begin_scan(fresh=response_cache.fresh)  # forget answers held from an earlier run
    try:
        out_path, out = open_next(options.output)
    except OSError as exc:
        raise ForageError(f"Can't write results to {options.output}: {exc.strerror or exc}. Choose another folder with --output.") from None
    previous_log = og_logger.get_logger()
    log = og_logger.OatgrassLogger(log_file=out_path.with_suffix(".log"), debug=options.debug, quiet=True)
    og_logger.set_logger(log)
    runs = [TrackerRun(config=t) for t in trackers]
    record = JsonlWriter()
    record.open(out_path.with_suffix(".jsonl"))
    record.write_run(
        command="forage", version=__version__, entries=len(wanted), text_file=out_path.name,
        trackers=[{"name": run.name, "url": run.config.url.rstrip("/")} for run in runs],
        options={"min_confidence": options.min_confidence, "max_tiers": options.max_tiers},
    )
    writer = ResultWriter(out, wanted, runs, log, record)
    where = ", ".join(f"{run.name} {run.config.url}" for run in runs)
    titles = f"{len(wanted)} title{'' if len(wanted) == 1 else 's'}"
    log.progress(f"Oatgrass {__version__} forage: {titles} → {out_path}  ({where})")

    code = 0
    failed = ""
    try:
        asyncio.run(_run(options, runs, wanted, writer))
        writer.finish(unfinished="stopped")
        if any(run.stopped for run in runs):
            code = 2
    except KeyboardInterrupt:
        log.warning("Stopped by Ctrl-C; results so far are saved.")
        writer.finish(unfinished="stopped by Ctrl-C")
        code = 130
    except Exception as exc:
        failed = str(exc) or type(exc).__name__
        raise
    finally:
        record.write_summary(
            outcome="stopped" if code == 130 else "failed" if failed or code else "completed",
            entries=len(writer.rows), warnings=writer.warning_count,
            trackers=[{"name": run.name, "answered": run.done, "stopped": run.stopped or None} for run in runs],
        )
        record.close()
        summary = summarize(writer.rows, [run.name for run in runs], writer.warning_count)
        if failed:
            out.write(f"Did not finish: {redact(failed)}\n")
        out.write(f"Summary: {summary}\n")
        out.close()
        if failed:
            log.close()
            og_logger.set_logger(previous_log)

    if code == 0:
        log.success(f"{summary}. Results: {out_path}")
    else:
        log.info(f"Stopped early. {summary}. Results so far: {out_path}")
    log.close()
    og_logger.set_logger(previous_log)
    return ForageOutcome(code=code, summary=summary, out_path=out_path)


def _fail(message: str) -> None:
    """Exit with an error line in the same style as the rest of Oatgrass."""
    og_logger.error(message)
    sys.exit(1)


def main(argv: list[str] | None = None, *, prog: str = "oatgrass forage") -> None:
    """``oatgrass forage``: oatgrass's ``main`` passes everything after the word ``forage``."""
    from oatgrass.pacing_cli import normalize_slow_argv

    try:
        normalized = normalize_slow_argv(list(argv if argv is not None else sys.argv[1:]))
    except ValueError as exc:
        _parser(prog).error(str(exc))
    args = _parser(prog).parse_args(normalized)
    try:
        set_slow_mode_concurrent_runs(args.slow, args.unseen)
        set_high_priority(args.priority)
    except ValueError as exc:
        _fail(str(exc))
    config = load_config(resolve_config_path(args.config))

    set_budget_min_interval(config.advanced.budget_min_interval_seconds)
    configure_from_settings(config, fresh=args.fresh)  # oatgrass's cache and its saved settings
    options = ForageOptions(
        tracker=args.tracker,
        output=args.output,
        min_confidence=args.min_confidence,
        max_tiers=args.max_tiers,
        debug=args.debug,
    )
    try:
        outcome = run_forage(config, args.input, options)
    except (ForageError, PacingCoordinationUnavailable) as exc:
        # The same expected failures the menu's Forage reports without a traceback.
        _fail(str(exc))
    finally:
        response_cache.close()
    sys.exit(outcome.code)

