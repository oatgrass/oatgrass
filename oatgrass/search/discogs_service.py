"""Minimal Discogs service for artist name variation lookups."""

from __future__ import annotations

import asyncio
import difflib
import itertools
import math
import time
import urllib.parse
from typing import Optional

import aiohttp

from oatgrass.__version__ import __version__
from oatgrass import logger
from oatgrass.activity import activity
from oatgrass.http_session import once_only_session
from oatgrass.redaction import register_secret
from oatgrass.progress_timing import TICKER_INTERVAL_SECONDS, build_task_timing_phrase
from oatgrass.wait_notice import IN_FLIGHT_NOTICE_GRACE_SECONDS, WaitNotice
from oatgrass.rate_limits import (
    DISCOGS_BASE_URL,
    DISCOGS_MAX_CONCURRENT_REQUESTS,
    show_notices,
    wait_for_turn,
)
from oatgrass.search.resilience import MAX_ATTEMPTS, never_sent


class DiscogsService:
    """Minimal Discogs client for artist ANV lookups."""
    
    def __init__(self, token: str):
        register_secret(token)
        self.token = token
        self.base_url = DISCOGS_BASE_URL
        self.rate_limit = asyncio.Semaphore(DISCOGS_MAX_CONCURRENT_REQUESTS)
        self.headers = {
            "Authorization": f"Discogs token={self.token}",
            "User-Agent": f"Oatgrass/{__version__}",
        }
    
    async def get_identity(self) -> dict:
        """The user this token belongs to. A refusal is raised, not waited out."""
        return await self._make_request("/oauth/identity", retry_refusals=False)

    async def _make_request(self, endpoint: str, *, retry_refusals: bool = True) -> dict:
        """Make a Discogs API request, paced through the shared state (Sagegrass)."""
        timeout = aiohttp.ClientTimeout(total=30)
        for attempt in itertools.count(1):
            async with self.rate_limit:
                with await wait_for_turn(self.base_url, "discogs", self._describe_endpoint(endpoint)) as ticket:
                    try:
                        async with once_only_session(timeout=timeout) as session:
                            async with WaitNotice(
                                self._reply_notice_text(endpoint),
                                grace=IN_FLIGHT_NOTICE_GRACE_SECONDS,
                                interval=TICKER_INTERVAL_SECONDS,
                                on_enter=lambda: activity.begin(f"DISCOGS {self._describe_endpoint(endpoint)}"),
                                on_exit=activity.end,
                            ) as notice, session.get(
                                f"{self.base_url}{endpoint}",
                                headers=self.headers,
                                allow_redirects=False,
                            ) as response:
                                headers = getattr(response, "headers", {})
                                answer = ticket.observe(
                                    status=response.status, retry_after=headers.get("Retry-After"), date=headers.get("Date"),
                                    info={"used": headers.get("X-Discogs-Ratelimit-Used")},
                                )
                                show_notices(answer)
                                if response.status == 429:
                                    notice.stop()
                                    delay = answer.wait_seconds or 0.0
                                    logger.get_logger().api_throttle("DISCOGS", delay)
                                    if attempt >= MAX_ATTEMPTS or not retry_refusals:
                                        response.raise_for_status()
                                    await self._sleep_with_notice(delay, endpoint)
                                    continue

                                if response.status >= 300:
                                    # raise_for_status() lets a redirect pass
                                    raise aiohttp.ClientResponseError(
                                        response.request_info, response.history,
                                        status=response.status, message=response.reason or "", headers=response.headers,
                                    )
                                return await response.json()
                    except aiohttp.ClientConnectionError as exc:
                        if never_sent(exc):
                            ticket.not_sent()
                        raise

    @staticmethod
    def _describe_endpoint(endpoint: str) -> str:
        """The path only ("database/search"), never the query: it holds artist names."""
        return endpoint.split("?", 1)[0].strip("/") or "request"

    def _reply_notice_text(self, endpoint: str):
        what = self._describe_endpoint(endpoint)

        def _render(elapsed: int) -> str:
            return f"[DISCOGS] {what} — waiting for reply, {elapsed}s so far"

        return _render

    async def _sleep_with_notice(self, delay: float, endpoint: str = "") -> None:
        """The 429 back-off sleep, with a visible countdown instead of silence.

        Still a single asyncio.sleep(delay): the countdown runs beside it.
        """

        def _render(elapsed: int) -> str:
            remaining = max(0, math.ceil(delay - elapsed))
            return f"[DISCOGS] rate limited, retrying in {remaining}s"

        async with WaitNotice(
            _render,
            grace=0.0,
            interval=TICKER_INTERVAL_SECONDS,
            immediate=True,
            on_enter=lambda: activity.backoff(f"DISCOGS {self._describe_endpoint(endpoint)}", delay, "rate limited"),
            on_exit=activity.end,
        ):
            await asyncio.sleep(delay)

    async def get_artist_variations(
        self,
        artist: str,
        album: str,
        year: Optional[int] = None
    ) -> list[str]:
        """
        Get artist name variations from Discogs.
        
        Returns list: [canonical_name, real_name, best_anv]
        """
        query_string = urllib.parse.urlencode({'q': artist, 'type': 'artist'})
        result = await self._make_request(f"/database/search?{query_string}")
        
        if not result.get('results'):
            return []
        
        def similarity(name: str) -> float:
            return difflib.SequenceMatcher(None, artist.lower(), name.lower()).ratio()

        # Find best match in top 3 by difflib similarity
        # NOTE: We don't trust Discogs search ranking (as of 2025). Example:
        # Query "Maalem John Doe" returns:
        #   #1: Maâlem James Doe (wrong - honorific match)
        #   #2: Maleem John Doe (correct - but ranked lower)
        # Discogs ranks by character similarity, not semantic meaning.
        # Maalem/Maleem/Maâlem are the same honorific but treated as distinct strings.
        candidates = []
        top_results = result['results'][:3]
        log = logger.get_logger()
        started_at = time.monotonic()
        # Each lookup is its own paced request; without a status line a
        # multi-candidate ANV lookup can look frozen for several seconds
        # between the search hit and the resolved artist name.
        try:
            for idx, search_result in enumerate(top_results, start=1):
                timing_phrase = build_task_timing_phrase(
                    total=len(top_results),
                    completed=idx - 1,
                    started_at=started_at,
                )
                log.status(f"[Artist match {idx} of {len(top_results)}] · {timing_phrase}")

                artist_id = search_result['id']
                artist_data = await self._make_request(f"/artists/{artist_id}")

                canonical = artist_data.get('name', '')
                anvs = artist_data.get('namevariations', [])

                # Check if exact match in canonical or ANVs
                if canonical.lower() == artist.lower() or any(anv.lower() == artist.lower() for anv in anvs):
                    ratio = 1.0
                else:
                    ratio = similarity(canonical)

                candidates.append((ratio, artist_data))
        finally:
            log.clear_status()
        
        # Get best match
        best_artist = max(candidates, key=lambda x: x[0])[1]
        variations = [best_artist.get('name')]
        
        # Add real name if present
        if best_artist.get('realname'):
            variations.append(best_artist['realname'])
        
        # Add best ANV by difflib similarity
        anvs = best_artist.get('namevariations', [])
        filtered = [anv for anv in anvs or [] if anv.isascii() and abs(len(anv) - len(artist)) <= 10]
        if filtered:
            best_anv = max(filtered, key=similarity)
            if similarity(best_anv) >= 0.8:
                variations.append(best_anv)
        
        return variations
