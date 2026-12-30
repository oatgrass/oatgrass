from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from oatgrass.text import plain


@dataclass
class SearchContext:
    artist: str
    album: str | None
    year: int | None
    release_type: int | None
    media: str | None
    other_artists: tuple[str, ...] = ()  # the main artists besides ``artist``

    def describe(self) -> str:
        items: list[str] = []
        if self.artist:
            items.append(f"artist='{self.artist}'")
        if self.album:
            items.append(f"album='{self.album}'")
        if self.year:
            items.append(f"year={self.year}")
        if self.release_type:
            items.append(f"releasetype={self.release_type}")
        if self.media:
            items.append(f"media='{self.media}'")
        return ", ".join(items)


def as_int(value: object) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "").strip()
        if cleaned.isdigit():
            return int(cleaned)
    return None


def int_or_none(value: object) -> int | None:
    """What ``int()`` makes of the value, or None. Unlike ``as_int``, it takes no thousands separators."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def as_bool(value: object) -> bool | None:
    if isinstance(value, (bool, int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "1"}:
            return True
        if lowered in {"false", "no", "0"}:
            return False
    return None


def trumpable_reasons(torrent: dict) -> list[str]:
    for value in (torrent.get("trumpable_reasons"), torrent.get("trumpableReasons")):
        if isinstance(value, list):
            return [str(item) for item in value if isinstance(item, (str, int, float, bool))]
    return []


def parse_collage_url(collage_url: str) -> tuple[int, int]:
    parsed = urlparse(collage_url)
    qs = parse_qs(parsed.query)
    raw_id = qs.get("id") or qs.get("Collage") or qs.get("collage")
    if not raw_id or not raw_id[0]:
        raise ValueError("Collage URL must include an id parameter")
    try:
        collage_id = int(raw_id[0])
    except ValueError as exc:
        raise ValueError("Collage id must be numeric") from exc
    page_values = qs.get("page")
    page = int(page_values[0]) if page_values and page_values[0].isdigit() else 1
    return collage_id, page


def parse_artist_url(artist_url: str) -> int | str:
    """The artist in a link: the ID in ``artist.php?id=N``, or the name in ``artist.php?artistname=X``."""
    query = parse_qs(urlparse(artist_url).query)
    raw_id = query.get("id")
    if not raw_id or not raw_id[0]:
        name = (query.get("artistname") or [""])[0].strip()
        if name:
            return name
        raise ValueError("Artist URL must include an id parameter")
    try:
        artist_id = int(raw_id[0])
    except ValueError as exc:
        raise ValueError("Artist id must be numeric") from exc
    if artist_id <= 0:
        raise ValueError("Artist id must be a positive number")
    return artist_id


# Set on an entry built from an artist page whose torrent rows lack fields that
# edition matching needs (the documented artist reply has no catalogue
# number). The source group is then read from the tracker, not from the entry.
PARTIAL_TORRENTS_KEY = "partialTorrents"


def artist_entries(response: dict) -> list[dict]:
    """An artist page's groups, in the shape of collage entries.

    ``ajax.php?action=artist`` lists ``torrentgroup`` items (``groupId``,
    ``groupName``, ``groupYear``, ``releaseType`` and a ``torrent`` list); a
    collage entry is ``{"group": {...}, "torrents": [...]}``. The page's artist
    comes first in each group's artists, because the tier search looks for the first one.
    """
    artist_name = str(response.get("name") or "").strip()
    entries: list[dict] = []
    for item in response.get("torrentgroup") or []:
        if not isinstance(item, dict) or as_int(item.get("groupId")) is None:
            continue
        torrents = [t for t in (item.get("torrent") or []) if isinstance(t, dict)]
        names = [str(a.get("name") or "") for a in (item.get("artists") or []) if isinstance(a, dict)]
        group = {
            "id": item.get("groupId"),
            "name": item.get("groupName") or "",
            "year": item.get("groupYear"),
            "releaseType": item.get("releaseType"),
            "recordLabel": item.get("groupRecordLabel") or "",
            "catalogueNumber": item.get("groupCatalogueNumber") or "",
            "tags": item.get("tags") or [],
            "musicInfo": {"artists": [{"name": name} for name in dict.fromkeys(filter(None, [artist_name, *names]))]},
        }
        entry: dict = {"group": group, "torrents": torrents}
        if any("remasterCatalogueNumber" not in t for t in torrents):
            entry[PARTIAL_TORRENTS_KEY] = True
        entries.append(entry)
    return entries


def main_artists(group: dict) -> list[str]:
    """The names of an album's main artists; empty if the reply leaves them out."""
    # A key can be present with a null value (OPS does this), which a .get()
    # default does not cover, so every level falls back with "or".
    music_info = group.get("musicInfo") or {}
    return [a["name"] for a in music_info.get("artists") or [] if isinstance(a, dict) and a.get("name")]


def build_search_context(entry: dict) -> SearchContext:
    """What to search for and show. Trackers send names with HTML entities ("Don&#39;t"); these are unescaped."""
    group = entry.get("group") or entry
    credited = [plain(name) for name in main_artists(group)]
    primary_artist = credited[0] if credited else ""
    album = plain(group.get("name") or entry.get("name")) or None
    year = group.get("year")
    release_type = group.get("releaseType")
    torrents = entry.get("torrents") or []
    media = torrents[0].get("media") if torrents else None
    return SearchContext(
        artist=primary_artist or album or "",
        album=album,
        year=year,
        release_type=release_type,
        media=media,
        other_artists=tuple(credited[1:]),
    )


def group_id(entry: dict) -> int | None:
    group = entry.get("group", entry)
    value = group.get("id")
    return as_int(value)


def _largest_torrent(torrents: object) -> int | None:
    """The size in bytes of the largest torrent, or None unless every torrent's size is known."""
    sizes = [as_int(t.get("size")) if isinstance(t, dict) else None for t in torrents] if isinstance(torrents, list) else []
    return max(sizes) if sizes and all(sizes) else None


def _stated_max_size(group: dict) -> int | None:
    """The tracker's own figure, which may be in another unit."""
    for key in ("maxsize", "max_size", "maxSize"):
        parsed = as_int(group.get(key))
        if parsed is not None:
            return parsed
    return None


def collage_max_size(entry: dict) -> int | None:
    return _largest_torrent(entry.get("torrents")) or _stated_max_size(entry.get("group", entry))


def extract_search_max(hit: dict) -> int | None:
    return _largest_torrent(hit.get("torrents")) or _stated_max_size(hit)
