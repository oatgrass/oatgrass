"""Minimal Gazelle client adapter reusing MAESTRO-style service patterns."""

from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import date
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar
from urllib.parse import urlsplit

import aiohttp

import sagegrass
from oatgrass.config import TrackerConfig
from oatgrass.rate_limits import (
    GAZELLE_MIN_INTERVAL_SECONDS,
    GAZELLE_WAIT_LOG_THRESHOLD_SECONDS,
    CostListUnavailable,
    show_notices,
    wait_for_turn,
)
from oatgrass.activity import activity
from oatgrass.http_session import once_only_session
from oatgrass.ledger import ledger
from oatgrass.preferences import refused_on, save_refusal
from oatgrass.response_cache import CACHEABLE_ACTIONS, cache as response_cache
from oatgrass.progress_timing import TICKER_INTERVAL_SECONDS
from oatgrass.wait_notice import IN_FLIGHT_NOTICE_GRACE_SECONDS as _DEFAULT_GRACE, WaitNotice as _WaitNotice
from oatgrass.redaction import register_secret, without_account_text
from oatgrass.search.resilience import (
    MAX_ATTEMPTS,
    IpBanned,
    KeyRefused,
    NotAnApiAnswer,
    TrackerHTTPError,
    can_try_later,
    moved_error,
    never_sent,
    says_ip_banned,
    unreachable_error,
)
from oatgrass.tracker_auth import build_tracker_auth_header
from oatgrass import logger, network_wait
from oatgrass.__version__ import __version__

DEFAULT_USER_AGENT = f"Oatgrass/{__version__}"
COST_LIST_ACTION = "endpoint"  # OPS's own name for the request
_T = TypeVar("_T")

# A reply that takes longer than this gets a "waiting for reply, Ns so far" line;
# faster ones stay quiet so quick requests do not flicker.
IN_FLIGHT_NOTICE_GRACE_SECONDS = _DEFAULT_GRACE
NOTICE_INTERVAL_SECONDS = TICKER_INTERVAL_SECONDS


def _is_failure(payload: object) -> bool:
    """Gazelle's own form of a failed answer."""
    return isinstance(payload, dict) and payload.get("status") == "failure"


def _says_key_refused(payload: object) -> bool:
    return _is_failure(payload) and "invalid token" in str(payload.get("error") or "").lower()


def _goes_to_login(response) -> bool:
    """A redirect to the login page: how some trackers answer a missing or bad key."""
    return response.status in range(300, 400) and "login" in response.headers.get("Location", "")


def describe_request(params: Dict[str, Any]) -> str:
    """Short, key-free description of a Gazelle call, e.g. "collage 12646 (page 2)".

    The API key travels in a header, never in params, so nothing secret is shown.
    """
    parts = [str(params.get("action") or "request")]
    if params.get("id") is not None:
        parts.append(str(params["id"]))
    page = params.get("page")
    if isinstance(page, int) and page > 1:
        parts.append(f"(page {page})")
    offset = params.get("offset")
    if isinstance(offset, int) and offset > 0:
        parts.append(f"(offset {offset})")
    return " ".join(parts)



# (server, key) pairs a tracker has refused in this process, each with its HTTP 401 answer if it gave one.
# They are never sent again: several bad keys in a row can get the user's address blocked.
_refused_keys: dict[tuple[str, str], TrackerHTTPError | None] = {}


def forget_refusal(tracker: TrackerConfig) -> None:
    """The user says that the key is fixed: it may be sent again."""
    _refused_keys.pop((tracker.url.rstrip("/"), tracker.api_key), None)


class GazelleServiceAdapter:
    """Simple Gazelle API adapter for browsed searches."""

    def __init__(
        self,
        tracker: TrackerConfig,
        # Working calls finish within 20 seconds. If we give up earlier, the tracker may still charge the call.
        timeout: int = 20,
        max_concurrency: int = 3,
        min_interval_seconds: float = GAZELLE_MIN_INTERVAL_SECONDS,
    ):
        if not tracker.api_key:
            raise ValueError(f"{tracker.name.upper()} has no api_key in your config file.")

        register_secret(tracker.api_key)
        self.tracker = tracker
        self.timeout = timeout
        self.base_url = tracker.url.rstrip("/")
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._session: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()

    async def search(
        self,
        searchstr: Optional[str] = None,
        artist: Optional[str] = None,
        album: Optional[str] = None,
        groupname: Optional[str] = None,
        artistname: Optional[str] = None,
        year: Optional[int | str] = None,
        release_type: Optional[int] = None,
        media: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Search using ajax.php?action=browse."""
        params: Dict[str, Any] = {"action": "browse"}
        
        if searchstr:
            params["searchstr"] = searchstr
        if artist or artistname:
            params["artistname"] = artist or artistname
        if album or groupname:
            params["groupname"] = album or groupname
        if year is not None:
            params["year"] = str(year)
        if release_type:
            params["releasetype"] = release_type
        if media:
            params["media"] = media

        return await self._request(params)
    
    async def get_group(self, group_id: int) -> Dict[str, Any]:
        """Get torrent group details using torrents.php?action=torrentgroup."""
        params = {"action": "torrentgroup", "id": group_id}
        return await self._request(params)

    async def get_collage(self, collage_id: int, page: int = 1, *, show_only_groups: bool = False) -> Dict[str, Any]:
        """Get collage details using ajax.php?action=collage.

        show_only_groups sends RED's documented ``showonlygroups`` flag, which
        omits torrent details. Only pass it where the server documents it.
        """
        params: Dict[str, Any] = {"action": "collage", "id": collage_id, "page": page}
        if show_only_groups:
            params["showonlygroups"] = 1
        return await self._request(params)

    async def get_artist(self, artist: int | str, *, main_releases_only: bool = True) -> Dict[str, Any]:
        """Get an artist page using ajax.php?action=artist, by ID (int) or by name (str).

        main_releases_only sends ``artistreleases=1`` (documented by RED and
        OPS): only groups where this artist is a main artist, leaving out guest
        spots, remixes and compilations.
        """
        params: Dict[str, Any] = {"action": "artist"}
        params["artistname" if isinstance(artist, str) else "id"] = artist
        if main_releases_only:
            params["artistreleases"] = 1
        return await self._request(params)

    async def get_index(self) -> Dict[str, Any]:
        """Get index payload for current authenticated user."""
        return await self._request({"action": "index"})

    async def get_user_torrents(
        self,
        *,
        list_type: str,
        user_id: int,
        limit: int,
        offset: int,
    ) -> Dict[str, Any]:
        """Get paginated user_torrents payload."""
        params = {
            "action": "user_torrents",
            "type": list_type,
            "id": user_id,
            "limit": limit,
            "offset": offset,
        }
        return await self._request(params)

    async def get_torrent(self, torrent_id: int) -> Dict[str, Any]:
        """Get torrent details using ajax.php?action=torrent."""
        params = {"action": "torrent", "id": torrent_id}
        return await self._request(params)

    async def _request(self, params: Dict[str, Any]) -> Dict[str, Any]:
        action = _action_name(params)
        # A stored answer costs no call, no pacing and no budget.
        context = response_cache.context_for(self.tracker.api_key)
        cached = response_cache.get(self.base_url, params, context)
        if cached is not None:
            payload, age = cached
            ledger.record_cache(self.tracker.name, action, hit=True)
            logger.get_logger().debug(
                f"{self.tracker.name.upper()} cache hit: action={action} age={_fmt_age(age)} (no API call made)"
            )
            return payload
        sent: list[float] = []
        status, data, elapsed_ms = await self._request_with_retries(
            params,
            lambda response: response.json(),
            on_send=lambda: sent.append(response_cache.now()),
        )
        if isinstance(data, dict) and data.get("error"):  # quoted wherever the failure is told
            data["error"] = without_account_text(str(data["error"]))
        logger.get_logger().api_response(status, data, elapsed_ms)
        self._stop_if_ip_banned(data)
        if _says_key_refused(data):  # with HTTP 200
            self._save_refusal()
            self._refuse_key()
        if action in CACHEABLE_ACTIONS and response_cache.enabled:
            ledger.record_cache(self.tracker.name, action, hit=False)
        response_cache.put(self.base_url, params, data, context, asked=sent[-1] if sent else None)
        return data

    def _stop_if_ip_banned(self, answer: object) -> None:
        if says_ip_banned(answer):
            self._refuse_key(IpBanned(self.tracker.name))

    def _refuse_key(self, answer: TrackerHTTPError | IpBanned | None = None) -> None:
        _refused_keys[self.base_url, self.tracker.api_key] = answer
        self._check_key_not_refused()

    def _save_refusal(self, response=None, text: str | None = None) -> None:
        """Remember it after a restart too, if the answer is surely about the key. ``text`` None: its body never came."""
        if response is not None:
            reply, host = _json_or_none(text or ""), urlsplit(response.headers.get("Location", "")).netloc
            own_login = _goes_to_login(response) and host in ("", urlsplit(self.base_url).netloc)
            bare_401 = response.status == 401 and (_is_failure(reply) or (text is not None and not text.strip()))
            if not (own_login or bare_401 or _says_key_refused(reply)):
                return
        _refused_keys.setdefault((self.base_url, self.tracker.api_key), None)  # first: saving or printing can fail
        name = self.tracker.name.upper()
        if not save_refusal(self.tracker, date.today().isoformat()):
            logger.warning(
                f"{name} refused your API key, and Oatgrass could not save that. Correct the key before you start Oatgrass again: "
                "it would be sent again, and a tracker may ban your IP address after several bad keys."
            )

    def _check_key_not_refused(self) -> None:
        """Raises KeyRefused after a refusal. Its cause is the 401 answer, which may be a web page that proves nothing."""
        key = (self.base_url, self.tracker.api_key)
        name = self.tracker.name.upper()
        if isinstance(_refused_keys.get(key), IpBanned):
            raise IpBanned(self.tracker.name)
        if (day := refused_on(self.tracker)) is not None:
            _refused_keys.setdefault(key, None)  # this session's key stays blocked when another session confirms a new one
            raise KeyRefused(
                f"{name} refused your API key on {day}. Sending to {name} is disabled until you confirm that you've fixed the key: "
                "correct it in your config file, then verify your API keys."
            ) from _refused_keys.get(key)
        if key in _refused_keys:
            raise KeyRefused(
                f"{name} did not accept your API key. Check the api_key for {name} in your config file, then start Oatgrass again."
            ) from _refused_keys[key]

    def _http_error(self, response, body: str, action: str | None) -> TrackerHTTPError:
        return TrackerHTTPError(
            response,
            body,
            tracker=self.tracker.name,
            action=action,
            api_key=self.tracker.api_key,
            log_page=logger.get_logger().file_only,
        )

    async def _request_with_retries(
        self,
        params: Dict[str, Any],
        parser: Callable[[aiohttp.ClientResponse], Awaitable[_T]],
        on_send: Callable[[], None] = lambda: None,
    ) -> tuple[int, _T, float]:
        url = f"{self.base_url}/ajax.php"
        activity_label = f"{self.tracker.name.upper()} {describe_request(params)}"
        logger.get_logger().api_request("GET", url, params)
        max_retries = MAX_ATTEMPTS
        self._check_key_not_refused()
        request_start = time.time()

        async with self._semaphore:
            session = await self._ensure_session()
            network = network_wait.current()  # None: this job doesn't wait for a lost network
            attempt = -1
            while True:
                attempt += 1
                try:
                    with await self._enforce_interval(params) as ticket:
                        try:
                            # Another call may have found out while this one waited
                            self._check_key_not_refused()
                        except KeyRefused:
                            ticket.not_sent()
                            raise
                        on_send()
                        async with self._reply_notice(
                            params, attempt, max_retries
                        ) as notice, _reported_if_never_sent(ticket, session.get(url, params=params, allow_redirects=False)) as response:
                            if network is not None:
                                network.reached(self.base_url)
                            if response.status >= 300:
                                delay = await self._handle_error_reply(params, response, ticket, attempt, max_retries, notice)
                                await self._back_off(delay, attempt, max_retries, f"HTTP {response.status}", activity_label)
                                continue
                            try:
                                data = await parser(response)
                            except (aiohttp.ContentTypeError, json.JSONDecodeError) as exc:
                                self._report(ticket, response)
                                text = await response.text(errors="replace")
                                self._stop_if_ip_banned(_json_or_none(text) or text)
                                if _says_key_refused(_json_or_none(text)):  # labelled as something else
                                    self._save_refusal()
                                    self._refuse_key()
                                raise NotAnApiAnswer(self.tracker.name) from exc
                            except BaseException:
                                # The status is known: it was not refused
                                self._report(ticket, response)
                                raise
                            self._report(ticket, response, data)
                            ledger.record_call(self.tracker.name, _action_name(params), ticket.cost)
                            elapsed_ms = (time.time() - request_start) * 1000
                            return response.status, data, elapsed_ms
                except CostListUnavailable as exc:
                    # Another ticket may get it. After several bad answers Sagegrass stops asking, and says so at once.
                    if attempt >= max_retries - 1 or getattr(exc.__cause__, "answer", None) is None:
                        raise
                    await self._back_off(_retry_delay(attempt), attempt, max_retries, "no list of call costs", activity_label)
                except (asyncio.TimeoutError, aiohttp.ClientConnectionError, aiohttp.ServerTimeoutError) as exc:
                    last_attempt = attempt >= max_retries - 1
                    unknown_host = isinstance(exc, aiohttp.ClientConnectorDNSError)
                    waiting = network is not None and network.is_waiting(self.base_url)
                    lost = network is not None and await network.is_lost(self.base_url, exc, last_attempt=last_attempt)
                    if not (waiting and lost):  # counted once per outage, not once per check
                        ledger.record_failure(
                            self.tracker.name,
                            _action_name(params),
                            "timeout" if isinstance(exc, asyncio.TimeoutError) else "connection problem",
                        )
                    if unknown_host and not lost:
                        raise unreachable_error(self.tracker.name, self.base_url) from exc
                    logger.get_logger().debug(
                        f"{self.tracker.name.upper()} attempt {attempt + 1}/{max_retries} "
                        f"failed: {type(exc).__name__}: {exc or '(no message)'}"
                    )
                    if lost:
                        await network.wait(self.tracker.name.upper(), self.base_url)
                        attempt = -1  # the same request, with all its attempts
                        continue
                    if last_attempt and network is not None and never_sent(exc):
                        raise unreachable_error(self.tracker.name, self.base_url, found=True) from exc
                    if not last_attempt:
                        reason = self._failure_reason(exc)
                        await self._back_off(_retry_delay(attempt), attempt, max_retries, reason, activity_label)
                    else:
                        logger.get_logger().api_failed(self.tracker.name.upper(), max_retries)
                        raise logger.mark_reported(exc)

    async def _handle_error_reply(self, params, response, ticket, attempt: int, max_retries: int, notice) -> float:
        """An answer of HTTP 300 or more: seconds to wait before the next attempt, or raises if there is none."""
        name, action = self.tracker.name.upper(), _action_name(params)
        # Both before the body, which may never come. Recorded even on the last attempt, so that
        # the next call (or another session) waits too.
        pause = self._report(ticket, response)
        if response.status == 401 or _goes_to_login(response):
            # The error below says so; no later call sends it
            _refused_keys[self.base_url, self.tracker.api_key] = None
        refused = response.status == 429
        try:
            text = await response.text()
        except (asyncio.TimeoutError, aiohttp.ClientError, UnicodeDecodeError):
            if response.status >= 500:
                raise
            text = None  # the status says enough
        body, text = text, text or ""
        reply = _json_or_none(text)
        if says_ip_banned(reply or text):
            ledger.record_failure(self.tracker.name, action, "IP address banned")
            self._stop_if_ip_banned(reply or text)
        self._save_refusal(response, body)
        if response.status != 401 and (_goes_to_login(response) or _says_key_refused(reply)):
            ledger.record_failure(self.tracker.name, action, "API key refused")
            self._refuse_key()
        if (moved := moved_error(self.tracker.name, self.base_url, response)) is not None:
            ledger.record_failure(self.tracker.name, action, f"HTTP {response.status}")
            raise moved
        exc = self._http_error(response, text, action)
        if response.status == 401:
            _refused_keys[self.base_url, self.tracker.api_key] = exc
        ledger.record_failure(self.tracker.name, action, "rate limit (429)" if refused else f"HTTP {response.status}")
        delay: float = _retry_delay(attempt)
        if refused:
            delay = math.ceil(max(pause, self._report(ticket, response, reply)))
            logger.get_logger().api_throttle(name, delay)
        final = attempt >= max_retries - 1 or not can_try_later(response.status)
        logger.get_logger().debug(
            f"{name} attempt {attempt + 1}/{max_retries} failed{' for good' if final else ''}: "
            f"HTTP {response.status}; {exc.message}"
        )
        if final:
            raise exc
        notice.stop()
        return delay

    def _report(self, ticket: sagegrass.Ticket, response, payload: object = None) -> float:
        """Tell Sagegrass how the call ended. Returns the seconds to wait if it was refused, else 0."""
        info = payload.get("info") if isinstance(payload, dict) else None
        headers = getattr(response, "headers", {})
        answer = ticket.observe(status=response.status, retry_after=headers.get("Retry-After"), info=info, date=headers.get("Date"))
        show_notices(answer)
        if ticket.cost is not None and payload is not None:
            logger.get_logger().debug(
                f"{self.tracker.name.upper()} budget: action={ticket.action} cost={ticket.cost} "
                f"balance_after={'unknown' if answer.balance is None else answer.balance}"
            )
        return answer.wait_seconds or 0.0

    def _reply_notice(self, params: Dict[str, Any], attempt: int, max_attempts: int) -> _WaitNotice:
        """The "waiting for reply" line, shown while a request is with the tracker."""
        name = self.tracker.name.upper()
        what = describe_request(params)
        suffix = f" (attempt {attempt + 1}/{max_attempts})" if attempt > 0 else ""

        def _render(elapsed: int) -> str:
            return f"[{name}] {what} — waiting for reply, {elapsed}s so far{suffix}"

        return _WaitNotice(
            _render,
            grace=IN_FLIGHT_NOTICE_GRACE_SECONDS,
            interval=NOTICE_INTERVAL_SECONDS,
            on_enter=lambda: activity.begin(f"{name} {what}"),
            on_exit=activity.end,
        )

    def _failure_reason(self, exc: BaseException) -> str:
        if isinstance(exc, asyncio.TimeoutError):
            return f"no reply within {self.timeout}s"
        return "could not connect"

    async def _back_off(self, delay: float, attempt: int, max_retries: int, reason: str, activity_label: str) -> None:
        """Say why the request is sent again, and wait until then."""
        logger.get_logger().api_retry(self.tracker.name.upper(), attempt + 1, max_retries, delay, reason=reason)
        await self._sleep_with_notice(delay, attempt + 1, max_retries, reason, activity_label)

    async def _sleep_with_notice(
        self, delay: float, failed_attempt: int, max_attempts: int, reason: str, activity_label: str = ""
    ) -> None:
        """The retry back-off sleep, with a visible countdown instead of silence.

        Still a single asyncio.sleep(delay): the countdown runs beside it.
        """
        name = self.tracker.name.upper()

        def _render(elapsed: int) -> str:
            remaining = max(0, math.ceil(delay - elapsed))
            return f"[{name}] {reason}; trying again in {remaining}s (attempt {failed_attempt + 1} of {max_attempts})"

        async with _WaitNotice(
            _render,
            grace=0.0,
            interval=NOTICE_INTERVAL_SECONDS,
            immediate=True,
            on_enter=lambda: activity.backoff(activity_label or name, delay, reason),
            on_exit=activity.end,
        ):
            await asyncio.sleep(delay)

    async def _get_cost_list(self) -> tuple[object, dict[str, Any]]:
        """GET ajax.php?action=endpoint, once, when Sagegrass says so. Returns what ``Ticket.costs()`` takes."""
        url, params = f"{self.base_url}/ajax.php", {"action": COST_LIST_ACTION}
        self._check_key_not_refused()
        logger.get_logger().api_request("GET", url, params)
        session = await self._ensure_session()
        async with self._reply_notice(params, 0, 1), session.get(url, params=params, allow_redirects=False) as response:
            status = response.status
            # A refusal is reported without waiting for its body, which may never come.
            try:
                body = "" if status == 429 else await response.text()
            except (asyncio.TimeoutError, aiohttp.ClientError, UnicodeDecodeError):
                body = None
            text = body or ""
            payload = _json_or_none(text)
            key_refused = status == 401 or _goes_to_login(response) or _says_key_refused(payload)
            headers = getattr(response, "headers", {})
        if status >= 300:
            ledger.record_failure(self.tracker.name, COST_LIST_ACTION, f"HTTP {status}")
        else:
            ledger.record_call(self.tracker.name, COST_LIST_ACTION, _price_of_the_list(payload))
        self._stop_if_ip_banned(payload or text)
        if key_refused:
            # About this key, not about the list: it must not count against the list, which every session shares.
            self._save_refusal(response, body)
            self._refuse_key(self._http_error(response, text, COST_LIST_ACTION) if status == 401 else None)
        info = payload.get("info") if isinstance(payload, dict) else None
        return payload, {"status": status, "retry_after": headers.get("Retry-After"), "info": info, "date": headers.get("Date")}

    async def _enforce_interval(self, params: Dict[str, Any] | None = None) -> sagegrass.Ticket:
        """Wait until one real attempt may go; returns its ticket."""
        action = _action_name(params or {})
        ticket = await wait_for_turn(
            self.base_url, self.tracker.name, action, get_costs=self._get_cost_list, min_interval=self._min_interval_seconds
        )
        wait = ticket.waited_seconds
        ledger.record_wait(self.tracker.name, action, wait)
        log = logger.get_logger()
        log.api_wait_debug(self.tracker.name.upper(), wait)
        if wait > GAZELLE_WAIT_LOG_THRESHOLD_SECONDS:
            log.api_wait(self.tracker.name.upper(), wait)
        return ticket

    async def _ensure_session(self) -> aiohttp.ClientSession:
        session = self._session
        if session is not None and not session.closed:
            return session

        async with self._session_lock:
            session = self._session
            if session is None or session.closed:
                timeout = aiohttp.ClientTimeout(total=self.timeout)
                self._session = once_only_session(
                    headers=self._get_headers(),
                    timeout=timeout,
                )
            return self._session

    def _get_headers(self) -> Dict[str, str]:
        auth = build_tracker_auth_header(self.tracker.name, self.tracker.api_key)
        return {"Authorization": auth, "User-Agent": DEFAULT_USER_AGENT}

    async def close(self) -> None:
        """Close any open connections."""
        async with self._session_lock:
            session = self._session
            self._session = None
        if session is not None and not session.closed:
            await session.close()


class _reported_if_never_sent:
    """Enter a request; if it never got a connection, say so on its ticket, so that nothing is paused for it."""

    def __init__(self, ticket: sagegrass.Ticket, request) -> None:
        self._ticket, self._request = ticket, request

    async def __aenter__(self):
        try:
            return await self._request.__aenter__()
        except Exception as exc:
            if never_sent(exc):
                self._ticket.not_sent()
            raise

    async def __aexit__(self, *exc):
        return await self._request.__aexit__(*exc)


def _retry_delay(attempt: int) -> int:
    """Starts at 8s, not 2s: gentler on a struggling tracker."""
    return 2 ** (attempt + 3)


def _json_or_none(text: str) -> object:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _price_of_the_list(payload: object) -> int | None:
    rows = payload.get("response") if isinstance(payload, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("endpoint") == COST_LIST_ACTION and isinstance(row.get("cost"), int):
            return row["cost"]
    return None


def _fmt_age(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    return f"{seconds / 3600:.1f}h"


def _action_name(params: Dict[str, Any]) -> str | None:
    action = params.get("action")
    return action.strip().lower() if isinstance(action, str) else None
