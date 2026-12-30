"""The how-to guide's own code, run exactly as printed, against a tracker that counts and refuses."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

import sagegrass

PACKAGE = Path(__file__).resolve().parents[1]
DOCS = PACKAGE / "src" / "sagegrass" / "docs"
GUIDE = (DOCS / "sagegrass-library-v1-how-to-call.md").read_text(encoding="utf-8")
BLOCKS = re.findall(r"```python\n(.*?)```", GUIDE, flags=re.S)
RECIPE, CHANGE = BLOCKS[:2]
PRETEND = next(block for block in BLOCKS if "class PretendTracker" in block)
KEY, SEARCH = "TEST-KEY-NOT-REAL", "a-private-search"

EXAMPLES = PACKAGE / "examples"
WINDOW_SECONDS, UNITS, COSTS = 4, 16000, {"endpoint": 1000, "browse": 5000}

# What ``requests`` does with the calls in the recipe and the examples, for a computer that doesn't have it.
REQUESTS = """
import json, urllib.error, urllib.parse, urllib.request
class Reply:
    def __init__(self, raw): self.raw, self.status_code, self.headers, self.content = raw, raw.status, raw.headers, None
    def json(self):
        if self.content is None: self.content = self.raw.read()  # stream=True: only now
        return json.loads(self.content)
class Session:
    def __init__(self): self.headers = {}
    def get(self, url, params, timeout, allow_redirects, stream):
        assert stream and not allow_redirects
        request = urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers=self.headers)
        try:
            return Reply(urllib.request.urlopen(request, timeout=timeout))
        except urllib.error.HTTPError as error:
            return Reply(error)
"""
# What the reader already has.
SESSION = f"""
import sys, requests
session, API = requests.Session(), sys.argv[1] + "/ajax.php"
session.headers["Authorization"] = "{KEY}"
"""


class Tracker(ThreadingHTTPServer):
    """Keeps real limits on a small scale, by the time when each call arrives. RED: 5 calls in 9.5 s, half of what the real one allows. OPS: 16,000 units in 4 s."""

    def __init__(self, service: str, stalls: str = "") -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.service, self.stalls, self.lock, self.closing = service, stalls, threading.Lock(), threading.Event()
        self.bad_key: int | None = None  # the HTTP status of its answer to a key that it no longer takes
        self.hides_bad_key = True  # it still gives the cost list, as if that had been saved while the key was good
        self.actions, self.arrivals, self.refused = [], [], 0
        self.balance, self.total, self.ends = 0, 0, 0.0
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def server_bind(self) -> None:
        # Without looking up the host name, which can take 30 s on macOS
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def close(self) -> None:
        self.closing.set()
        self.shutdown()
        self.server_close()

    def take(self, action: str) -> tuple[bool, dict | None]:
        """Whether it refuses this call, and the ``info`` of its reply."""
        with self.lock:
            now = time.monotonic()
            self.actions.append(action)
            info = None
            if self.service == "ops":
                if now >= self.ends:
                    self.balance, self.total, self.ends = UNITS, 0, now + WINDOW_SECONDS
                self.balance, self.total = self.balance - COSTS[action], self.total + 1
                refused = self.balance < 0
                info = {"balance": self.balance, "ttl": math.ceil(self.ends - now), "total": self.total}
            else:
                # Calls are sent 2 s apart, but may arrive a little closer
                self.arrivals = [then for then in self.arrivals if then > now - 9.5] + [now]
                refused = len(self.arrivals) > 5
            self.refused += refused
            return refused, info


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        pass

    def do_GET(self) -> None:
        action = parse_qs(urlparse(self.path).query).get("action", ["search"])[0]
        refused, info = self.server.take(action)
        if action == self.server.stalls:
            # It refuses the call, and the rest of its reply never comes
            self.send_response(429)
            self.send_header("Retry-After", "500")
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.flush()
            self.server.closing.wait(30)
            return
        body = {"status": "success", "response": {}, "results": [], **({"info": info} if info else {})}
        if action == "endpoint":
            body["response"] = [{"endpoint": name, "cost": cost} for name, cost in COSTS.items()]
        rejected = self.server.bad_key if action != "endpoint" or not self.server.hides_bad_key else None
        if rejected:
            # As OPS words it. The figures are always there, and nothing has been charged.
            body = {"status": "failure", "error": "invalid token", "info": {"balance": UNITS, "total": 0, "ttl": WINDOW_SECONDS}}
        self.send_response(429 if refused else rejected or 200)
        self.send_header("X-Discogs-Ratelimit-Used", str(len(self.server.actions)))
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())


@pytest.fixture
def trackers():
    """Makes pretend trackers, and closes them."""
    made: list[Tracker] = []

    def make(service: str, stalls: str = "") -> Tracker:
        made.append(Tracker(service, stalls))
        return made[-1]

    yield make
    for tracker in made:
        tracker.close()


WINDOWS_ESSENTIALS = ("SYSTEMROOT", "USERNAME", "TEMP", "TMP")


def _start(folder: Path, text: str, *arguments: str, name: str = "script.py") -> subprocess.Popen:
    """Run a script in a folder of its own, where the shared file is too."""
    folder.mkdir(exist_ok=True)
    (folder / "requests.py").write_text(REQUESTS, encoding="utf-8")
    (folder / name).write_text(text, encoding="utf-8")
    env = {sagegrass.PATH_VARIABLE: str(folder / "shared.sqlite3"), "PATH": "/usr/bin:/bin", "TRACKER_KEY": KEY, "DISCOGS_TOKEN": KEY}
    if sys.platform == "win32":  # without these, Windows can't open a socket or name the user
        env.update({name: os.environ[name] for name in WINDOWS_ESSENTIALS if name in os.environ})
    return subprocess.Popen([sys.executable, str(folder / name), *arguments], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


@pytest.mark.parametrize("service", ["red", "ops"])
def test_two_processes_with_the_recipe_stay_inside_the_limits(service, trackers, tmp_path) -> None:
    tracker = trackers(service)
    recipe = RECIPE.replace('Limiter("ops", API)', f'Limiter("{service}", API)')
    assert f'"{service}"' in recipe
    after = CHANGE.split("# after\n")[1].replace('"rush"', f'"{SEARCH}"')
    log = "import logging; logging.basicConfig(level=logging.DEBUG)\n"
    script = log + SESSION + recipe + "for _ in range(3):\n    " + after + "    assert reply.status_code == 200\n"
    runs = [_start(tmp_path / "both", script, tracker.url) for _ in range(2)]
    results = [run.communicate(timeout=60) for run in runs]
    assert [run.returncode for run in runs] == [0, 0], results
    assert tracker.refused == 0
    assert sorted(tracker.actions) == ["browse"] * 6 + ["endpoint"] * (service == "ops")
    # A key or a search term reaches neither the shared file nor the log.
    written = (tmp_path / "both" / "shared.sqlite3").read_bytes().decode("latin-1") + "".join(out + err for out, err in results)
    for private in (KEY, SEARCH, "searchstr", "Authorization"):
        assert private not in written


@pytest.mark.parametrize("service", ["red", "ops"])
def test_the_pretend_trackers_refuse_a_script_that_does_not_wait(service, trackers) -> None:
    """Or the tests above and below would prove nothing."""
    tracker = trackers(service)
    for _ in range(6):
        with contextlib.suppress(urllib.error.HTTPError), urllib.request.urlopen(tracker.url + "/ajax.php?action=browse", timeout=20):
            pass
    assert tracker.refused > 0


def _example(name: str, tracker: Tracker) -> str:
    text = (EXAMPLES / f"{name}_example.py").read_text(encoding="utf-8")
    address = "https://api.discogs.com" if name == "discogs" else "https://tracker.example"
    assert address in text
    return text.replace(address, tracker.url)


def test_the_requests_example_holds_the_recipe_as_printed() -> None:
    assert RECIPE in (EXAMPLES / "requests_example.py").read_text(encoding="utf-8")


def test_the_examples_stay_inside_the_limits(trackers, tmp_path) -> None:
    pytest.importorskip("aiohttp")
    titles, runs = ["one", "two", "three", "four"], {}
    for name in ("requests", "aiohttp", "discogs"):
        tracker = trackers("discogs" if name == "discogs" else "ops")
        runs[name] = tracker, _start(tmp_path / name, _example(name, tracker), *titles)
    for name, (tracker, run) in runs.items():
        out, err = run.communicate(timeout=60)
        assert (run.returncode, err, len(out.splitlines()), tracker.refused) == (0, "", 4, 0), name
        assert sorted(tracker.actions) == (["search"] * 4 if name == "discogs" else ["browse"] * 4 + ["endpoint"]), name


def test_a_refusal_counts_even_if_the_rest_of_the_reply_never_comes(trackers, tmp_path) -> None:
    pytest.importorskip("aiohttp")
    runs = {}
    for name, stalls in (("requests", "browse"), ("requests", "endpoint"), ("aiohttp", "browse"), ("aiohttp", "endpoint"), ("discogs", "search")):
        tracker = trackers("discogs" if name == "discogs" else "ops", stalls)
        text = _example(name, tracker).replace("timeout=20", "timeout=2").replace("total=20", "total=2")
        runs[name, stalls] = _start(tmp_path / f"{name}-{stalls}", text, "one")
    for (name, stalls), run in runs.items():
        run.communicate(timeout=60)
        assert run.returncode != 0
        service, = sagegrass.status(state=sagegrass.State(tmp_path / f"{name}-{stalls}" / "shared.sqlite3")).services
        assert service.pause_reason == "refusal" and 400 < service.pause_seconds <= 501, (name, stalls)


@pytest.mark.parametrize("status", [200, 401])
def test_the_recipe_and_the_examples_stop_after_a_rejected_key(status, trackers, tmp_path) -> None:
    """OPS rejects a key with HTTP 200, and bans an address after a few of them. A saved cost list hides the bad key until the first search."""
    pytest.importorskip("aiohttp")
    copied = SESSION + RECIPE + "for _ in range(4):\n    " + CHANGE.split("# after\n")[1]
    runs = {}
    for name in ("copied", "requests", "aiohttp"):
        tracker = trackers("ops")
        tracker.bad_key = status
        text = copied if name == "copied" else _example(name, tracker)
        runs[name] = tracker, _start(tmp_path / name, text, *([tracker.url] if name == "copied" else ["one", "two", "three", "four", "five", "six"]))
    for name, (tracker, run) in runs.items():
        _out, err = run.communicate(timeout=60)
        assert run.returncode == 1 and "rejected the API key" in err and "Traceback" not in err, (name, err)
        # The four workers of the aiohttp example wait for each other, so one call is out at a time.
        assert tracker.actions.count("browse") == 1, name


def test_a_key_that_ops_rejects_for_the_cost_list_is_sent_once_by_each_script(trackers, tmp_path) -> None:
    """Three scripts share the file, and no list is saved. OPS says so with HTTP 200, and with ``total`` 0."""
    pytest.importorskip("aiohttp")
    tracker = trackers("ops")
    tracker.bad_key, tracker.hides_bad_key = 200, False
    # One folder, so one shared file, but a name of its own for each script
    runs = []
    for text, arguments in ((SESSION + RECIPE + CHANGE.split("# after\n")[1], [tracker.url]), (_example("requests", tracker), ["one", "two"]), (_example("aiohttp", tracker), ["one", "two"])):
        runs.append(_start(tmp_path / "all", text, *arguments, name=f"script{len(runs)}.py"))
    for run in runs:
        _out, err = run.communicate(timeout=60)
        assert run.returncode == 1 and "login" in err, err
    assert tracker.actions == ["endpoint"] * 3


def test_the_check_without_a_tracker_does_what_the_guide_says(tmp_path) -> None:
    script = tmp_path / "script.py"
    script.write_text(PRETEND + RECIPE + "for _ in range(3):\n    " + CHANGE.split("# after\n")[1], encoding="utf-8")
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60)
    assert (result.stdout.split("\n"), result.stderr) == (["sent: endpoint", *["sent: browse"] * 3, ""], "")


def test_the_readmes_example_sends_one_request(trackers, tmp_path) -> None:
    tracker = trackers("red")
    block, = re.findall(r"```python\n(.*?)```", (PACKAGE / "README.md").read_text(encoding="utf-8"), flags=re.S)
    run = _start(tmp_path / "readme", block.replace("https://tracker.example", tracker.url))
    assert run.communicate(timeout=60) == ("HTTP status: 200\n", "")
    assert (run.returncode, tracker.actions) == (0, ["browse"])


def test_the_guides_blocks_give_each_limiter_its_own_name() -> None:
    """In a script with both blocks, the Discogs limiter must not replace the tracker's."""
    names = {name for block in BLOCKS for name in re.findall(r"^(\w+) = sagegrass\.Limiter\(\"discogs\"", block, flags=re.M)}
    assert names == {"discogs_limiter"}


def test_every_installation_holds_the_guide_and_the_protocol() -> None:
    names = {"sagegrass-library-v1-how-to-call.md", "sagegrass-protocol-v1-definition.md"}
    assert names == {path.name for path in (Path(sagegrass.__file__).parent / "docs").iterdir()}
    assert '"docs/*.md"' in (PACKAGE / "pyproject.toml").read_text(encoding="utf-8")
    assert "recursive-include examples *.py" in (PACKAGE / "MANIFEST.in").read_text(encoding="utf-8")


def test_the_guide_covers_the_whole_public_api() -> None:
    for code in sagegrass.CODES:
        assert f"| {code} |" in GUIDE, code
    for name in ("Limiter", "TryLater", "Stop", "SagegrassError", "status", "pause", "resume", "reset", "set_client_id", "state_path", "Profile", "Rule"):
        assert f"sagegrass.{name}" in GUIDE or f"`{name}" in GUIDE, name
    for method in set(vars(sagegrass.Ticket)) - {"action"}:
        assert method.startswith("_") or f"| `{method}(" in GUIDE, method
    for field in ("wait_seconds", "ask_again_seconds", "reason", "balance", "cost", "sessions", "share", "refusals", "outside_calls",
                  "total_tools", "unseen_tools", "max_wait", "cause", "calls", "notices"):
        assert f"`{field}`" in GUIDE, field
    for block in BLOCKS:
        compile(block, "guide", "exec")


def test_all_three_pages_link_to_both_documents() -> None:
    texts = [path.read_text(encoding="utf-8") for path in (PACKAGE / "README.md", *sorted(DOCS.iterdir()))]
    assert len(texts) == 3
    navigation = [next(line for line in text.splitlines() if line.startswith("**Sagegrass documentation**")) for text in texts]
    assert len(set(navigation)) == 1
    for name in ("sagegrass-library-v1-how-to-call.md", "sagegrass-protocol-v1-definition.md"):
        assert f"](https://github.com/oatgrass/oatgrass/blob/main/packages/sagegrass/src/sagegrass/docs/{name})" in navigation[0]
