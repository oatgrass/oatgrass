"""Who this process is in the shared file, and where that file may live."""

from __future__ import annotations

import os
import platform
import re
import stat
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlparse

from .codes import unusable

DEFAULT_CLIENT_ID = "unnamed-script"
_client_id = DEFAULT_CLIENT_ID
_session = str(uuid.uuid4())


def set_client_id(value: str) -> None:
    """Name this script in the shared file, as ``name/version`` (at most 100 characters)."""
    global _client_id
    text = str(value).strip()
    if not text or len(text) > 100:
        raise ValueError("client id must be 1-100 characters, e.g. 'mytool/1.2'")
    _client_id = text


def client_id() -> str:
    return _client_id


def session_id() -> str:
    """This process's id in the shared file."""
    return _session


def _new_session_after_fork() -> None:
    """A forked child is a session of its own, or its exit would close its parent's."""
    global _session
    _session = str(uuid.uuid4())


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_new_session_after_fork)


def user_key() -> str:
    if hasattr(os, "getuid"):
        return str(os.getuid())
    # Not getpass.getuser(): it looks at LOGNAME, USER and LNAME first, and those can differ between two scripts of one user
    name = os.environ.get("USERNAME")
    if not name:
        raise unusable("Windows gives no user name. Set USERNAME, or name the file with SAGEGRASS_PATH")
    return re.sub("[^A-Za-z0-9]", "_", name)


def temp_root() -> Path:
    """``/tmp`` on Linux and macOS, ``%TEMP%`` on Windows. TMPDIR, which Python looks at first, can differ between two scripts of one user."""
    if platform.system().lower() != "windows":
        return Path("/tmp")
    return Path(os.environ.get("TEMP") or tempfile.gettempdir())


def check_private_folder(folder: Path) -> None:
    """Refuse a folder that another user could control (POSIX only).

    Its name in world-writable ``/tmp`` can be guessed, so another account could create it first, or
    plant a link there. It must be a real folder of ours; a loose mode is tightened. Windows
    needs no check: its temporary folder is already private to each user.
    """
    if not hasattr(os, "getuid"):
        return
    try:
        info = os.lstat(folder)
    except OSError as exc:
        raise unusable(f"cannot inspect the folder {folder} ({exc})") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise unusable(f"{folder} is not a plain folder (a link or a file is in its place); remove it and run again")
    if info.st_uid != os.getuid():
        raise unusable(f"the folder {folder} belongs to another user (uid {info.st_uid}); remove it and run again")
    if stat.S_IMODE(info.st_mode) & 0o077:
        try:
            os.chmod(folder, 0o700)
        except OSError as exc:
            raise unusable(f"cannot make the folder {folder} private ({exc})") from exc


def _parsed(url: str):
    return urlparse(url if "://" in url else f"https://{url}")


def canonical_host(url: str) -> str:
    """The host name, without ``www.`` or a port."""
    host = (_parsed(url).hostname or url).strip().lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def exact_host(url: str) -> str:
    """The host name as given, with its port if the URL names one: each has its own cost list."""
    parsed = _parsed(url)
    host = (parsed.hostname or url).strip().lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError:
        port = None
    return f"{host}:{port}" if port else host
