"""Keeps API keys and account secrets out of everything Oatgrass prints or saves.

Trackers can repeat a key in an error message, and some replies and links carry the account's own keys. Each API
key is registered when a client is made with it. Every way out has one check. Data (the run record, the answer cache,
saved profile lists, a reply in the debug log) goes through ``without_private_fields`` before it becomes text. Text
(log lines, crash reports) goes through ``redact``, and a tracker's own message through ``without_account_text``.
"""

from __future__ import annotations

import re
from html import unescape
from typing import Any

_MIN_LENGTH = 8  # a shorter "key" is a typo or a test value, and would blank out ordinary words
_secrets: set[str] = set()

# Fields of a reply that identify the account or let someone act as it, in lower case without "_" or "-".
_PRIVATE_FIELDS = frozenset({
    "authkey", "passkey", "torrentpass", "apikey", "auth", "token", "authorization", "password", "username", "email", "ip",
})
# What the account has done, which some replies tell too. Only hidden in data: these names say nothing in text.
_ACTIVITY_FIELDS = frozenset({"hassnatched", "bookmarked", "isbookmarked", "hasbookmarked", "personalcollages"})
# The same names in text, where a title can hold them too ("Passkey: Deluxe Edition"). So any of them counts only before
# a quoted value ("auth": "..."), in a link (&auth=...) or as a form field; the first four also count before "=" or a
# long key. A link inside another link is percent-encoded, once or more: %26auth%3D, %2526auth%253D.
_KEY_NAMES = "auth[_-]?key|pass[_-]?key|torrent[_-]?pass|api[_-]?key"
_ALL_NAMES = f"{_KEY_NAMES}|auth|token|authorization|password|username|email|ip"
_EQUALS = "(?:=|%(?:25)*3D)"
_PRIVATE_TEXT = re.compile(
    rf"""
    (?P<key>(?P<quote>\\*["'])(?:{_ALL_NAMES})(?P=quote)\s*:\s*)
        (?P<open>\\*["'])(?:(?!(?P=open))(?:\\.|.))*(?:(?P=open)|\Z)
    |(?P<link>(?:(?:[?&;]|%(?:25)*(?:3F|26|3B))(?:{_ALL_NAMES})|(?:{_KEY_NAMES})){_EQUALS})
        (?:\[api\ key\]|[^\s"'&<>\\]+)
    |(?P<name>(?:{_KEY_NAMES})\s*[=:]\s*\\*["']?)[\w-]{{16,}}
    |(?P<input>name=["'](?:{_ALL_NAMES})["'][^<>]*?value=["'])[^"']*
    |(?P<announce>/|%(?:25)*2F)[0-9a-z]{{32}}(?=(?:/|%(?:25)*2F)announce)
    """,
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)


def register_secret(value: str | None) -> None:
    secret = (value or "").strip()
    if secret.lower().startswith("token "):
        secret = secret[6:].strip()
    if len(secret) >= _MIN_LENGTH:
        _secrets.add(secret)


def redact(text: str) -> str:
    """The text without any registered key or private account field. Shorten a text after this, not before:
    half a key is not recognised."""
    for secret in sorted(_secrets, key=len, reverse=True):
        if secret in text:
            text = text.replace(secret, "[api key]")
    return _PRIVATE_TEXT.sub(_hide, text)


def _hide(match: re.Match[str]) -> str:
    if match["key"]:
        return f"{match['key']}{match['quote']}[hidden]{match['quote']}"
    return f"{match['link'] or match['name'] or match['input'] or match['announce']}[hidden]"


# A tracker's error page. Its scripts, styles and comments say nothing to a reader.
_UNREAD_PARTS = re.compile(r"<(script|style)\b.*?(?:</\1\s*>|\Z)|<!--.*?(?:-->|\Z)", re.IGNORECASE | re.DOTALL)
_TITLE = re.compile(r"<title\b[^>]*>(.*?)(?:</title\s*>|\Z)", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"</?[a-zA-Z!][^>]*(?:>|\Z)")
# A page with one of these is the site's own, for a signed-in user: name and figures can be anywhere on it.
_SIGNED_IN = re.compile(r"user\.php\?id=|logout\.php|auth=|authkey|torrent_pass", re.IGNORECASE)
# Account details in running text: IP and e-mail addresses, long keys, and a name after a greeting.
_ACCOUNT_TEXT = re.compile(
    r"""
    \b(?:\d{1,3}\.){3}\d{1,3}\b
    |(?<![\w:])(?=[0-9a-f:]*::|(?:[0-9a-f]{0,4}:){4})[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}(?![\w:])
    |[\w.+-]+@[\w-]+(?:\.[\w-]+)+
    |\b[0-9a-f]{32,}\b
    |(?P<greeting>\b(?:(?:logged|signed)\s+in\s+as|welcome\s+back,?|welcome,|hello,?|user\s*name\s*:)\s+)[^\s,!<]+
    """,
    re.IGNORECASE | re.VERBOSE,
)


def without_account_text(message: str) -> str:
    """A tracker's own message without keys or account details."""
    return _ACCOUNT_TEXT.sub(lambda m: f"{m['greeting'] or ''}[hidden]", redact(message))


def page_text(page: str) -> str:
    """An error page as its title and visible text on one line, without account details.
    A page that shows someone is signed in gives its title only. Other text stays, scrubbed."""
    signed_in = _SIGNED_IN.search(page)
    page = _UNREAD_PARTS.sub(" ", page)
    title = _TITLE.search(page)
    if signed_in and title:
        page = title[1]
    elif signed_in and _TAG.search(page):
        page = ""
    elif title:
        page = f"{title[1]} | {page[:title.start()]} {page[title.end():]}"
    text = " ".join(unescape(_TAG.sub(" ", page)).split())
    return without_account_text(text).strip(" |")


def without_private_fields(value: Any) -> Any:
    """A copy of data, such as a parsed reply, with the account's own fields blanked, also in the links it holds."""
    if isinstance(value, dict):
        return {
            key: "[hidden]" if _is_private(key) else without_private_fields(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [without_private_fields(item) for item in value]
    return redact(value) if isinstance(value, str) else value


def _is_private(key: object) -> bool:
    return str(key).lower().replace("_", "").replace("-", "") in _PRIVATE_FIELDS | _ACTIVITY_FIELDS
