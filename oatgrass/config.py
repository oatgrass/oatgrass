"""Simplified configuration model for Oatgrass."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlsplit
from pydantic import BaseModel, Field, PrivateAttr, ValidationError
import sys

from oatgrass import logger
from oatgrass.tracker_profile import is_known_tracker, known_tracker_names, set_likes

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


class APIKeysConfig(BaseModel):
    discogs_key: str = ""


class AdvancedConfig(BaseModel):
    """Optional expert overrides. Everything defaults to the safe behaviour."""

    # Minimum seconds between API calls on a server that publishes a cost budget
    # (unset or lower = 2.05, the lowest allowed). Servers without a budget
    # are unaffected. See rate_limits.py.
    budget_min_interval_seconds: Optional[float] = None


class TrackerConfig(BaseModel):
    name: str
    url: str
    api_key: str = ""
    # "OPS" for a test server that behaves like OPS. Such a tracker is used only when named.
    like: Optional[str] = None
    _config_path: Optional[Path] = PrivateAttr(default=None)

    @property
    def label(self) -> str:
        """For menus: "TEST, like OPS (http://...)"."""
        return f"{self.name.upper()}{f', like {self.like.upper()}' if self.like else ''} ({self.url})"


class OatgrassConfig(BaseModel):
    api_keys: APIKeysConfig = Field(default_factory=APIKeysConfig)
    trackers: Dict[str, TrackerConfig] = Field(default_factory=dict)
    advanced: AdvancedConfig = Field(default_factory=AdvancedConfig)
    config_path: Optional[Path] = None


def resolve_config_path(args_config: Optional[str]) -> Path:
    """The config.toml to use; oatgrass and forage share it.

    ``--config`` first (a file, or a folder holding config.toml), then
    ./config.toml, then the one at the root of a source checkout (not found
    that way after a pip install, which copies the package elsewhere).
    """
    if args_config:
        p = Path(args_config).expanduser()
        if p.is_dir():
            p = p / "config.toml"
        return p

    cwd_candidate = Path.cwd() / "config.toml"
    if cwd_candidate.exists():
        return cwd_candidate

    repo_root = Path(__file__).resolve().parent.parent
    root_candidate = repo_root / "config.toml"
    if root_candidate.exists() and (
        (repo_root / ".git").exists() or (repo_root / "pyproject.toml").exists()
    ):
        return root_candidate
    return cwd_candidate


def _names_a_server(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return bool(parts.hostname) and parts.port != 0
    except ValueError:  # a port that isn't a number, or is too high
        return False


def _is_handled(section: str, data: dict) -> bool:
    """Whether Oatgrass uses a tracker section: RED, OPS, or a test server that is like OPS. The rest are ignored."""
    if "like" in data:
        return str(data["like"]).strip().lower() == "ops"
    return is_known_tracker(str(data.get("name", section)).strip())


def load_config(config_path: Path) -> OatgrassConfig:
    """Load configuration from TOML file"""
    
    if not config_path.exists():
        logger.error(f"Configuration file not found: {config_path}")
        logger.info("Copy config.toml.default to config.toml and add your API keys.")
        logger.info("If your config.toml is in another folder, give its location with -c PATH.")
        sys.exit(1)
    
    try:
        # "utf-8-sig": older Windows editors save UTF-8 with a byte order mark.
        config_data = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))

        # Create config instance
        def _section(name: str, model, data):
            try:
                return model(**(data or {}))
            except ValidationError as exc:
                raise _ConfigProblem(_describe_validation(name, exc)) from None
            except TypeError:
                raise _ConfigProblem(f"[{name}] should be a table of settings.") from None

        trackers = {}
        likes: dict[str, str] = {}
        for name, tracker_data in (config_data.get("trackers") or {}).items():
            if isinstance(tracker_data, dict) and not _is_handled(name, tracker_data):
                continue
            if isinstance(tracker_data, dict) and "like" in tracker_data:
                tracker_data = {"name": name.upper(), **tracker_data}
            tracker = _section(f"trackers.{name}", TrackerConfig, tracker_data)
            if tracker.like is not None:
                known = known_tracker_names()
                if is_known_tracker(name) or is_known_tracker(tracker.name):
                    raise _ConfigProblem(
                        f"[trackers.{name}] has like, so it needs a section and a name of its own, not {', '.join(known)}."
                    )
                likes[name] = likes[tracker.name] = tracker.like
            if not tracker.url.startswith(("http://", "https://")):
                raise _ConfigProblem(
                    f"[trackers.{name}] url must start with https:// (it is \"{tracker.url}\")."
                )
            if not _names_a_server(tracker.url):
                raise _ConfigProblem(f"[trackers.{name}] url has no valid server name or port (it is \"{tracker.url}\").")
            tracker._config_path = config_path
            trackers[name] = tracker
        set_likes(likes)
        return OatgrassConfig(
            api_keys=_section("api_keys", APIKeysConfig, config_data.get("api_keys")),
            trackers=trackers,
            advanced=_section("advanced", AdvancedConfig, config_data.get("advanced")),
            config_path=config_path
        )

    except tomllib.TOMLDecodeError as e:
        # The parser's message gives the line and column, never a value.
        logger.error(f"{config_path} is not valid TOML: {e}")
        sys.exit(1)
    except _ConfigProblem as e:
        logger.error(f"{config_path}: {e}")
        sys.exit(1)
    except Exception as e:
        # Never echo the exception text: it can quote the file's values, keys included.
        logger.error(f"Could not read {config_path} ({type(e).__name__}).")
        sys.exit(1)


class _ConfigProblem(ValueError):
    """A config mistake, worded for the user, quoting no setting values."""


def _describe_validation(section: str, exc: "ValidationError") -> str:
    """Pydantic's errors without their ``input_value`` (which would print keys)."""
    parts = []
    for err in exc.errors():
        field = ".".join(str(x) for x in err.get("loc", ()))
        if err.get("type") == "missing":
            parts.append(f"[{section}] needs {field}.")
        else:
            parts.append(f"[{section}] {field}: {err.get('msg', 'not valid')}.")
    return " ".join(parts) or f"[{section}] is not valid."
