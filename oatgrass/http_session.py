"""aiohttp sessions that send each request once.

aiohttp repeats a GET by itself when the server drops the connection without an answer, even on a new
connection. Pacing would count one call where the server sees two.
Redirects are requests too: pass ``allow_redirects=False`` with every request.
"""

from __future__ import annotations

from typing import Any

import aiohttp


async def _count_connection(_session, context, _params) -> None:
    """Each time a request is sent, it first opens a connection. The second time, it is being repeated."""
    context.connections = getattr(context, "connections", 0) + 1
    if context.connections > 1:
        raise aiohttp.ServerDisconnectedError("the connection was lost before a reply came")


def once_only_session(**options: Any) -> aiohttp.ClientSession:
    """A ``ClientSession`` that never repeats a request. A lost reply raises, and the caller decides."""
    trace = aiohttp.TraceConfig()
    trace.on_connection_create_start.append(_count_connection)
    # A connection of its own for each request, so that one the server closed while idle is never tried.
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True), trace_configs=[trace], **options)
