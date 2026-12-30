"""Search a tracker for some titles, with the recipe from the guide. It needs ``requests``.

TRACKER_KEY=... python requests_example.py "first title" "second title"
"""

import os
import sys

import requests

# Put your tracker's address here.
API = "https://tracker.example/ajax.php"
session = requests.Session()
# OPS wants "token " before the key. For RED, send the key alone.
session.headers["Authorization"] = "token " + os.environ["TRACKER_KEY"]

# ---------------------------------------------------------------- the recipe, as in the guide
import time
import sagegrass

# This name is shown to the user when several scripts share a limit.
sagegrass.set_client_id("my-script/1.0")
limiter = sagegrass.Limiter("ops", API)

# Only OPS needs this. RED never asks for a cost list.
def get_costs():
    return session.get(API, params={"action": "endpoint"}, timeout=20, allow_redirects=False, stream=True)

# What is known before the rest of the reply arrives.
def head(reply):
    return {"status": reply.status_code, "retry_after": reply.headers.get("Retry-After"), "date": reply.headers.get("Date")}

# The parsed JSON, or None if the reply is something else.
def read(reply):
    try:
        return reply.json()
    except ValueError:
        return None

def paced(limiter, action, send):
    with limiter.begin(action) as ticket:
        step = ticket.next()
        # Ask until the answer is RD01, which means: send the request now.
        while step.code != "RD01":
            if step.code == "RD02":
                # RD02: get the cost list. A refusal counts at once, because the rest of that reply may never come.
                reply = get_costs()
                step = ticket.costs(read(reply) if reply.status_code != 429 else None, **head(reply))
            elif step.code == "RD03":
                # RD03: wait, then ask again.
                time.sleep(step.ask_again_seconds)
                step = ticket.next()
            else:
                # This script doesn't know the instruction, so it stops.
                raise SystemExit(str(step))
        reply = send()
        # Report the status at once, because the rest of the reply may never come.
        ticket.observe(**head(reply))
        body = read(reply)
        ticket.observe(**head(reply), info=body.get("info") if isinstance(body, dict) else None)
    # OPS rejects a key with HTTP 200. Stop at once, because a tracker blocks your address after a few bad logins.
    if reply.status_code == 401 or isinstance(body, dict) and "invalid token" in str(body.get("error")).lower():
        raise SystemExit("The tracker rejected the API key. Correct it before you run this script again.")
    return reply

# ---------------------------------------------------------------- the script itself

def search(title):
    # Try a refused call again, each time with a new ticket.
    for _ in range(3):
        reply = paced(limiter, "browse", lambda: session.get(
            API, params={"action": "browse", "searchstr": title}, timeout=20, allow_redirects=False, stream=True))
        if reply.status_code != 429:
            break
    if reply.status_code != 200:
        sys.exit(f"The tracker answered HTTP {reply.status_code}.")
    body = read(reply)
    if body is None:
        sys.exit("The tracker's answer isn't JSON. Check the address.")
    return body

try:
    for title in sys.argv[1:]:
        print(title, search(title)["status"])
except sagegrass.SagegrassError as error:
    # The error says in plain words what to do.
    sys.exit(str(error))
