"""Central tracker capability and policy definitions.

Pacing rules are not defined here: each tracker points at the Sagegrass
library's profile for it (``sagegrass.profiles``), which holds the rules. The
helpers below only read them, for display and Oatgrass's own decisions.
"""

from __future__ import annotations

from dataclasses import dataclass

import sagegrass
from sagegrass.profiles import Profile


@dataclass(frozen=True)
class TrackerProfile:
    list_types: tuple[str, ...]
    pacing: Profile
    token_auth: bool = False
    group_policy_fields_complete: bool = False
    # Artist names can end in a tag such as "(4)" that other trackers don't have.
    tagged_artist_names: bool = False
    # The tracker searched when none is named. None: ask, unless only one is possible.
    default_target: str | None = None

    @property
    def charged(self) -> bool:
        """True when the tracker charges calls by cost."""
        return self.pacing.charged


_TRACKER_PROFILES: dict[str, TrackerProfile] = {
    "ops": TrackerProfile(
        list_types=("snatched", "uploaded", "seeding", "leeching"),
        pacing=sagegrass.profiles.OPS,
        token_auth=True,
        group_policy_fields_complete=True,
        tagged_artist_names=True,
        default_target="red",
    ),
    "red": TrackerProfile(
        list_types=("seeding", "leeching", "uploaded", "snatched"),
        pacing=sagegrass.profiles.RED,
        token_auth=False,
        # RED torrentgroup often omits trumpable_reasons/logChecksum; policy mode
        # may need action=torrent enrichment until RED API parity changes.
        group_policy_fields_complete=False,
        default_target="ops",
    ),
}


def _normalize_tracker_name(tracker_name: str | None) -> str:
    return (tracker_name or "").strip().lower()


# From the config file's ``like`` settings: a tracker's name or section -> the known tracker it behaves as.
_likes: dict[str, str] = {}


def set_likes(likes: dict[str, str]) -> None:
    """Replace the table of trackers that behave like a known one (config.py calls this on every load)."""
    _likes.clear()
    _likes.update({_normalize_tracker_name(name): _normalize_tracker_name(like) for name, like in likes.items()})


def is_known_tracker(name: str) -> bool:
    return _normalize_tracker_name(name) in _TRACKER_PROFILES


def known_tracker_names() -> list[str]:
    return [name.upper() for name in _TRACKER_PROFILES]


def behaves_as(tracker_name: str | None) -> str:
    """The tracker whose rules apply, lowercase: "ops" for one set to be ``like = "OPS"``, else its own name."""
    name = _normalize_tracker_name(tracker_name)
    return _likes.get(name, name)


def is_tracker_called(wanted: str, *names: str) -> bool:
    """Whether what the user typed is one of a tracker's names (its config key and its name)."""
    return _normalize_tracker_name(wanted) in {_normalize_tracker_name(name) for name in names}


def resolve_tracker_profile(tracker_name: str | None) -> TrackerProfile:
    profile = _TRACKER_PROFILES.get(behaves_as(tracker_name))
    if profile is not None:
        return profile
    supported = ", ".join(name.upper() for name in sorted(_TRACKER_PROFILES))
    raise ValueError(
        f"Unsupported tracker '{tracker_name}'. Supported trackers: {supported}."
    )


def tracker_needs_policy_enrichment(tracker_name: str | None) -> bool:
    """Return True when policy fields are known incomplete on torrentgroup payloads.

    Unknown trackers default to False so callers don't crash in tests with synthetic
    tracker names (for example OPS2).
    """
    profile = _TRACKER_PROFILES.get(behaves_as(tracker_name))
    return profile is not None and not profile.group_policy_fields_complete


def has_tagged_artist_names(tracker_name: str | None) -> bool:
    """True when this tracker's artist names can end in a tag such as "(4)" (unknown trackers: False)."""
    profile = _TRACKER_PROFILES.get(behaves_as(tracker_name))
    return profile is not None and profile.tagged_artist_names


def default_target_of(tracker_name: str | None) -> str | None:
    """The tracker this one is compared with unless another is named, or None."""
    if _normalize_tracker_name(tracker_name) in _likes:
        return None
    profile = _TRACKER_PROFILES.get(behaves_as(tracker_name))
    return None if profile is None else profile.default_target


def charges_by_cost(tracker_name: str | None) -> bool:
    """True when this tracker charges calls by cost. Unknown trackers (synthetic names in tests): False."""
    profile = _TRACKER_PROFILES.get(behaves_as(tracker_name))
    return profile is not None and profile.charged


def resolve_estimated_seconds_per_request(tracker_name: str | None) -> float:
    """Steady seconds per call for one session alone, for display estimates only."""
    return resolve_tracker_profile(tracker_name).pacing.min_interval
