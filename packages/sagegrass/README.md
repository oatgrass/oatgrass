# Sagegrass

Sagegrass is a Python library for people who write scripts that call the API on Gazelle, the system that
runs on several music trackers. It helps your scripts stay within each tracker's rate limit.

A tracker's rate limit covers your whole account, not each script. Two scripts can each stay within the
limit and still exceed it together. Sagegrass solves this by sharing one count among all your Sagegrass
scripts (the scripts that use this library). It supports RED, OPS and Discogs.

With Sagegrass, each script asks when it can send a request, sends it when it gets permission, and reports
the result afterwards. By default, all Sagegrass scripts running under the same operating system account on
one computer share a record of recent requests. If the tracker asks one script to wait, the others wait
before calling that tracker too.

You keep your HTTP client, your API key and the code that handles the reply.
Sagegrass makes no network requests. It uses a small SQLite file in your temporary folder and
requires no background service or external Python packages.

**Sagegrass documentation** · [Python guide](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/src/sagegrass/docs/sagegrass-library-v1-how-to-call.md) · [Protocol v1.0](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/src/sagegrass/docs/sagegrass-protocol-v1-definition.md)

## Installation

Sagegrass needs Python 3.10 or newer. To install it, run

```bash
pip install sagegrass
```

Specify `sagegrass>=1.0,<2` in your requirements.

To see where the installed copies of both documents are, run
`python -c "import sagegrass; print(sagegrass.__path__[0])"` and open the `docs` folder there.

## A short example

This script sends one search to RED.

```python
import os, time
import requests
import sagegrass

API = "https://tracker.example/ajax.php"
session = requests.Session()
session.headers["Authorization"] = os.environ["TRACKER_KEY"]

sagegrass.set_client_id("my-script/1.0")
limiter = sagegrass.Limiter("red", API)

with limiter.begin("browse") as ticket:
    step = ticket.next()
    # RD03: wait, then ask again.
    while step.code == "RD03":
        time.sleep(step.ask_again_seconds)
        step = ticket.next()
    # RD01 means: send the request now.
    if step.code != "RD01":
        raise SystemExit(str(step))
    reply = session.get(API, params={"action": "browse", "searchstr": "rush"}, timeout=20, allow_redirects=False, stream=True)
    ticket.observe(status=reply.status_code, retry_after=reply.headers.get("Retry-After"), date=reply.headers.get("Date"))
print("HTTP status:", reply.status_code)
```

- **RD01** means your script can send the request now.
- **RD03** tells your script how long to wait before asking again.
- Replace `"my-script/1.0"` with your script's name and version. Call `set_client_id()` once per process.
- Give `Limiter` the same `API` that your requests use. With the address of another domain, your script would get
  a separate count without any warning.

For OPS, use the helper function in the Python guide, which also handles the cost list.

For a complete script, see the examples for
[requests](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/examples/requests_example.py),
[aiohttp](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/examples/aiohttp_example.py)
and [Discogs](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/examples/discogs_example.py).

## Other implementations and resources

If you need a library in another language, use the shared protocol wherever possible.
Check your library against the
[test vectors](https://github.com/oatgrass/oatgrass/tree/main/packages/sagegrass/vectors/v1).
A fork that changes which requests may proceed or when must use its own protocol ID and file.

Ask questions and report problems on the [issues page](https://github.com/oatgrass/oatgrass/issues).
Sagegrass uses the [0BSD licence](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/LICENSE).
