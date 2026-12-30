"""What Sagegrass says: one Answer per code, its wording, and the errors that carry one.

The letter after R says what to do. RA: fine. RN: tell the user, if you like. RD: do this next.
RT: try later. RX: stop. Codes and field names never change; the wording may. Decide by the code
and the fields, never by the text.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class Answer:
    """One code and its facts. A field is None where it doesn't apply or isn't known."""

    code: str
    service: str = ""
    # The expected wait, for display. None if only the user can end it
    wait_seconds: float | None = None
    ask_again_seconds: float | None = None  # RD03: how long to sleep before asking again
    reason: str | None = None
    reason_text: str | None = None
    balance: int | None = None
    capacity: int | None = None  # units in a whole window, or the most seen so far
    window_seconds: float | None = None  # how long a window lasts, once a reply has shown it
    cost: int | None = None
    sessions: int | None = None  # how many sessions use this service now, this one included
    share: Fraction | None = None  # of Sagegrass's usual pace, such as 1/2
    refusals: int | None = None
    outside_calls: int | None = None
    total_tools: int | None = None  # the sharing setting (--slow, --unseen) in force
    unseen_tools: int | None = None
    max_wait: float | None = None
    cause: str | None = None
    calls: int | None = None
    account_or_network: str = "account"
    notices: tuple["Answer", ...] = ()  # RN and RA21, worth telling the user once

    @property
    def text(self) -> str:
        return _TEXTS[self.code](self)

    def __str__(self) -> str:
        return f"{self.code}: {self.text}"


def _seconds(value: float | None) -> str:
    whole = max(0, math.ceil(value or 0))
    return f"{whole} second{'' if whole == 1 else 's'}"


def _pace(share: Fraction | None) -> str:
    return "its usual pace" if share is None or share == 1 else f"{share} of its usual pace"


def _over_a_day(a: Answer) -> str:
    """No real budget or refusal needs that long, so somebody should know."""
    if (a.wait_seconds or 0) <= 86_400:
        return ""
    return f" WARNING: That is more than a day, so {a.service} may have sent a wrong figure. Contact {a.service}'s staff."


def _rd03(a: Answer) -> str:
    again = f"Ask again in {a.ask_again_seconds or 0:.3g} seconds."
    if a.reason == "manual":
        return f"You paused {a.service}. {again}"
    return f"{a.service} may need {_seconds(a.wait_seconds)}. {again}{_over_a_day(a)}"


def _rt21(a: Answer) -> str:
    text = f"{a.service} refused the call. Wait at least {_seconds(a.wait_seconds)}."
    if a.reason == "not_shared":
        text += (
            " The shared file could not be written, so other scripts don't know about this yet. Sagegrass tries again at this script's "
            "next step, and when the script ends."
        )
    return text


def _rx62(a: Answer) -> str:
    calls, results = ("1 call", "the result") if a.calls == 1 else (f"{a.calls} calls", "the results")
    if a.reason == "no_result_yet":
        return (
            f"This script did not report {results} of {calls} within 60 seconds. Sagegrass won't allow another call from this "
            "script until it receives a report. Ask the developer to set a timeout shorter than 60 seconds and report every result."
        )
    return (
        f"This script made {calls} to {a.service} without reporting {results}. "
        "Ask the developer to report each reply with ticket.observe() or ticket.costs(), "
        "or call ticket.no_reply() if no status arrived."
    )


_TEXTS = {
    "RA00": lambda a: f"{a.service} did not refuse the call for its rate.",
    "RA21": lambda a: f"Sagegrass is speeding up {a.service} calls to {_pace(a.share)}.",
    "RD01": lambda a: f"Send your {a.service} call now.",
    "RD02": lambda a: f"Get {a.service}'s cost list now.",
    "RD03": _rd03,
    "RN21": lambda a: f"{a.service} refused a call. Sagegrass is slowing to {_pace(a.share)}. "
                      f"Another tool may be using your {a.account_or_network}.",
    "RN22": lambda a: f"{a.service} is still refusing calls. Sagegrass has paused it for {_seconds(a.wait_seconds)}. "
                      f"Check for another tool using your {a.account_or_network}.",
    "RN31": lambda a: f"{a.service} counted {a.outside_calls} more call{'' if a.outside_calls == 1 else 's'} than Sagegrass "
                      f"recorded. Another tool may be using your {a.account_or_network}.",
    "RN41": lambda a: f"Two runs gave different sharing settings for {a.service}. Sagegrass is using the more cautious one: "
                      f"{a.unseen_tools} of {a.total_tools} tools don't use Sagegrass.",
    "RT11": lambda a: f"{a.service} needs {_seconds(a.wait_seconds)}, and this script allows {_seconds(a.max_wait)} in all. "
                      f"The call was not sent.{_over_a_day(a)}",
    "RT12": lambda a: f"""You paused {a.service}. To allow calls again, run python -c "import sagegrass; {a.reason_text}". """
                      f"The call was not sent, because this script waits at most {_seconds(a.max_wait)}.",
    "RT21": _rt21,
    "RT51": lambda a: f"Sagegrass could not get {a.service}'s cost list, so the call was not sent: {a.cause}.",
    "RX51": lambda a: f"Sagegrass will not send this {a.service} call: {a.reason_text}.",
    "RX52": lambda a: f"{a.service} did not accept this script's login when it asked for the cost list ({a.cause}), so the call was "
                      "not sent. Check the API key and the address.",
    "RX61": lambda a: f"Sagegrass cannot use its shared file safely: {a.reason_text}. Nothing will be sent until that is fixed. "
                      "If the file is damaged: stop all scripts that use Sagegrass, delete it, wait a minute, and start them again.",
    "RX62": _rx62,
}
CODES = tuple(_TEXTS)


class SagegrassError(RuntimeError):
    """Sagegrass won't let a call go. Its text starts with the code; ``answer`` has the facts."""

    def __init__(self, answer: Answer) -> None:
        super().__init__(str(answer))
        self.answer = answer
        self.code = answer.code


class TryLater(SagegrassError):
    """RT: the call was not sent. It may work later."""


class Stop(SagegrassError):
    """RX: don't repeat the call until something is fixed."""


def error(answer: Answer) -> SagegrassError:
    return (TryLater if answer.code.startswith("RT") else Stop)(answer)


def unusable(reason: str) -> SagegrassError:
    """RX61: the shared file can't be used, so nothing may be sent."""
    return error(Answer("RX61", reason_text=reason))
