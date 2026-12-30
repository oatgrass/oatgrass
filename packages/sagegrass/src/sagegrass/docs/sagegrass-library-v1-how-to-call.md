# Sagegrass for Gazelle music trackers

Sagegrass is a Python library for people who write scripts that call the API on Gazelle, the system that
runs on several music trackers. It helps your scripts stay within each tracker's rate limit.
If you also use the Discogs API, Sagegrass tracks its limit separately.

A tracker's rate limit covers your whole account, not each script. Two scripts can each stay within the
limit and still exceed it together. Sagegrass solves this by sharing one count among all your Sagegrass
scripts (the scripts that use this library). It supports RED, OPS and Discogs.

With Sagegrass, each script asks when it can send a request, sends it when it gets permission, and reports
the result afterwards. By default, all Sagegrass scripts running under the same operating system account on
one computer share a record of recent requests. If the tracker asks one script to wait, the others wait
before calling that tracker too.

On OPS, a new (2026) system gives your account a budget as well as a limit on the number of calls. Each call
costs a number of units, and some calls cost more than others, so waiting a fixed time between requests can
still leave you over budget. Before your script sends a request, Sagegrass checks its cost and reserves that many units.

## What changes in your script?

You keep your HTTP client, your API key and the code that handles the reply. You wrap each API call
in a function that asks Sagegrass for permission, waits if necessary and reports the reply.
Sagegrass makes no network requests. It uses a small SQLite file in your temporary folder and
requires no background service or external Python packages.

Each script you want to coordinate needs to use Sagegrass. If you also use a browser userscript
or run scripts on another computer, you can [leave room for those tools](#allow-for-other-tools).

The [example below](#set-up-the-limiter) adapts an existing script that uses `requests`.
You can [try it offline](#check-your-script-offline) without an API key. If you use a coding
assistant, give it this whole guide with the [sample prompt](#using-a-coding-assistant).

## Installation

Sagegrass needs Python 3.10 or newer. To install it, run

```bash
pip install sagegrass
```

**Which versions to rely on.** Specify `sagegrass>=1.0,<2` in your requirements. You don't have to
update all your scripts at once, because every 1.x release can share a file with every other. All 1.x releases
follow Sagegrass protocol v1, the rules for who may send a request and when. A later 1.x release may refine
those rules. Until all your running scripts have it, they all keep to the oldest version of the rules among them.
A change that older releases can't safely work with would become 2.0, with a file of its own.

## Add Sagegrass to a script that uses requests

The example below searches a tracker for the word `rush`. You will add a helper called `paced()`
and change the line that sends the search request. If your script already has one function that
sends every API request, you can make the change there.

For a complete script, see the examples for
[requests](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/examples/requests_example.py),
[aiohttp](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/examples/aiohttp_example.py)
and [Discogs](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/examples/discogs_example.py).
They also come in the `examples` directory of the source archive on PyPI.

### Set up the limiter

A `Limiter` coordinates requests to one service. Each time you call `paced()`, the helper opens
a **ticket** for one attempt to send your request. The ticket tells the helper what to do next.

Sagegrass answers with short codes, such as `RD01`, to make them easy for your script to detect. Each answer
also has a message in plain English, which is for people to read, and we may reword it at any time. A code
never changes its meaning. If we need a new meaning, we'll add a new code. The example uses three codes.

- **RD01** means your script can send the request now.
- **RD02** means Sagegrass needs the OPS cost list first. The helper fetches the cost list and gives it to the ticket.
- **RD03** tells your script how long to wait before asking again.

Copy the setup and functions below into your script. The example assumes you already have a `requests.Session`
called `session` with your API key in its headers, and a variable `API` containing the full request URL,
such as `"https://tracker.example/ajax.php"`. If your script calls `requests.get()` directly, create the
session first: `session = requests.Session()`, then `session.headers["Authorization"] = ...` with the value you send now.

- Replace `"my-script/1.0"` with your script's name and version. Call `set_client_id()` once per process.
- Give `Limiter` the same `API` that your requests use. With the address of another domain, your script would get
  a separate count without any warning.
- Use `"ops"` for OPS or `"red"` for RED with an API key. Only OPS needs `get_costs()`.
  If your script calls several services, create a separate `Limiter` for each, under its own name, and pass
  the matching one to `paced()` in each request.

```python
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
```

### Change each request

Pass the limiter as the first argument to `paced()`, and the request's `action` as the second. The third is
a function that sends the request. The `lambda` delays the call to `session.get()` until Sagegrass gives permission.
Replace the original line with the line under `# after`.

```python
# before
reply = session.get(API, params={"action": "browse", "searchstr": "rush"}, timeout=20)
# after
reply = paced(limiter, "browse", lambda: session.get(API, params={"action": "browse", "searchstr": "rush"}, timeout=20, allow_redirects=False, stream=True))
```

`paced()` returns the response. Check its status as usual. With `stream=True`, your script can tell Sagegrass
about an HTTP 429 as soon as the headers arrive, even if the connection drops before the body arrives.
The second call to `observe()` adds the OPS budget figures to the same request.

If the tracker rejects your API key, `paced()` ends the script. Keep that check, and don't try the key again:
OPS answers a wrong key with HTTP 200 and `"error": "invalid token"`, so the status alone doesn't show it, and
the fifth bad login can block your IP address.

You can remove sleeps that served only to space requests. These are the usual minimum intervals across
all Sagegrass scripts. Other limits and pauses can extend the wait.

| RED | OPS | Discogs |
| --- | --- | --- |
| 2 s | At least 2.05 s. Both the budget and the limit of 5 calls in 10 s apply. | 2.4 s |

## Check your script offline

This test prints each request that the example would send. It uses a simulated tracker and a separate
SQLite file, so you can run it while other Sagegrass scripts are active.

Start a new Python file with the block below. It supplies both `session` and `API`. Keep this block
first because the limiter reads `SAGEGRASS_PATH` when you create it.

```python
import os, tempfile
# Set this before you create the Limiter.
os.environ["SAGEGRASS_PATH"] = os.path.join(tempfile.mkdtemp(), "test.sqlite3")

class Reply:
    status_code, headers = 200, {}
    def __init__(self, body): self.body = body
    def json(self): return self.body

class PretendTracker:
    def get(self, url, params=None, **options):
        print("sent:", params["action"])
        costs = [{"endpoint": "endpoint", "cost": 1000}, {"endpoint": "browse", "cost": 10000}]
        body = {"status": "success", "response": costs if params["action"] == "endpoint" else {}}
        body["info"] = {"balance": 40000, "ttl": 60, "total": 1}
        return Reply(body)

session, API = PretendTracker(), "https://tracker.example/ajax.php"
```

Next, paste the [limiter setup](#set-up-the-limiter), including the functions. Keep the example address.
Copy only the line under `# after` from [Change each request](#change-each-request) and run that line three
times in the same script.

- With `"ops"`, the script prints `sent: endpoint` once, then `sent: browse` three times.
- With `"red"`, the script prints only the three `sent: browse` lines.

The lines should appear about two seconds apart. If you see RX62, check that every request has a report.
Keep the test path out of your real script so it can share the usual file.

## Using a coding assistant

Give the assistant this guide and a copy of your script with any credentials removed.
This guide and the protocol are also in the installed package. To find them, run
`python -c "import sagegrass; print(sagegrass.__path__[0])"` and open the `docs` folder there.
You can use the following prompt.

> Add Sagegrass to this script. First identify every place it sends an API request, including retries.
> Keep the existing HTTP client, authentication and response handling. Follow the request rules in
> this guide for each service. Check that the HTTP client cannot silently repeat a request.
> Test with simulated replies and a separate `SAGEGRASS_PATH`. Do not contact a live service.
> Show me the changes and explain how you verified that each request had permission.

## Rules for every request

Use these rules to check your integration, especially if you write your own version of `paced()`.

### Before sending

1. Create a new ticket for each request, including each retry. Use `with limiter.begin(action) as ticket:`
   so that Sagegrass can account for exceptions and interruptions.
2. Follow the `code` and fields returned by `next()` or `costs()`. The wording of `text` can change.
   **RD01** allows you to send the original request once, immediately. **RD02** allows you to send only
   the cost-list request. **RD03** tells you to sleep for `ask_again_seconds` and then call `next()` again.
3. If `begin()`, `next()` or `costs()` raises an error, stop. Do not send the original request. A cost-list request may already have gone out.
4. Disable automatic retries and redirects, including for the cost list. Each extra request would bypass
   Sagegrass. Use `allow_redirects=False` with `requests` and `aiohttp`. Check for a retry policy in any
   custom `requests.adapters.HTTPAdapter`. For `aiohttp`, use the [session below](#asyncio-and-threads).
   With `urllib`, use an opener that disables redirects.
5. Set a timeout shorter than 60 seconds and report the result promptly.
   For trackers, 20 to 30 seconds is a good choice. Working calls finish within 20 seconds,
   and if you give up earlier the tracker may still charge the call. After 60 seconds without
   a report, Sagegrass treats the request as lost and pauses the service for at least one window plus one second.

### When the reply arrives

For the original request, call `ticket.observe()` with the HTTP status, `Retry-After` and `Date` as soon
as you have the headers. Call it again with the same headers and the top-level `info` object when available.
For the OPS cost list, call `ticket.costs()` instead. Your script chooses and sends the request for
`action=endpoint`. Pass the parsed JSON of the reply, also when it reports an error, or `None` if there is none.

Report the status before calling `raise_for_status()`. Leave `raise_for_status=True` off in `aiohttp`.
With `urllib`, catch `urllib.error.HTTPError as error` and use `error.status`, `error.headers.get("Retry-After")`
and `error.headers.get("Date")` to report the response.

If an exception leaves the `with` block while a permitted request still has no report, the ticket reports
`no_reply()`, and the service pauses for all scripts, usually for a minute on OPS. If you know that no connection was made,
call `not_sent()` before the exception leaves the block. Otherwise a list of titles takes a minute for each title
while the tracker is down.

With `requests`, a failed connection and a connection that broke after sending can raise the same `ConnectionError`.
This block tells them apart. In `paced()`, use the `try` in place of `reply = send()`, and once more
around `reply = get_costs()`.

```python
import requests
from urllib3.exceptions import NewConnectionError

def never_sent(error):
    reason = getattr(error.args[0], "reason", None) if error.args else None
    return isinstance(error, requests.ConnectTimeout) or isinstance(reason, NewConnectionError)

try:
    reply = send()
except requests.ConnectionError as error:
    if never_sent(error):
        ticket.not_sent()
    raise
```

### When a request fails

**HTTP 429** means the service refused the call because of its rate. If you want to retry, open a new ticket.
Sagegrass accounts for the pause, so you do not need an extra sleep. For a 503 or another error, allow a few
seconds before retrying with a new ticket. Check for 3xx replies explicitly because `raise_for_status()`
doesn't flag redirects.

A script that skips individual failed searches should still stop at a `sagegrass.SagegrassError`
and show its message. Most of these errors affect the whole service or script, so the next title
would fail too. RX51 means that Sagegrass won't send one particular `action`, such as `browse`. That action
fails for every title, though other actions may still work.

```python
import sys

for title in titles:
    try:
        check(title)
    except sagegrass.SagegrassError as error:
        # Stop and show the message. No later title would do better.
        sys.exit(str(error))
    except Exception as error:
        print("skipped", title, error)
```

### Show progress during a wait

A service can pause for minutes after a refusal. A manual pause lasts until someone resumes the service, although
restarting the computer may also end it.
The ticket's [wait limit](#tickets) still applies. To explain a long wait, insert this block immediately
before `time.sleep()` in the RD03 branch, at the same indentation as the sleep. Also add
`print(" " * 79, end="\r")` directly before `reply = send()`, so that no old text stays on the line.

```python
# Each notice is given once. Most often there is none.
for notice in step.notices:
    print(notice.text)
if (step.wait_seconds or 0) > 10 or step.reason == "manual":
    # Stay on one line, because this comes every 2 seconds. The spaces cover what stood there before.
    print(step.text.ljust(79), end="\r")
```

`wait_seconds` estimates the total wait for display. `ask_again_seconds` tells the script when to ask again.
The estimate can change. On OPS the first one can be a whole minute, even if the wait turns out to be a few seconds. To show every notice, also check `notices` on the other answers, including those
from `observe()`.

## Asyncio and threads

In an asyncio script, use a regular `with` block for the ticket. Await the HTTP operations and replace
`time.sleep(...)` with `await asyncio.sleep(...)`. Leave out `stream=True`, which `aiohttp` doesn't have: it
always returns as soon as the headers arrive. In `aiohttp`, the status is `reply.status`, not
`reply.status_code`. Read the body with `await reply.json(content_type=None)`. Without that argument, a web page
in place of JSON raises an error that `read()` doesn't catch. Each ticket step normally takes a few milliseconds,
but SQLite can wait up to 30 seconds for a lock. If that would block the event loop for too long,
run the steps in a worker thread, for example with `await asyncio.to_thread(ticket.next)`.

`aiohttp` can retry a GET automatically if the connection drops before the reply arrives. This session
raises an error on a second connection attempt. Create it inside your async function after importing
`aiohttp`. Set a timeout and close the session when you finish, as in the
[complete asyncio example](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/examples/aiohttp_example.py).

```python
# A second connection would mean a second request.
async def one_connection(session, context, params):
    if getattr(context, "used", False):
        raise aiohttp.ServerDisconnectedError()
    context.used = True

trace = aiohttp.TraceConfig()
trace.on_connection_create_start.append(one_connection)
session = aiohttp.ClientSession(trace_configs=[trace], connector=aiohttp.TCPConnector(force_close=True))
```

For a long list, use a few workers that draw items from the same list. Workers can share the limiter,
but each request needs its own ticket. Hundreds of waiting tickets use processor time without increasing
the allowed request rate. Sagegrass shares turns among processes, not requests, so a process with a
long list gets no more turns than a process with a short one. Splitting one list over ten processes would
take turns away from your other scripts.

## Discogs

Discogs has no `action` parameter. Choose a name for each kind of request, such as `"search"`, and use
that name in `begin()`. Discogs reports usage in a response header and needs no cost list.
Create its limiter once, under a name of its own. If it replaced your tracker's `limiter`, your tracker calls
would be counted as Discogs calls, and nothing would limit them properly. Make a copy of `paced()` for Discogs,
without the RD02 branch, and use the second statement below in place of both calls to `observe()`.

```python
discogs_limiter = sagegrass.Limiter("discogs", "https://api.discogs.com")
# If the reply has no such header, None is fine.
ticket.observe(status=reply.status_code, retry_after=reply.headers.get("Retry-After"), date=reply.headers.get("Date"),
               info={"used": reply.headers.get("X-Discogs-Ratelimit-Used")})
```

The `used` value helps Sagegrass detect other tools. Discogs counts calls by network address, so a script
on another machine can use part of the same allowance.

## Allow for other tools

A browser userscript or a script on another computer may use the same account without sharing your
Sagegrass file. If all your tools share the file, skip this section.

Offer `--slow T` if your script accepts command-line options. **T is the total number of tools sharing
the account, including this one.** Pass T as `slow`. If you know how many tools run outside Sagegrass,
pass that number as `unseen` (`--unseen N`). Choose one of these two examples.

```python
# 3 tools, and the other 2 don't use Sagegrass.
limiter = sagegrass.Limiter("ops", API, slow=3)
# 8 tools, 3 of which don't use Sagegrass.
limiter = sagegrass.Limiter("ops", API, slow=8, unseen=3)
```

- With `slow=3`, all Sagegrass scripts together use one third of the allowance. Sagegrass leaves the
  remaining two thirds available to the two other tools.
- With `slow=8, unseen=3`, Sagegrass leaves three eighths for the three outside tools.

You can give either number alone. With only `slow`, Sagegrass assumes that all other tools are outside the
shared count. With only `unseen`, it assumes that yours is the only Sagegrass script, so the total is
`unseen + 1`. `slow=1` changes nothing.

A setting applies to all Sagegrass scripts for that service and domain, even those that gave none. It lasts
until a minute after the last one exits, or about half an hour if that one was killed. The latest setting wins,
even if it is less cautious. Only if two scripts give different settings less than five seconds apart does the
more cautious one apply.

On OPS, one expensive request can cost more than Sagegrass's entire share. Sagegrass may still allow it at the
start of a budget window (the period that one budget covers) if the balance covers it, and at most every other
window. The request then uses units that were left for the other tools, so OPS may refuse it or one of theirs.

## Limits of sharing

- **RED login.** Use an API key. RED allows only half as many calls with a browser cookie.
- **Two accounts on one tracker.** Sagegrass shares a count across keys because it cannot tell which
  account a key belongs to. On OPS this usually keeps both accounts within budget, but a balance from
  one account can be mistaken for the other's.
- **Separate files.** Other users, computers, containers and services with a private `/tmp` can have
  separate counts. Containers can share a file if they run on one computer as the same user, mount the
  same directory and set `SAGEGRASS_PATH` to the shared file. Otherwise allow for them with `slow`.
- **Price increases on OPS.** OPS may refuse the first request after a price increase. After a refusal, Sagegrass
  marks the saved list as expired and asks a script to fetch a new one. If that fails, Sagegrass allows only
  about one call in each budget window until it has a new list, because the old prices may be too low.

## Python reference

### Limiter

`sagegrass.Limiter(service, base_url, *, label=None, min_interval=None, slow=None, unseen=None)`

| Argument | Meaning |
| --- | --- |
| `service` | Use `"red"`, `"ops"`, `"discogs"` or a custom `Profile`. |
| `base_url` | Give the service's base URL or any address on it, such as the one that your requests use. Scripts share a count by service and server domain. OPS cost lists are specific to the exact host and port. |
| `label` | Choose a name for messages and manual pauses. A label does not create a separate count. |
| `min_interval` | Set a longer gap in seconds between this script's own calls. The shared limits still apply. |
| `slow`, `unseen` | Specify the total number of tools and how many use a separate count. See [Allow for other tools](#allow-for-other-tools). |

For another service, `sagegrass.Profile("tracker.example", 2.0, sagegrass.Rule(5, 10.0))` specifies a two-second gap
and at most five calls in ten seconds. All scripts must use the same service name to share a count, so use the site's
domain, without `www.`, as the name.
Never name your own profile `"red"`, `"ops"` or `"discogs"`: it would replace the rules for that
service, including OPS's cost budget. To go slower there, use `min_interval`.

`sagegrass.set_client_id("my-script/1.0")` identifies your script in the list of active processes.
Call it once before the first ticket. Use 1 to 100 characters.

### Tickets

`limiter.begin(action, *, max_wait=300, priority="normal")` returns a ticket immediately.
Sagegrass measures the wait from the first call to `next()`. If the estimated total wait would exceed
`max_wait` seconds, the ticket raises RT11. If the wait is longer than a day, the text of the answer also
warns the user, because the service may have sent a wrong figure, and suggests contacting its staff. A manual pause that exhausts the limit raises RT12.
Use `None` for an unlimited wait. For a short interactive job, `priority="high"` gives the request a
60-second head start in the queue. All rate limits still apply.

| Method | What it does |
| --- | --- |
| `next()` | Returns RD01, RD02 or RD03. |
| `costs(catalog, *, status, retry_after=None, info=None, date=None)` | Reports the cost-list request and returns the next instruction. Pass the whole parsed reply as `catalog`, also when it reports an error, or `None` if unavailable. |
| `observe(*, status, retry_after=None, info=None, date=None)` | Reports the original request and returns RA00 or RT21. Reporting the status and then the body counts as one request. |
| `no_reply()` | Reports that no HTTP status arrived. Sagegrass pauses the service because the request might have been refused. |
| `not_sent()` | Reports that no connection was made, including for a cost-list request. The request still counts, but causes no pause. |

Pass the HTTP status as `status` and the unmodified `Retry-After` header as `retry_after`, or `None` if
absent. The header may contain seconds or an HTTP date. Pass the server's `Date` header as `date` when
available so a wrong local clock won't affect the calculation. Sagegrass also accepts seconds since 1970
for `date`. On OPS, `info` is the reply's top-level object containing `balance`, `ttl` and, when present,
`total`. For [Discogs](#discogs), supply `used` instead.

Connection failures that justify `not_sent()` are `aiohttp.ClientConnectorError` and, with `requests`, those that
[`never_sent()`](#when-the-reply-arrives) recognises. If the request may have reached the service, use `no_reply()` or let the
exception leave the block. Sagegrass then waits until the current window should have ended, plus one
second. Interrupting a wait or leaving after a report does not cause an extra pause.

### Answers

Each answer has a `code`, a human-readable `text` message and a `service` label. Use the code to make
decisions. Additional fields are `None` when unknown or inapplicable, except that `notices` is a tuple
that may be empty.

| Fields | Meaning |
| --- | --- |
| `wait_seconds`, `ask_again_seconds` | The estimated wait and the delay before the next check, in seconds. |
| `reason`, `reason_text`, `cause` | The reason code, explanatory text or cause of an error. |
| `balance`, `capacity`, `cost` | The units remaining, the known size or lower bound of the budget, and the cost of the request. |
| `window_seconds` | The budget window length learned from replies. |
| `sessions`, `total_tools`, `unseen_tools` | The active processes for this service and domain, the configured total, and the number of outside tools. |
| `share`, `refusals` | The fraction of the usual rate after refusals and the number of times that refusals have slowed the service down. |
| `outside_calls`, `account_or_network` | The extra calls counted by the service and whether it counts by account or network. |
| `max_wait`, `calls` | The ticket's wait limit in seconds and the number of missing reports for RX62. |
| `notices` | Optional answers to show the user once. Ignoring them is safe. |

### Answer codes

`next()`, `costs()` and `observe()` return answers. Raised errors carry their answer in `.answer`.
Both `sagegrass.TryLater` (RT) and `sagegrass.Stop` (RX) inherit from `sagegrass.SagegrassError`.
RT21 is a return value from `observe()`.

| Code | Where | Meaning, and what to do |
| --- | --- | --- |
| RD01 | `next`, `costs` | Send the original request once, immediately. |
| RD02 | `next`, `costs` | Request the cost list now and pass the result to `costs()`. |
| RD03 | `next`, `costs` | Sleep for `ask_again_seconds`, then call `next()` again. |
| RA00 | `observe` | The service did not refuse the request for its rate. Check the HTTP status for other errors such as 404. |
| RT21 | `observe` | The service returned HTTP 429. Stop or retry with a new ticket. Check `reason` for `not_shared`. |
| RA21 | notice | Sagegrass has increased the rate again. |
| RN21 | notice | A refusal caused a slowdown. Another tool may be using the account. |
| RN22 | notice | Repeated refusals caused a longer pause. |
| RN31 | notice | The service counted more calls than Sagegrass recorded. Check for other tools. |
| RN41 | notice | Two scripts supplied different sharing settings. Sagegrass uses the more cautious one. |
| RT11 | raised | The wait would exceed `max_wait`. Try again later. |
| RT12 | raised | A manual pause exhausted `max_wait`. The message explains how to resume the service. |
| RT51 | raised | Sagegrass could not obtain a usable cost list. Check `cause` and the address in `API`, or try again later. |
| RX51 | raised | The action costs more than a whole window (`costs_too_much`) or is missing from the OPS list (`not_listed`). Check its name. Other actions may still work. |
| RX52 | raised | The service rejected the login for the cost-list request. Check the API key and the address. |
| RX61 | raised | Sagegrass cannot use the shared file safely. Check the message and follow the [recovery instructions](#recovery). |
| RX62 | raised | A request lacks a report. Check `reason` and review the [request rules](#rules-for-every-request). |

- **RD03.** The `reason` can be `limit` (spacing, queue, request window or another pause), `budget`,
  `refusal`, `trial` (a test request after repeated refusals), `costs` (waiting for the cost list) or
  `manual` (a user paused the service).
- **RT21.** Sagegrass normally shares the pause immediately. If `reason` is `not_shared`, the write
  failed. Other scripts may still be unaware of the refusal. Sagegrass tries to save the report again
  at the next opportunity and on exit.
- **RT51.** After three replies in a row without a cost list, including server errors such as HTTP 503,
  Sagegrass waits 10 minutes before any script asks again. Refusals, missing replies and rejected logins
  don't count towards those three.
- **RX62.** With `not_reported`, the block ended normally without reporting a permitted request.
  With `no_result_yet`, three consecutive requests went unreported for 60 seconds each.
  Sagegrass blocks further requests from this script until it receives a report.

For an unfamiliar code, ignore RA or RN, treat RT as a reason to try later, and stop without sending
anything for RD or RX.

## Inspect and control a service

These functions operate on the shared file without contacting the service. The changes apply to all
Sagegrass scripts using that file.

| Function | What it does |
| --- | --- |
| `sagegrass.status()` | Returns the active scripts, pauses, slowdowns and sharing settings in `.services`. |
| `sagegrass.pause()`, `sagegrass.resume()` | Pause or resume all services by hand. Pass a service name to affect just one, as in `sagegrass.pause("red")`. A misspelt name gives no error, so check with `sagegrass.status()`. |
| `sagegrass.reset()` | Clears the sharing setting and slowdown for all services or a named service. It preserves pauses and pending trials. |

To resume RED from a terminal, run `python -c "import sagegrass; sagegrass.resume('red')"`.
If you paused a custom label, supply the service too, as in `sagegrass.resume("test", service="red")`.

### Recovery

Neither `resume()` nor `reset()` ends a pause imposed after a refusal. Sagegrass adds a second to a
positive `Retry-After` value and caps the pause at one day. Repeated refusals can extend a pause.

If RX61 reports an incompatible running version, update Sagegrass in all your scripts. If the file is
damaged or you are certain a pause is a mistake, first identify the file with `sagegrass.state_path()`.
Stop all Sagegrass scripts using that file, delete it, wait a minute and then restart them. Deleting the
file discards the record of recent requests and pauses, and a script that starts later can't know
what the old file held. A script that is still running reports a refusal to the new file.

## The shared file and privacy

All Sagegrass scripts must use the same file to share a count. To use another file for testing or a
shared container mount, set `SAGEGRASS_PATH` before creating the limiter. Use a private directory.
The default temporary file covers one user on one computer.

Sagegrass stores service and server names, action names, times, prices, budget balances, the outcome of each
call, pauses and refusals, settings, labels, process IDs and the name from `set_client_id()`. Keep keys, URL parameters, search terms and search results out of these
values. Sagegrass never stores API keys or whole replies. Diagnostic messages use the Python logger
named `sagegrass`.

Sagegrass coordinates cooperating scripts. Any program running as your user can change the file.
If Sagegrass cannot safely use the file to authorize a request, your script must stop.

## Other implementations and resources

If you need a library in another language, use the shared protocol wherever possible.
A fork that changes which requests may proceed or when must use its own protocol ID and file.
Scripts using different files cannot share a count.

The PyPI source archive (`sagegrass-<version>.tar.gz`) includes both documents, the examples, test
vectors and tests. Sagegrass uses the 0BSD licence.

**Sagegrass documentation** · [Python guide](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/src/sagegrass/docs/sagegrass-library-v1-how-to-call.md) · [Protocol v1.0](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/src/sagegrass/docs/sagegrass-protocol-v1-definition.md)
