"""The state of shared pacing on this computer, and what the user can change by hand. No service is called."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from . import turns
from .codes import Answer
from .profiles import PROFILES
from .state import EVERY_SERVICE, Scope, State


@dataclass(frozen=True)
class Session:
    tool: str  # such as "oatgrass/0.8.0"
    pid: int | None


@dataclass(frozen=True)
class ServiceStatus:
    name: str  # the running tools' own name for it, else the service's
    service: str
    domain: str | None  # None: paused by hand, but not used yet
    sessions: tuple[Session, ...] = ()
    share: Fraction = Fraction(1)  # of Sagegrass's usual pace
    refusals: int = 0
    pause_seconds: float = 0.0
    pause_reason: str | None = None  # "refusal", "no_reply" or "restart"
    # How long ago. Only for services that slow down after refusals: not OPS
    last_refusal_seconds: float | None = None
    faster_in_seconds: float | None = None  # until the next step up, if nothing is refused
    trial: bool = False  # one call is testing the service, or will
    # Other calls wait at most this long for the reply that shows the budget
    first_reply_seconds: float = 0.0
    total_tools: int | None = None
    unseen_tools: int | None = None
    disagreement: bool = False
    paused_by_user: bool = False
    # The name that the user paused: this one, its service, or "*" for all. ``resume`` takes the same
    paused_as: str | None = None
    notices: tuple[Answer, ...] = ()


@dataclass(frozen=True)
class Status:
    services: tuple[ServiceStatus, ...] = ()
    # Every service, those not used yet included, except those in ``resumed``
    all_paused_by_user: bool = False
    resumed: tuple[str, ...] = ()  # allowed again by name while all are paused


@dataclass(frozen=True)
class Reset:
    """What ``reset`` cleared for one service, and what remains."""

    name: str
    total_tools: int | None
    unseen_tools: int | None
    slowdown: bool
    pause_seconds: float
    sessions: int


def status(*, state: State | None = None) -> Status:
    """What every service is doing now. A pause is listed even if no session is running."""
    state = state or State()
    if not state.path.exists():
        return Status()
    with state.transaction() as (conn, now):
        flags = dict(conn.execute("SELECT name, paused FROM pauses"))
        found = [_one(state, conn, now, scope) for scope in _scopes(conn)]
        listed = [s for s in found if s.sessions or s.pause_seconds or s.refusals or s.trial or s.total_tools or s.paused_by_user]
        names = {name for s in listed for name in (s.name, s.service)}
        unused = [
            ServiceStatus(name, name, None, paused_by_user=True, paused_as=name)
            for name, paused in sorted(flags.items()) if paused and name != EVERY_SERVICE and name not in names
        ]
        everything = bool(flags.get(EVERY_SERVICE))
        resumed = tuple(name for name, paused in sorted(flags.items()) if everything and not paused)
        return Status(tuple(sorted(listed + unused, key=lambda s: (s.name, s.domain or ""))), everything, resumed)


def _scopes(conn) -> list[Scope]:
    return [
        Scope(*row) for row in conn.execute(
            "SELECT service, domain FROM limits UNION SELECT service, domain FROM services"
            " UNION SELECT service, domain FROM sharing UNION SELECT service, domain FROM budgets"
        )
    ]


def _one(state: State, conn, now: float, scope: Scope) -> ServiceStatus:
    key = (scope.service, scope.domain)
    rows = conn.execute(
        "SELECT s.tool, s.tool_version, s.pid, l.label FROM limits l JOIN sessions s ON s.id = l.session"
        " WHERE l.service = ? AND l.domain = ? ORDER BY s.started", key,
    ).fetchall()
    labels = sorted({row[3] for row in rows})
    name = labels[0] if labels else scope.service
    paused_as = state.paused_by(conn, scope.service, name)
    shared, service = turns.sharing(conn, now, scope), turns.read_service(conn, scope)
    pause = max(0.0, service.pause_until - now)
    faster = None
    if service.refusals and service.trial_until is None and service.quiet_since is not None:
        faster = max(0.0, service.quiet_since + (service.quiet_needed or turns.QUIET_SECONDS) - now)
    first = conn.execute("SELECT first_until FROM budgets WHERE service = ? AND domain = ?", key).fetchone()
    profile = PROFILES.get(scope.service)
    notices = ()
    if service.refusals:
        code = "RN22" if service.refusals > turns.SLOWEST_STEP and pause else "RN21"
        notices = (Answer(code, name.upper(), wait_seconds=pause, refusals=service.refusals, share=service.share,
                          account_or_network=profile.counted_per if profile else "account"),)
    return ServiceStatus(
        name, scope.service, scope.domain,
        tuple(Session(tool + (f"/{version}" if version else ""), pid) for tool, version, pid, _label in rows),
        share=service.share, refusals=service.refusals, pause_seconds=pause, pause_reason=service.pause_reason if pause else None,
        last_refusal_seconds=None if service.last_burst is None else now - service.last_burst, faster_in_seconds=faster,
        trial=service.trial_until is not None, first_reply_seconds=max(0.0, ((first and first[0]) or 0.0) - now),
        total_tools=shared.total if shared.set_by else None, unseen_tools=shared.unseen if shared.set_by else None,
        disagreement=shared.disagreement, paused_by_user=paused_as is not None, paused_as=paused_as, notices=notices,
    )


def pause(name: str = EVERY_SERVICE, *, service: str | None = None, state: State | None = None) -> bool:
    """Stop new calls to one service, or to all, in every script that uses Sagegrass. Returns whether anything changed.

    ``name``: a service, or a tool's own label for one; then give the ``service`` behind it too.
    """
    return _set_paused(True, name, service, state)


def resume(name: str = EVERY_SERVICE, *, service: str | None = None, state: State | None = None) -> bool:
    """Lift a pause made by hand. A service's own pause, the slowdown and the usual spacing still apply."""
    return _set_paused(False, name, service, state)


def _set_paused(paused: bool, name: str, service: str | None, state: State | None) -> bool:
    state = state or State()
    with state.transaction() as (conn, now):
        return state.set_paused(conn, now, paused, name, service=service)


def reset(name: str | None = None, *, state: State | None = None) -> list[Reset]:
    """Clear the sharing setting and the slowdown, for one service (by its name or label) or for all.

    Never clears a pause (the service's or the user's), a trial call that is due, the record of calls or the
    budget. Returns only the services where something was cleared.
    """
    state, wanted, results = state or State(), (name or "").strip().lower() or None, []
    if not state.path.exists():
        return []
    with state.transaction() as (conn, now):
        for scope in _scopes(conn):
            before = _one(state, conn, now, scope)
            if wanted not in (None, before.name, scope.service):
                continue
            shared, slowdown = turns.reset(conn, scope)
            if shared or slowdown:
                results.append(Reset(before.name, before.total_tools, before.unseen_tools, slowdown, before.pause_seconds, len(before.sessions)))
    return results
