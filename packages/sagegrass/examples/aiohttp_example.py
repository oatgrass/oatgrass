"""Search a tracker for some titles with asyncio and four workers. It needs ``aiohttp``.

TRACKER_KEY=... python aiohttp_example.py "first title" "second title"
"""

import asyncio
import os
import sys

import aiohttp
import sagegrass

# Put your tracker's address here.
API = "https://tracker.example/ajax.php"
# More workers would not be faster, because Sagegrass spaces the calls.
WORKERS = 4

sagegrass.set_client_id("my-script/1.0")
limiter = sagegrass.Limiter("ops", API)


# A second connection would mean a second request.
async def one_connection(session, context, params):
    if getattr(context, "used", False):
        raise aiohttp.ServerDisconnectedError()
    context.used = True


def new_session():
    # OPS wants "token " before the key. For RED, send the key alone.
    login = "token " + os.environ["TRACKER_KEY"]
    trace = aiohttp.TraceConfig()
    trace.on_connection_create_start.append(one_connection)
    # Leave raise_for_status off. It would hide a refusal.
    return aiohttp.ClientSession(
        headers={"Authorization": login},
        timeout=aiohttp.ClientTimeout(total=20),
        connector=aiohttp.TCPConnector(force_close=True),
        trace_configs=[trace],
    )


# What is known before the rest of the reply arrives.
def head(reply):
    return {"status": reply.status, "retry_after": reply.headers.get("Retry-After"), "date": reply.headers.get("Date")}


# The parsed JSON, or None if the reply is something else.
async def read(reply):
    try:
        return await reply.json(content_type=None)
    except ValueError:
        return None


async def paced(session, action, **params):
    with limiter.begin(action) as ticket:
        step = ticket.next()
        # Ask until the answer is RD01, which means: send the request now.
        while step.code != "RD01":
            if step.code == "RD02":
                # RD02: get the cost list. A refusal counts at once, because the rest of that reply may never come.
                async with session.get(API, params={"action": "endpoint"}, allow_redirects=False) as reply:
                    step = ticket.costs(await read(reply) if reply.status != 429 else None, **head(reply))
            elif step.code == "RD03":
                # RD03: wait, then ask again.
                await asyncio.sleep(step.ask_again_seconds)
                step = ticket.next()
            else:
                # This script doesn't know the instruction, so it stops.
                raise RuntimeError(str(step))
        async with session.get(API, params={"action": action, **params}, allow_redirects=False) as reply:
            # Report the status at once, because the rest of the reply may never come.
            ticket.observe(**head(reply))
            body = await read(reply)
            ticket.observe(**head(reply), info=body.get("info") if isinstance(body, dict) else None)
    # OPS rejects a key with HTTP 200. Stop at once, because a tracker blocks your address after a few bad logins.
    if reply.status == 401 or isinstance(body, dict) and "invalid token" in str(body.get("error")).lower():
        raise RuntimeError("The tracker rejected the API key. Correct it before you run this script again.")
    return reply.status, body


async def worker(session, titles):
    for title in titles:
        # Try a refused call again, each time with a new ticket.
        for _ in range(3):
            status, body = await paced(session, "browse", searchstr=title)
            if status != 429:
                break
        if status != 200:
            raise RuntimeError(f"The tracker answered HTTP {status}.")
        if body is None:
            raise RuntimeError("The tracker's answer isn't JSON. Check the address.")
        print(title, body["status"])


async def main():
    # The workers share one list.
    titles = iter(sys.argv[1:])
    async with new_session() as session:
        await asyncio.gather(*(worker(session, titles) for _ in range(WORKERS)))


try:
    asyncio.run(main())
except RuntimeError as error:
    # Sagegrass's errors are RuntimeErrors too. They say in plain words what to do.
    sys.exit(str(error))
