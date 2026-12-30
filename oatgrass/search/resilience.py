"""Shared resilience helpers for transient API failures and payload guards."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TypeVar

import aiohttp
from aiohttp import ClientConnectionError, ClientResponseError, ServerTimeoutError

from oatgrass.redaction import page_text, redact, without_account_text


def can_try_later(status: int) -> bool:
    """Whether an HTTP error may pass: 429 (too fast) and 5xx (server trouble).

    Any other 4xx is a final answer. A 200 is never read as rate limiting,
    whatever its text says.
    """
    return status == 429 or status >= 500



def never_sent(exc: BaseException) -> bool:
    """Whether a request failed before any connection was made, so the server never saw it.

    Any other failure without a status is an unknown outcome: it may have been refused.
    """
    # ConnectionTimeoutError is missing from older aiohttp versions.
    kinds = (aiohttp.ClientConnectorError, getattr(aiohttp, "ConnectionTimeoutError", aiohttp.ClientConnectorError))
    return isinstance(exc, kinds)


_T = TypeVar("_T")

MAX_ATTEMPTS = 3  # for one request to a tracker or to Discogs, the first one included


def expect_dict(value: object, context: str) -> dict:
    if isinstance(value, dict):
        return value
    value_type = type(value).__name__
    raise ValueError(f"{context} has unexpected type '{value_type}'")


def response_payload(payload: object, context: str) -> dict:
    root = expect_dict(payload, f"{context} payload")
    status_value = root.get("status")
    status = status_value.strip().lower() if isinstance(status_value, str) else ""
    # A status other than "success" is an error, whatever it says.
    if status not in ("", "success"):
        error_text = root.get("error")
        raise ValueError(f'{context}: the tracker answered "{redact(str(error_text or "failure"))}"')
    response = root.get("response")
    return {} if response is None else expect_dict(response, f"{context}.response")


def require_list(container: dict, key: str, context: str) -> None:
    """The list may be empty. No list at all means the answer is unusable, not that there is nothing."""
    if not isinstance(container.get(key), list):
        raise ValueError(f"{context}: the tracker's answer has no '{key}' list")


def required_list_of_dicts(container: dict, key: str, context: str) -> list[dict]:
    require_list(container, key, context)
    return [expect_dict(value, f"{context}.{key}[{idx}]") for idx, value in enumerate(container[key])]


def _is_id(value: object) -> bool:
    return str(value or "").isdecimal() and int(str(value)) > 0


def _is_music(category: object) -> bool:
    return str(category or "Music").strip().lower() == "music"


def torrents_known(torrents: object) -> bool:
    """Whether an album's torrents can be compared: there are some, and each has an ID, medium, format and encoding.
    Without that, "the other tracker lacks this" would be a guess."""
    return isinstance(torrents, list) and bool(torrents) and all(
        isinstance(torrent, dict)
        and _is_id(torrent.get("torrentId") or torrent.get("id"))
        and all(str(torrent.get(field) or "").strip() for field in ("media", "format", "encoding"))
        for torrent in torrents
    )


def says_which_album(entry: dict) -> bool:
    """Whether an album to search for has its title and someone credited, in any role: a DJ mix or a film score may have
    no main artist. Without them any album, or none, would seem to match. What isn't music has no artists."""
    group = entry.get("group") or entry
    credits = (group.get("musicInfo") or {}).values()
    credited = any(isinstance(person, dict) and person.get("name") for people in credits for person in people or [])
    return bool(group.get("name") or entry.get("name")) and (credited or not _is_music(group.get("categoryName")))


def _check_id(item: dict, wanted: object, context: str, kind: str) -> None:
    if wanted is not None and str(item.get("id")) != str(wanted):
        raise ValueError(f"{context}: the tracker answered with {kind} {item.get('id') or 'without an ID'}, not {wanted}")


def group_and_torrents(
    payload: object, context: str, group_id: object = None, listed: object = ()
) -> tuple[dict, list[dict]]:
    """An album's details and torrents. Raises if the answer lacks them, or is about another album.

    ``listed``: the torrents that a list or a search shows for the album, or None if it doesn't show them. Unless that
    is empty too, an empty answer proves nothing."""
    response = response_payload(payload, context)
    group = response.get("group")
    if not isinstance(group, dict) or not group:
        raise ValueError(f"{context}: the tracker's answer has no album details")
    _check_id(group, group_id, context, "album")
    torrents = required_list_of_dicts(response, "torrents", context)
    if torrents and _is_music(group.get("categoryName")) and not torrents_known(torrents):
        raise ValueError(f"{context}: the tracker's answer doesn't say what each torrent is")
    if not torrents and (listed or listed is None):
        raise ValueError(f"{context}: the tracker lists the album, but its answer about the album has no torrents")
    return group, torrents


def torrent_and_group(payload: object, context: str, torrent_id: object = None) -> tuple[dict, dict]:
    """A torrent's details, and its album's (which may be empty). Raises if they are missing, or another torrent's."""
    response = response_payload(payload, context)
    torrent, group = response.get("torrent"), response.get("group")
    if not isinstance(torrent, dict) or not torrent:
        raise ValueError(f"{context}: the tracker's answer has no torrent details")
    _check_id(torrent, torrent_id, context, "torrent")
    return torrent, group if isinstance(group, dict) else {}


def music_search_results(payload: object) -> list[dict]:
    """The albums in a browse reply. Other kinds (a video, a book) name their ``category``
    and have no artist or torrent list, so they must never stand in for an album.

    Raises if an album has no ID or no title: it might be the one asked for."""
    response = response_payload(payload, "Browse search")
    rows = required_list_of_dicts(response, "results", "Browse search")
    albums = [row for row in rows if _is_music(row.get("category"))]
    if not all(_is_id(row.get("groupId")) and str(row.get("groupName") or "").strip() for row in albums):
        raise ValueError("Browse search: the tracker's answer lists an album without its ID or title")
    return albums


def check_reply(params: dict, payload: object) -> None:
    """Raises ValueError unless a reply, live or saved, answers its request: the same checks that the searches make."""
    action = str(params.get("action") or "").strip().lower()
    if action == "browse":
        music_search_results(payload)
    elif action == "torrentgroup":
        group_and_torrents(payload, "Group", params.get("id"))
    elif action == "torrent":
        torrent_and_group(payload, "Torrent", params.get("id"))
    elif action == "artist":
        require_list(response_payload(payload, "Artist"), "torrentgroup", "Artist")
    elif action == "collage":
        response = response_payload(payload, "Collage")
        if not isinstance(response.get("artists"), list):  # a collage of artists has no albums
            require_list(response, "torrentgroups", "Collage")


MAX_LOGGED_ERROR_PAGE = 500


class TrackerHTTPError(ClientResponseError):
    """An HTTP error reply from a tracker, worded for people wherever it is printed.

    A JSON reply shows the tracker's own message, quoted. Anything else (an HTML
    error page, say) goes to the run's log file only, as one line of JSON with its
    title and visible text (``page_text``);
    ``log_page`` writes that line and returns the file's path, or None without one.
    """

    def __init__(self, response, body: str, *, tracker: str, action: str, api_key: str, log_page: Callable[[str], object]):
        now = datetime.now().astimezone()
        name = tracker.upper()
        self.is_json = False
        self.is_empty = not body.strip()
        error = None
        try:
            reply = json.loads(body)
            self.is_json = True
            error = reply.get("error")
        except (ValueError, AttributeError):
            pass
        where = ""
        if isinstance(error, str) and error.strip():
            message = f'"{without_account_text(" ".join(error.split()))}"'
            self.brief = f"{name}: {message} (HTTP {response.status})"
            if response.request_info is not None:
                where = f"\n        {response.request_info.real_url}"
        elif not body.strip():
            message = "empty reply"
            self.brief = f"{name}: HTTP {response.status}"
        else:
            is_html = body.lstrip().lower().startswith(("<!doctype html", "<html"))
            message = f"received an error page{' in HTML' if is_html else ''}"
            self.brief = f"{name}: {message} (HTTP {response.status}) at {now:%H:%M:%S}"
            page = page_text(body.replace(api_key, "[api key]"))[:MAX_LOGGED_ERROR_PAGE]
            path = log_page(json.dumps({
                "time": now.isoformat(timespec="seconds"),
                "tracker": name,
                "action": action,
                "status": response.status,
                "body": page,
            }))
            where = f". The page is in {path}." if path else ""
        self.full = self.brief + where
        super().__init__(
            response.request_info, response.history,
            status=response.status, message=message, headers=response.headers,
        )

    def __str__(self) -> str:
        return self.full


def describe_exception(exc: Exception) -> str:
    """One line for a retry warning: a tracker error without its URL or log file,
    else `str(exc)`, else the class name (a bare asyncio.TimeoutError is "")."""
    return getattr(exc, "brief", "") or str(exc) or type(exc).__name__


class KeyRefused(ValueError):
    """The tracker does not accept the API key. Never retried: some trackers block an
    address after a few bad keys."""


class IpBanned(KeyRefused):
    """The tracker has banned this computer's IP address. Like a refused key, it ends all calls to that tracker."""

    def __init__(self, service_name: str) -> None:
        name = service_name.upper()
        super().__init__(
            f"{name}: {name} says that your IP address is banned, so Oatgrass stopped calling it. "
            f"Your API key may be fine. Contact {name}'s staff. If you use a VPN or a proxy, the ban may be on its address."
        )


_IP_BANNED = re.compile(r"\bip\b.{0,60}?\b(?:banned|blocked)\b|\b(?:banned|blocked)\b.{0,20}?\bip\b", re.IGNORECASE | re.DOTALL)


def says_ip_banned(answer: object) -> bool:
    """Whether a failed answer (parsed JSON, or the text of a page) says so. Gazelle's code has two forms: HTTP 200 with
    ``"error": "your ip address has been banned"``, and a web page with HTTP 403. Other trackers may word it differently.
    A successful answer never counts: an album may be called that."""
    if isinstance(answer, dict):
        if str(answer.get("status")).strip().lower() == "success":
            return False
        answer = " ".join(str(answer.get(field)) for field in ("status", "error", "message", "detail"))
    return isinstance(answer, str) and bool(_IP_BANNED.search(re.sub(r"<[^>]*>", " ", answer)))


class NotAnApiAnswer(ValueError):
    """HTTP 200 with a web page in place of JSON."""

    def __init__(self, service_name: str) -> None:
        name = service_name.upper()
        super().__init__(
            f"{name}: the answer isn't JSON, so the url for {name} in your config file is probably wrong. "
            "If other calls work, the site may have shown a web page, such as a security check."
        )


class ServerUnreachable(ConnectionError):
    """The server's name does not resolve: a wrong URL, not a passing fault.

    Never retried. The message names the tracker and host and says what to check.
    """


def unreachable_error(service_name: str, base_url: str, *, found: bool = False) -> ServerUnreachable:
    """``found``: the name resolves, but nothing accepts the connection."""
    from urllib.parse import urlparse

    host = urlparse(base_url).hostname or base_url
    name = service_name.upper()
    if found:
        return ServerUnreachable(
            f"{name}: can't connect to {host}. Check your network, and the url for {name} in your config file."
        )
    return ServerUnreachable(
        f"{name}: can't find the server {host}. Check the url for {name} in your config file."
    )


def moved_error(service_name: str, base_url: str, response) -> ServerUnreachable | None:
    """The error for a redirect to another address (http to https, say), else None."""
    from urllib.parse import urljoin, urlsplit

    location = getattr(response, "headers", {}).get("Location", "")
    if response.status not in range(300, 400) or not location:
        return None
    old, new = urlsplit(base_url), urlsplit(urljoin(base_url + "/", location))
    if (old.scheme, old.netloc.lower()) == (new.scheme, new.netloc.lower()):
        return None
    name = service_name.upper()
    return ServerUnreachable(
        f"{name}: the server sends us on to {new.scheme}://{new.hostname}. Check the url for {name} in your config file."
    )


def run_ending_reason(exc: BaseException) -> str | None:
    """Why no later album could do better, or None when the failure may concern only this one.

    A 403 is not here: it may be about one item, not the key.
    """
    if isinstance(exc, (KeyRefused, ServerUnreachable)) or getattr(exc, "ends_run", False):
        return str(exc)
    if isinstance(exc, ClientResponseError) and exc.status == 401:
        return f"{describe_exception(exc)}. The API key was refused: check that tracker's api_key in your config file."
    return None


def is_retryable_exception(exc: Exception) -> bool:
    # gazelle_client.py has already retried whatever is worth retrying: every
    # TrackerHTTPError, and any exception it marked reported. Retrying again
    # here only multiplies the attempts (3 x 3) and the waiting.
    if isinstance(exc, (ServerUnreachable, TrackerHTTPError)) or getattr(exc, "_oatgrass_reported", False):
        return False
    return (
        isinstance(exc, (asyncio.TimeoutError, ClientConnectionError, ServerTimeoutError))
        or (isinstance(exc, ClientResponseError) and can_try_later(exc.status))
    )


async def run_with_retries(
    operation: Callable[[], Awaitable[_T]],
    *,
    max_attempts: int,
    on_retry: Callable[[int, int, int, Exception], None] | None = None,
) -> _T:
    for attempt in range(1, max_attempts + 1):
        try:
            return await operation()
        except Exception as exc:
            if attempt >= max_attempts or not is_retryable_exception(exc):
                raise
            delay = 2 ** (attempt + 2)  # starts at 8s, not 2s -- gentler on the tracker
            if on_retry is not None:
                on_retry(attempt, max_attempts, delay, exc)
            await asyncio.sleep(delay)
    raise RuntimeError("Unreachable retry exit")
