"""Search Discogs for some titles. It needs ``requests``.

DISCOGS_TOKEN=... python discogs_example.py "first title" "second title"
"""

import os
import sys
import time

import requests
import sagegrass

API = "https://api.discogs.com"
session = requests.Session()
# Discogs refuses requests without a User-Agent.
session.headers["User-Agent"] = "my-script/1.0"
session.headers["Authorization"] = "Discogs token=" + os.environ["DISCOGS_TOKEN"]

sagegrass.set_client_id("my-script/1.0")
limiter = sagegrass.Limiter("discogs", API)


# "action" is your own name for this kind of call.
def paced(action, send):
    with limiter.begin(action) as ticket:
        step = ticket.next()
        # Ask until the answer is RD01, which means: send the request now.
        while step.code != "RD01":
            if step.code != "RD03":
                # Discogs has no cost list, so any other instruction is unknown. Stop.
                raise SystemExit(str(step))
            # RD03: wait, then ask again.
            time.sleep(step.ask_again_seconds)
            step = ticket.next()
        reply = send()
        # Report Discogs's own count as well.
        ticket.observe(status=reply.status_code, retry_after=reply.headers.get("Retry-After"), date=reply.headers.get("Date"),
                       info={"used": reply.headers.get("X-Discogs-Ratelimit-Used")})
    return reply


def search(title):
    # Try a refused call again, each time with a new ticket.
    for _ in range(3):
        reply = paced("search", lambda: session.get(
            API + "/database/search", params={"q": title}, timeout=20, allow_redirects=False, stream=True))
        if reply.status_code != 429:
            break
    if reply.status_code != 200:
        sys.exit(f"Discogs answered HTTP {reply.status_code}.")
    try:
        return reply.json()
    except ValueError:
        sys.exit("The answer from Discogs isn't JSON. Try again later.")


try:
    for title in sys.argv[1:]:
        print(title, len(search(title)["results"]))
except sagegrass.SagegrassError as error:
    # The error says in plain words what to do.
    sys.exit(str(error))
