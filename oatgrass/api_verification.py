"""API key verification service for Oatgrass."""

from __future__ import annotations

import aiohttp
import asyncio
import json
import sys
from rich.prompt import Prompt
from rich.table import Table
from rich.markup import escape
from . import logger
from .config import OatgrassConfig, load_config
from .preferences import refused_on, save_refusal
from .rate_limits import PacingCoordinationUnavailable
from .redaction import redact
from .search.resilience import IpBanned, KeyRefused, NotAnApiAnswer, ServerUnreachable, can_try_later

NO_DETAILS = "no user details found"


def _invalid_key_msg(detail: str) -> str:
    """Generate standardized invalid API key message"""
    return f"Invalid API key - {detail}"


def _wrong_url_result(name: str, why: str = "The answer isn't JSON"):
    """A tracker's address that leads to something else says nothing about the key."""
    return name, None, f"{why}, so the url for {name} is probably wrong."


def _refused_without_answer(name: str, *, page: bool):
    """A block page or a login wall, say: it says nothing about the key either."""
    how = "with a web page, not an API answer" if page else "without an API answer"
    return name, None, f"{name} refused {how}. This doesn't show whether the key is good."


def _http_error_result(name: str, exc: aiohttp.ClientResponseError):
    """A row for an HTTP error. A refusal or server trouble says nothing about the key."""
    if exc.status == 429:
        return name, None, "Too many requests (HTTP 429). Try again later."
    content_type = (exc.headers or {}).get("Content-Type", "")
    if exc.status in (401, 403) and "text/html" in content_type.lower() and not getattr(exc, "is_empty", False):
        return _refused_without_answer(name, page=True)
    if can_try_later(exc.status):
        return name, None, f"The server had a problem (HTTP {exc.status}). Try again later."
    return name, False, _invalid_key_msg(f"{exc.status} {exc.message}")


def _tracker_error_result(name: str, exc: aiohttp.ClientResponseError):
    # An error that isn't JSON comes from something other than the API. 429 and 5xx are
    # server trouble, and a bare 401 says by itself that the key was refused.
    empty = getattr(exc, "is_empty", False)
    if not getattr(exc, "is_json", True) and not can_try_later(exc.status) and not (exc.status == 401 and empty):
        if exc.status in (401, 403):
            return _refused_without_answer(name, page=not empty)
        return _wrong_url_result(name)
    if exc.status == 404:
        return _wrong_url_result(name, "The server has nothing at this address (HTTP 404)")
    return _http_error_result(name, exc)


def _user_result(name: str, user: object):
    if isinstance(user, dict) and "username" in user and "id" in user:
        return name, True, f"Hello {user['username']} (ID: {user['id']})"
    return name, False, _invalid_key_msg(NO_DETAILS)


def _not_checked(name: str, exc: Exception):
    """A row for a service that couldn't be asked (None): the key may be fine."""
    text = str(exc)
    prefix = f"{name.upper()}: "
    if text.startswith(prefix):
        text = text[len(prefix):]
        text = text[:1].upper() + text[1:]
    return name, None, text


async def verify_discogs(api_key: str):
    """Verify a Discogs API key and get its username, through the paced client."""
    from .search.discogs_service import DiscogsService

    try:
        data = await DiscogsService(api_key).get_identity()
    except (aiohttp.ContentTypeError, json.JSONDecodeError):
        return "Discogs", None, "The answer wasn't JSON, so something other than Discogs may have sent it."
    except aiohttp.ClientResponseError as exc:
        return _http_error_result("Discogs", exc)
    return _user_result("Discogs", data)


async def verify_tracker(tracker, name: str):
    """Verify a tracker's API key and get its username.

    Goes through the normal client, so the call is paced (and, on OPS, waits for
    budget: ``index`` costs 20,000 units, a third of a window), a refusal pauses
    every session, and the call is in the run's tally.
    """
    from .search.gazelle_client import GazelleServiceAdapter

    adapter = GazelleServiceAdapter(tracker)
    try:
        data = await adapter.get_index()
    except NotAnApiAnswer:
        return _wrong_url_result(name)
    except aiohttp.ClientResponseError as exc:
        return _tracker_error_result(name, exc)
    except IpBanned:
        return name, None, f"{name} says that your IP address is banned. Your API key may be fine. Contact {name}'s staff."
    except KeyRefused as exc:
        if isinstance(exc.__cause__, aiohttp.ClientResponseError):
            # An earlier call's answer: the same row again
            return _tracker_error_result(name, exc.__cause__)
        return name, False, _invalid_key_msg("the tracker did not accept it")
    except (PacingCoordinationUnavailable, ServerUnreachable) as exc:
        return _not_checked(name, exc)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return name, None, "No answer after 3 attempts"
    except Exception as exc:
        return name, False, f"Unexpected error: {type(exc).__name__}: {exc}"
    finally:
        await adapter.close()
    return _user_result(name, data.get("response") if isinstance(data, dict) else None)


# Service lookup table: key_name -> (verify_function, display_name)
API_SERVICES = {
    'discogs_key': (verify_discogs, 'Discogs'),
}

async def verify_with_retry(verify_func, service_name, *args, max_retries=2):
    """Wrapper to add retry logic with exponential backoff"""
    for attempt in range(max_retries + 1):
        try:
            return await verify_func(*args)
        except aiohttp.ClientConnectorDNSError as e:
            host = getattr(e, "host", None) or "its server"
            return service_name, None, f"Can't find the server {host}. Check your network connection."
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            if attempt == max_retries:
                return service_name, None, f"No answer after {max_retries + 1} attempts"

            # Exponential backoff starting at 8s, not 1s -- gentler on the service
            delay = 2 ** (attempt + 3)
            why = "no reply" if isinstance(e, asyncio.TimeoutError) else "could not connect"
            logger.warning(f"{service_name}: {why}; trying again in {delay}s (attempt {attempt + 2} of {max_retries + 1})")
            await asyncio.sleep(delay)
        except PacingCoordinationUnavailable as e:
            return _not_checked(service_name, e)
        except Exception as e:
            # Catch-all to prevent crashes and surface a helpful message
            return service_name, False, f"Unexpected error: {type(e).__name__}: {e}"


def _why_disabled(config: OatgrassConfig, section: str) -> str | None:
    """None if a tracker may get the key. If it refused one, the user has to say that the key is fixed."""
    from .search.gazelle_client import forget_refusal

    tracker = config.trackers[section]
    if (day := refused_on(tracker)) is None:
        return None
    name = tracker.name.upper()
    not_yet = f"It refused your API key on {day}. Fix the key, then verify again and answer y."
    question = (
        f"{name} refused your API key on {day}. Sending to {name} is disabled until you confirm that you've fixed the key. "
        f"Are you ready to restart talking to {name}? \\[y/N]"
    )
    try:
        if not sys.stdin.isatty() or Prompt.ask(question, default="", show_default=False).strip().lower() not in ("y", "yes"):
            return not_yet
    except EOFError:
        return not_yet
    # The menu still has the old key
    new = load_config(tracker._config_path).trackers.get(section)
    if new is None or not new.api_key:
        return f"There is no API key for {name} in your config file."
    if not save_refusal(tracker, None):
        return "Not sent: Oatgrass could not change preferences.json. Check that file, then verify again."
    tracker.api_key, tracker.url = new.api_key, new.url
    forget_refusal(tracker)
    return None


async def verify_api_keys(config: OatgrassConfig):
    """Verify all configured API keys"""
    logger.log("Checking API keys...", "[INFO] ")
    
    api_keys = config.api_keys 
    
    # Asked before anything is sent
    disabled = {name: why for name, tracker in config.trackers.items() if tracker.api_key and (why := _why_disabled(config, name))}
    tasks = []

    # API service keys
    for key_name, (verify_func, service_name) in API_SERVICES.items():
        api_key = getattr(api_keys, key_name)
        if api_key:
            tasks.append(verify_with_retry(verify_func, service_name, api_key))

    # Gazelle tracker API keys
    for tracker_name, tracker in config.trackers.items():
        if tracker.api_key and tracker_name not in disabled:
            tasks.append(verify_tracker(tracker, tracker_name.upper()))

    unset = [name.upper() for name, tracker in config.trackers.items() if not tracker.api_key]

    # Every check returns a row instead of raising, so one failure never hides another.
    results = await asyncio.gather(*tasks)
    results += [(name.upper(), None, why) for name, why in disabled.items()]

    # Display results
    table = Table(title="API Key Verification Results")
    table.add_column("Service", style="cyan", no_wrap=True)
    table.add_column("Status", style="bold", no_wrap=True)
    table.add_column("Details", style="yellow")
    
    for service, status, details in results:
        status_str = (
            "[green]✓ Valid[/green]" if status
            else "[yellow]? Not checked[/yellow]" if status is None
            else "[red]✗ Invalid[/red]"
        )
        # Clean up and format the details and escape rich markup
        if details:
            details = escape(redact(str(details)).strip()[:300])  # Limit length and escape markup
        table.add_row(service, status_str, details or "")
    for name in unset:
        table.add_row(name, "[dim]– Not set[/dim]", "No api_key in your config file")

    config_file = getattr(config, "config_path", None) or "config.toml"
    if not results and not unset:
        table.add_row("–", "[yellow]Nothing to check[/yellow]", f"Add API keys to {config_file}, then verify again")

    logger.get_logger().console.print(table)

    # The table above is screen-only (Rich renders it as one multi-cell
    # object, not a plain log line) -- without this, a --verify run's
    # actual results never reached the run log file at all. One plain
    # line per result gives the log a durable record without changing
    # the screen table.
    # File only: on screen the table already says it.
    log = logger.get_logger()
    for service, status, details in results:
        summary = f"{service}: {'Valid' if status else 'Not checked' if status is None else 'Invalid'}"
        if details:
            summary += f" - {details}"
        log.file_only(f"[INFO] {summary}")
    for name in unset:
        log.file_only(f"[INFO] {name}: Not set")
    if not results:
        logger.warning(f"No API keys to check. Add them to {config_file}, then verify again.")

    # Return True if all verifications passed
    if results:
        return all(status for _, status, _ in results)
    return False  # No keys configured
