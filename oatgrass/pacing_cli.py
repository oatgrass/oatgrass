"""``oatgrass pacing``: show shared pacing on this machine, clear it, or pause and resume calls by hand.

Reads and writes only the local shared state (Sagegrass): no tracker is called.
"""

from __future__ import annotations

import argparse
import math
import sys

import sagegrass

from oatgrass.rate_limits import _describe_hold, _format_whole_seconds, describe_sharing_flags
from oatgrass.tracker_profile import is_tracker_called

ACTIONS = ("pause", "resume", "reset")
_ALL = "*"


def _parser(prog: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        description="Show or change the rate limiting that Oatgrass (and all Sagegrass scripts) share. No tracker is called.",
        epilog=(
            "pause: stop all calls from Oatgrass (and all Sagegrass scripts) until 'resume'. "
            "reset: clear the --slow/--unseen setting and go back to the usual pace."
        ),
        add_help=False,
    )
    p.add_argument("-h", "--help", action="help", help="Show help")
    p.add_argument("action", nargs="?", metavar="pause|resume|reset", help="What to change (default: only show)")
    p.add_argument("--tracker", metavar="NAME", help="Only this tracker (e.g. red)")
    return p


def _seconds(seconds: float) -> str:
    return _format_whole_seconds(math.ceil(seconds))


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _pause_reason(status: sagegrass.ServiceStatus) -> str:
    return {"refusal": " after a refusal", "no_reply": " after a call with no reply"}.get(status.pause_reason or "", "")


def _line(status: sagegrass.ServiceStatus) -> str:
    name = status.name.upper()
    parts = [_count(len(status.sessions), "active session")]
    if status.paused_by_user:
        again = "" if status.paused_as in (None, _ALL) else f" --tracker {status.paused_as}"
        parts.append(f"paused by you (run 'oatgrass pacing resume{again}')")
    if status.total_tools is None:
        parts.append("no --slow setting")
    else:
        flags = describe_sharing_flags(status.total_tools, status.unseen_tools or 1)
        parts.append(f"{_describe_hold(status.total_tools, status.unseen_tools or 1)} ({flags})")
        if status.disagreement:
            parts.append("runs disagreed, holding the more cautious value")
    if status.pause_seconds > 0:
        parts.append(f"paused for another {_seconds(status.pause_seconds)}{_pause_reason(status)}")
    if status.trial:
        parts.append("the next call tests whether it answers again")
    elif status.refusals:
        faster = "" if status.faster_in_seconds is None else f", faster in {_seconds(status.faster_in_seconds)} if nothing is refused"
        parts.append(f"slowed to {status.share} of the usual pace after {_count(status.refusals, 'refusal')}{faster}")
    if status.first_reply_seconds > 0:
        parts.append(f"other {name} calls must wait up to {_seconds(status.first_reply_seconds)} for the first reply")
    if status.name != status.service:  # a script's or a config file's own name for it
        parts.insert(0, f"another name for {status.service.upper()}")
    return f"  {name:<8} " + "; ".join(parts)


def _join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _show(status: sagegrass.Status, wanted: str | None) -> None:
    services = [s for s in status.services if wanted is None or wanted in (s.name, s.service)]
    if status.all_paused_by_user and wanted in status.resumed:
        print(f"All other calls are paused by you, but not {wanted.upper()}.")
    elif status.all_paused_by_user:
        but = f", except {_join([name.upper() for name in status.resumed])}" if status.resumed else ""
        print(f"All calls are paused by you{but}. Run 'oatgrass pacing resume' to allow them again.")
    if services:
        print("Shared rate limiting on this computer:")
        for service in services:
            print(_line(service))
    elif not status.all_paused_by_user:
        where = f" for {wanted.upper()}" if wanted else ""
        print(f"No active Oatgrass sessions, --slow settings or pauses{where} on this computer.")


def _pause(wanted: str | None, service: str | None) -> None:
    changed = sagegrass.pause(wanted or _ALL, service=service)
    what = wanted.upper() if wanted else "all calls"
    again = f"oatgrass pacing resume --tracker {wanted}" if wanted else "oatgrass pacing resume"
    if not changed:
        print(f"{wanted.upper() + ' was' if wanted else 'All calls were'} already paused. Run '{again}' to allow calls again.")
        return
    stop = "stop calling it" if wanted else "stop calling every tracker and Discogs"
    print(
        f"Paused {what}. Oatgrass (and all Sagegrass scripts) will {stop} within a few seconds. Other scripts are not paused. "
        f"Run '{again}' to allow calls again. "
        "Restarting the computer may also end the pause."
    )


def _resume(wanted: str | None, service: str | None) -> None:
    changed = sagegrass.resume(wanted or _ALL, service=service)
    what = wanted.upper() if wanted else "all calls"
    if not changed:
        print(f"{what} was not paused." if wanted else "No calls were paused.")
        return
    waits = [s for s in sagegrass.status().services if s.pause_seconds > 0 and wanted in (None, s.name)]
    if wanted and waits:
        print(f"Resumed {what}. It still has {_seconds(waits[0].pause_seconds)} to wait{_pause_reason(waits[0])}.")
        return
    print(f"Resumed {what}.")
    for s in waits:
        print(f"{s.name.upper()} still has {_seconds(s.pause_seconds)} to wait.")


def _reset(wanted: str | None) -> None:
    results = sagegrass.reset(wanted)
    if not results:
        print(f"Nothing to reset{' for ' + wanted.upper() if wanted else ''}: no --slow setting, and no slowdown.")
        return
    for r in results:
        cleared = []
        if r.total_tools is not None:
            cleared.append(describe_sharing_flags(r.total_tools, r.unseen_tools or 1))
        if r.slowdown:
            cleared.append("the slowdown after refusals")
        left = f" It still has {_seconds(r.pause_seconds)} to wait." if r.pause_seconds > 0 else ""
        print(f"{r.name.upper()}: cleared {_join(cleared)}.{left} {_count(r.sessions, 'Oatgrass session')} still "
              f"{'shares' if r.sessions == 1 else 'share'} its limit.")


def main(argv: list[str] | None = None, *, prog: str = "oatgrass pacing") -> int:
    args = _parser(prog).parse_args(argv)
    if args.action not in (None, *ACTIONS):
        print(f"Unknown word '{args.action}'. Use 'oatgrass pacing' to show, or add pause, resume or reset.", file=sys.stderr)
        return 2
    wanted = (args.tracker or "").strip().lower() or None
    try:
        status = sagegrass.status()
        # A tracker with ``like`` in the config file is known here only while it is in use.
        services = {**{s.name: s.service for s in status.services}, **{name: name for name in sagegrass.profiles.PROFILES}}
        if wanted is not None:
            wanted = next((name for name in services if is_tracker_called(wanted, name)), wanted)
            if wanted not in services:
                print(f"No tracker '{args.tracker}'. Trackers: {', '.join(sorted(services))}.", file=sys.stderr)
                return 2
        service = services.get(wanted) if wanted else None
        if args.action == "pause":
            _pause(wanted, service)
        elif args.action == "resume":
            _resume(wanted, service)
        elif args.action == "reset":
            _reset(wanted)
        else:
            _show(status, wanted)
    except sagegrass.SagegrassError as exc:
        if args.action == "pause":
            print(f"Calls are NOT paused: the shared rate limiting state could not be changed ({exc}).", file=sys.stderr)
        else:
            print(f"Can't use the shared rate limiting state: {exc}", file=sys.stderr)
        return 1
    return 0


# The words cli.py dispatches on (it imports them from here).
COMMAND_WORDS = ("scan", "verify", "forage", "pacing")


def normalize_slow_argv(argv: list[str]) -> list[str]:
    """Let a bare ``--slow`` (meaning 2) sit before a word that is not a number.

    argparse would otherwise take the next word as --slow's value
    (``oatgrass --slow scan`` failed with "invalid int value: 'scan'").
    A word that is none of a number, a command, an option, a URL or an
    existing file is a mistyped value: ValueError, in words for the user.
    """
    import os

    out: list[str] = []
    for i, token in enumerate(argv):
        out.append(token)
        if token == "--slow":
            following = argv[i + 1] if i + 1 < len(argv) else None
            if following is None or following.startswith("-") or following.isdigit():
                continue
            if (
                following in COMMAND_WORDS
                or following.startswith(("http://", "https://"))
                or os.path.exists(following)
            ):
                out.append("2")
            else:
                raise ValueError(f"--slow takes a number of tools, 2 or more (not '{following}').")
    return out
