"""The limits Sagegrass keeps to for each service (``sagegrass-protocol-v1-definition.md``, "Known services").

They come from what each service publishes, kept well inside it, so that one tool that doesn't
use Sagegrass doesn't push the total over. A script may go slower, never faster.
"""

from __future__ import annotations

from dataclasses import dataclass

from .state import Limits


@dataclass(frozen=True)
class Rule:
    """At most ``requests`` calls in any ``seconds``-long window."""

    requests: int
    seconds: float


@dataclass(frozen=True)
class Profile:
    name: str
    min_interval: float  # seconds between any two calls
    default_rule: Rule
    charged: bool = False  # calls cost units; the script is asked for the cost list
    # The entry that prices the request for the list. Only looked up, never sent
    cost_list_entry: str = "endpoint"
    # After refusals. For services whose replies carry no count to work from
    slows_down: bool = False
    counted_per: str = "account"  # or "network": what the service counts calls by
    version: str = "1"

    @property
    def limits(self) -> Limits:
        return Limits(
            self.min_interval, self.default_rule.requests, self.default_rule.seconds, charged=self.charged,
            slows_down=self.slows_down, profile_version=self.version,
        )


# RED's API documentation: 10 requests per 10 s with an API key, counted per user.
# The spacing keeps Sagegrass at half of that. The normal login (5 per 10 s) isn't covered.
RED = Profile("red", 2.0, Rule(10, 10.0), slows_down=True)

# OPS charges calls by cost, and its replies show what is left. The request window applies even when units remain.
# OPS's API document also asks for at most five requests in ten seconds. If calls were exactly 2 s apart, a sixth
# could still fall inside the ten seconds, so they are 2.05 s apart, however many calls the budget would pay for.
OPS = Profile("ops", 2.05, Rule(5, 10.0), charged=True)

# Discogs: 60 a minute with a token, 25 without, counted per IP.
DISCOGS = Profile("discogs", 2.4, Rule(25, 60.0), counted_per="network")

PROFILES: dict[str, Profile] = {p.name: p for p in (RED, OPS, DISCOGS)}


def get_profile(name: str | Profile) -> Profile:
    """The built-in profile for a service name, or the profile given."""
    if isinstance(name, Profile):
        return name
    key = (name or "").strip().lower()
    try:
        return PROFILES[key]
    except KeyError:
        known = ", ".join(sorted(PROFILES))
        raise ValueError(f"No Sagegrass profile for {name!r}. Known services: {known}.") from None
