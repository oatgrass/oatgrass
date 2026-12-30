from __future__ import annotations

from urllib.parse import parse_qs, quote_plus, urlparse

from oatgrass.config import TrackerConfig
from oatgrass.search.parsers import parse_artist_url, parse_collage_url
from oatgrass.tracker_profile import default_target_of, is_tracker_called


def is_url(target: str) -> bool:
    return target.startswith("http://") or target.startswith("https://")


def is_group_url(path: str) -> bool:
    lowered = path.lower()
    return "torrents.php" in lowered or "torrentgroup" in lowered


def is_artist_url(path: str) -> bool:
    return "artist.php" in path.lower()


def artist_name_url(tracker: TrackerConfig, name: str) -> str:
    """The tracker's own link to an artist by name, so a typed name scans like an artist link."""
    return f"{tracker.url.rstrip('/')}/artist.php?artistname={quote_plus(' '.join(name.split()))}"


def cross_upload_url(tracker: TrackerConfig, group_id: int) -> str:
    return f"{tracker.url.rstrip('/')}/torrents.php?id={group_id}"


def torrent_url(tracker: TrackerConfig, torrent_id: int) -> str:
    return f"{tracker.url.rstrip('/')}/torrents.php?torrentid={torrent_id}"


def source_link(tracker: TrackerConfig, link: str) -> str:
    """A pasted album, artist or collage link, rebuilt from the tracker and what it names, for display and records.

    A link copied from a tracker page can hold the account's private keys.
    """
    base, path = tracker.url.rstrip("/"), urlparse(link).path
    if is_group_url(path):
        return cross_upload_url(tracker, int(parse_qs(urlparse(link).query)["id"][0]))
    if is_artist_url(path):
        artist = parse_artist_url(link)
        return artist_name_url(tracker, artist) if isinstance(artist, str) else f"{base}/artist.php?id={artist}"
    collage_id, page = parse_collage_url(link)
    return f"{base}/collages.php?id={collage_id}" + (f"&page={page}" if page > 1 else "")


def _server_of(url: str) -> tuple[str, int | None] | None:
    """The host and port a URL names: one leading "www." and the scheme's usual port count as none."""
    try:
        parsed = urlparse(url)
        host, port = parsed.hostname, parsed.port
    except ValueError:  # a port that is not a number
        return None
    if not host:
        return None
    return host.removeprefix("www."), None if port == {"http": 80, "https": 443}.get(parsed.scheme) else port


def find_tracker_by_url(trackers: dict[str, TrackerConfig], collage_url: str) -> tuple[str, TrackerConfig]:
    server = _server_of(collage_url)
    for key, tracker in trackers.items():
        if server is not None and _server_of(tracker.url) == server:
            return key, tracker
    names = ", ".join(f"{t.name.upper()} ({t.url})" for t in trackers.values())
    raise ValueError(f"{urlparse(collage_url).netloc or collage_url} is not one of your trackers: {names}")


def target_choices(trackers: dict[str, TrackerConfig], source_key: str) -> list[tuple[str, TrackerConfig]]:
    """The trackers a source can be compared with: those with a key, the usual one first, any with ``like`` last."""
    usual = default_target_of(trackers[source_key].name) if source_key in trackers else None
    others = [(key, t) for key, t in trackers.items() if key != source_key]
    return sorted(
        [(key, t) for key, t in others if t.api_key] or others,
        key=lambda item: (item[1].like is not None, item[1].name.lower() != usual),
    )


def default_source_key(trackers: dict[str, TrackerConfig]) -> str:
    """The tracker a bare ID or a name is read from when none is given: RED, if there is one."""
    ordinary = {key: t for key, t in trackers.items() if t.like is None}
    for key, tracker in ordinary.items():
        if tracker.name.lower() == "red":
            return key
    if not ordinary:
        raise ValueError("Say which tracker it is on, with --from.")
    return max(ordinary)


def _key_called(trackers: dict[str, TrackerConfig], name: str) -> str:
    for key, tracker in trackers.items():
        if is_tracker_called(name, key, tracker.name):
            return key
    names = ", ".join(key.upper() for key in trackers)
    raise ValueError(f"No tracker '{name}' in your config file (it has: {names}).")


def resolve_source_key(trackers: dict[str, TrackerConfig], name: str | None) -> str:
    """The config key of the tracker called ``name``, or the default one."""
    return _key_called(trackers, name) if name else default_source_key(trackers)


def pick_target_tracker(
    trackers: dict[str, TrackerConfig], source_key: str, target_key: str | None = None
) -> tuple[str, TrackerConfig]:
    """The tracker to search: the one named, else the source's usual one, else the only one there is."""
    if target_key:
        key = _key_called(trackers, target_key)
        tracker = trackers[key]
        if key == source_key:
            raise ValueError(f"{tracker.name.upper()} is the tracker being read. Choose another one to search.")
        return key, tracker
    choices = target_choices(trackers, source_key)
    if not choices:
        raise ValueError("Scanning needs two trackers in your config file: one to read, one to search.")
    source_name = trackers[source_key].name
    ordinary = [choice for choice in choices if choice[1].like is None]
    if len(ordinary) != 1 and choices[0][1].name.lower() != default_target_of(source_name):
        names = " or ".join(t.name.upper() for _key, t in choices)
        raise ValueError(
            f"{source_name.upper()} can be compared with {names}. Say which: --to {choices[0][0]}, for example."
        )
    return choices[0]


def check_scan_target(
    trackers: dict[str, TrackerConfig], target: str, tracker_key: str | None = None, target_key: str | None = None
) -> None:
    """Raise ValueError, in words for the user, if ``target`` cannot be scanned.

    Runs before any run log or network call, so a typo costs nothing.
    Accepts a collage, artist or torrent-group URL on a configured tracker, or a
    bare positive group ID.
    """
    source_key = scan_source_key(trackers, target, tracker_key)
    _, opposite = pick_target_tracker(trackers, source_key, target_key)
    for tracker in (trackers[source_key], opposite):
        if not tracker.api_key:
            raise ValueError(f"{tracker.name.upper()} has no api_key in your config file.")


def scan_source_key(trackers: dict[str, TrackerConfig], target: str, tracker_key: str | None = None) -> str:
    """The config key of the tracker ``target`` is on. Raises ValueError like ``check_scan_target``."""
    target = target.strip()
    if not target:
        raise ValueError("Give a collage, artist or album URL, or a group ID.")
    if not is_url(target):
        if not target.isdigit() or int(target) <= 0:
            raise ValueError(f"Not a URL or a group ID: {target}. A group ID is a positive number.")
        source_key = tracker_key or default_source_key(trackers)
        source = trackers.get(source_key)
    else:
        path = urlparse(target).path.lower()
        if not ("collages.php" in path or is_artist_url(path) or is_group_url(path)):
            raise ValueError(f"Not a collage, artist or album URL: {target}")
        query = parse_qs(urlparse(target).query)
        if is_group_url(path) and "torrentid" in query and "id" not in query:
            raise ValueError(
                "That is a link to one torrent. Use the album's link instead (torrents.php?id=NUMBER, "
                "the page the torrent is listed on)."
            )
        raw_id = (query.get("id") or query.get("collage") or query.get("Collage") or [""])[0]
        by_name = is_artist_url(path) and not raw_id and (query.get("artistname") or [""])[0].strip()
        if not raw_id and not by_name:
            raise ValueError(f"This URL has no id=NUMBER part: {target}")
        if not by_name and (not raw_id.isdigit() or int(raw_id) <= 0):
            raise ValueError(f"The id in this URL must be a positive number: {target}")
        source_key, source = find_tracker_by_url(trackers, target)
    if source is None:
        raise ValueError(f"No tracker '{source_key}' in your config file.")
    return source_key
