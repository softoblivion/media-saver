"""Saved sign-ins per platform: Netscape cookies.txt writer / reader and auth status (BRIDGE_API.md `Auth`).

Each platform keeps its own jar (`AppPaths.cookies_file_for`): Instagram `auth/cookies.txt`, the others
`auth/<platform>/cookies.txt`. The sign-in windows of the shell (app/login.py) call `write_netscape_cookies`; the
engine reads the status with `read_auth_status`. A sidecar `auth.json` next to each cookies.txt keeps where the
cookies came from ("session" = in-app sign-in, "import" = user file), when they were saved, and whether a download
found the session invalid. `SITES` names, per platform, the cookie domains, the cookies that mark a signed-in
session and the cookie that holds the account id.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Iterable

from .paths import atomic_write_json, atomic_write_text

log = logging.getLogger("mediasaver.core.auth")

HEADER = "# Netscape HTTP Cookie File"
HTTPONLY_PREFIX = "#HttpOnly_"
META_NAME = "auth.json"
MAX_IMPORT_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class Site:
    name: str                   # display name
    domains: tuple[str, ...]    # registrable domains whose cookies belong to the site (subdomains included)
    session: tuple[str, ...]    # cookies of which any one, set and not expired, marks a signed-in session
    user: str | None = None     # the cookie that holds the account id, if the site has one
    # Cookies the site replaces while the session lives (empty: it does not). Their newest values stay in the
    # browser profile of the app's sign-in window, so a refused copy of them can be renewed from there.
    replaced: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()  # cookies yt-dlp wants besides a session cookie to count the account as signed in


# Session cookies: Instagram `sessionid`; YouTube the SAPISID pair yt-dlp signs its requests with (it counts an
# account as signed in when one of them is set beside LOGIN_INFO); TikTok `sessionid`; X `auth_token` (x.com, and
# twitter.com of older exports). X's `twid` holds "u=<account id>".
SITES = {
    "instagram": Site("Instagram", ("instagram.com",), ("sessionid",), "ds_user_id"),
    "youtube": Site("YouTube", ("youtube.com",), ("SAPISID", "__Secure-3PAPISID"),
                    replaced=("LOGIN_INFO", "SID", "__Secure-1PSIDTS", "__Secure-3PSIDTS"), needs=("LOGIN_INFO",)),
    "tiktok": Site("TikTok", ("tiktok.com",), ("sessionid", "sessionid_ss")),
    "twitter": Site("X", ("x.com", "twitter.com"), ("auth_token",), "twid"),
}

# Held while a saved jar is written, replaced or deleted: a download that ends never undoes a sign-in or sign-out.
_jar_lock = threading.Lock()


def site(platform: str) -> Site:
    try:
        return SITES[platform]
    except KeyError:
        raise ValueError(f"Unknown platform: {platform!r}") from None


def belongs(domain: str, platform: str) -> bool:
    """True when a cookie of `domain` belongs to the platform's site."""
    d = (domain or "").lstrip(".").lower()
    return any(d == base or d.endswith("." + base) for base in site(platform).domains)


def _meta_path(cookies_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(cookies_path)), META_NAME)


def read_meta(cookies_path: str) -> dict[str, Any]:
    try:
        with open(_meta_path(cookies_path), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_meta(cookies_path: str, **fields: Any) -> None:
    meta = read_meta(cookies_path)
    meta.update(fields)
    atomic_write_json(_meta_path(cookies_path), meta)


def _clean_field(value: Any) -> str:
    # Tabs and newlines would break the line format; Instagram values never contain them.
    return str(value).replace("\t", " ").replace("\r", "").replace("\n", "")


def format_netscape(cookies: Iterable[dict[str, Any]]) -> str:
    lines = [HEADER, "# Written by Media Saver. Do not share this file: it contains your login.", ""]
    for c in cookies:
        name = _clean_field(c.get("name", ""))
        if not name:
            continue
        domain = _clean_field(c.get("domain") or "")
        if not domain:
            continue
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = _clean_field(c.get("path") or "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        expires = c.get("expires")
        try:
            expires_i = int(float(expires)) if expires not in (None, "") else 0
        except (TypeError, ValueError):
            expires_i = 0
        if expires_i < 0:
            expires_i = 0
        value = _clean_field(c.get("value", ""))
        # The HttpOnly flag has no meaning for CLI downloaders; the plain form is read by every parser.
        lines.append("\t".join([domain, include_sub, path, secure, str(expires_i), name, value]))
    return "\n".join(lines) + "\n"


def write_netscape_cookies(cookies: list[dict[str, Any]], path: str, source: str = "session") -> None:
    """Write cookies (dicts: name, value, domain, path, secure, http_only, expires epoch|None) atomically.

    Also records the source and save time in the sidecar meta and clears a previous "invalid" mark.
    """
    with _jar_lock:
        atomic_write_text(path, format_netscape(cookies))
        write_meta(path, source=source, saved_at=time.time(), invalid=False)


def parse_netscape(text: str) -> list[dict[str, Any]]:
    """Parse cookies.txt text; skips comments and malformed lines. Accepts the #HttpOnly_ prefix."""
    cookies: list[dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip("\r\n")
        http_only = False
        if line.startswith(HTTPONLY_PREFIX):
            line = line[len(HTTPONLY_PREFIX):]
            http_only = True
        elif not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        if len(parts) > 7:  # a value with tabs: keep everything after the name
            parts = parts[:6] + ["\t".join(parts[6:])]
        domain, _sub, path, secure, expires, name, value = parts
        try:
            exp = float(expires) if expires.strip() else 0.0
        except ValueError:
            continue
        cookies.append({
            "domain": domain.strip(),
            "path": path or "/",
            "secure": secure.strip().upper() == "TRUE",
            "http_only": http_only,
            "expires": exp if exp > 0 else None,
            "name": name.strip(),
            "value": value,
        })
    return cookies


def _session_cookie(cookies: list[dict[str, Any]], now: float, platform: str) -> dict[str, Any] | None:
    names = site(platform).session
    for c in cookies:
        if c["name"] in names and c["value"] and belongs(c["domain"], platform):
            exp = c.get("expires")
            if exp is None or exp > now:
                return c
    return None


def _user_id(cookies: list[dict[str, Any]], platform: str) -> str | None:
    name = site(platform).user
    if name is None:
        return None
    for c in cookies:
        if c["name"] == name and belongs(c["domain"], platform) and c["value"]:
            value = urllib.parse.unquote(c["value"]).strip('"')
            if platform == "twitter":  # twid = "u=<id>"
                value = value[2:] if value.startswith("u=") else value
            return value or None
    return None


def logged_out_status(platform: str = "instagram") -> dict[str, Any]:
    return {"platform": platform, "logged_in": False, "user_id": None, "source": None, "saved_at": None}


def read_auth_status(path: str, now: float | None = None, platform: str = "instagram") -> dict[str, Any]:
    """Auth payload for the platform's cookies.txt at `path`: logged_in when one of the site's session cookies is
    set, not expired, and no download marked the session invalid."""
    now = time.time() if now is None else now
    site(platform)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            cookies = parse_netscape(fh.read())
    except OSError:
        return logged_out_status(platform)
    meta = read_meta(path)
    session = _session_cookie(cookies, now, platform)
    if session is None or meta.get("invalid"):
        return logged_out_status(platform)
    saved_at = meta.get("saved_at")
    if not isinstance(saved_at, (int, float)):
        try:
            saved_at = os.path.getmtime(path)
        except OSError:
            saved_at = None
    source = meta.get("source") if meta.get("source") in ("session", "import") else "session"
    return {"platform": platform, "logged_in": True, "user_id": _user_id(cookies, platform), "source": source,
            "saved_at": saved_at}


def has_session(path: str, platform: str = "instagram") -> bool:
    return read_auth_status(path, platform=platform)["logged_in"]


def jar_has_session(path: str, now: float | None = None, platform: str = "instagram") -> bool:
    """True when a cookies.txt (e.g. a per-job copy written back by yt-dlp) still holds a live session cookie."""
    now = time.time() if now is None else now
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return _session_cookie(parse_netscape(fh.read()), now, platform) is not None
    except OSError:
        return False


def read_cookies(path: str) -> list[dict[str, Any]]:
    """The cookies of a jar; empty when it is missing or unreadable."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return parse_netscape(fh.read())
    except OSError:
        return []


def usable_session(cookies: list[dict[str, Any]], platform: str) -> bool:
    """True when yt-dlp would count these cookies as a signed-in account."""
    names = {c["name"] for c in cookies if c["value"] and belongs(c["domain"], platform)}
    return _session_cookie(cookies, time.time(), platform) is not None and names.issuperset(site(platform).needs)


def session_replaced(old: list[dict[str, Any]], new: list[dict[str, Any]], platform: str) -> bool:
    """True when the site has replaced a session cookie since `old` was saved."""
    def values(cookies: list[dict[str, Any]]) -> dict[str, str]:
        return {c["name"]: c["value"] for c in cookies if c["name"] in site(platform).replaced}

    return values(old) != values(new)


def jar_version(path: str) -> int | None:
    """Changes with every write of the jar; None when there is none."""
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def keep_renewed(job_jar: str, path: str, version: int | None, platform: str) -> int | None:
    """Save the cookies the site renewed during a download: yt-dlp wrote them into the job's copy `job_jar` of the
    jar at `path`. Nothing is saved when the jar is no longer the `version` that was copied (a newer sign-in or a
    sign-out wins). The sign-in stays the same one (source, save time). Returns the version the copy now matches."""
    own = [c for c in read_cookies(job_jar) if belongs(c["domain"], platform)]
    if not usable_session(own, platform):
        return version
    with _jar_lock:
        if version is None or jar_version(path) != version:
            return version
        atomic_write_text(path, format_netscape(own))
        return jar_version(path)


def mark_invalid(path: str) -> None:
    """A download proved the saved session dead (the site dropped or refused its session cookie)."""
    if os.path.exists(path):
        write_meta(path, invalid=True)


def validate_cookies_text(text: str, now: float | None = None, platform: str = "instagram") -> list[dict[str, Any]]:
    """Validate user-supplied cookies.txt content; returns the site's cookies or raises ValueError (English)."""
    now = time.time() if now is None else now
    name = site(platform).name
    if not text.strip():
        raise ValueError("The cookies file is empty")
    cookies = parse_netscape(text)
    if not cookies:
        raise ValueError("This is not a cookies file in Netscape format (cookies.txt)")
    own = [c for c in cookies if belongs(c["domain"], platform)]
    if not own:
        raise ValueError(f"The file has no {name} cookies")
    if not any(c["name"] in site(platform).session for c in own):
        raise ValueError(f"The file has no {name} sign-in: sign in to {name} in your browser and export the cookies again")
    if _session_cookie(own, now, platform) is None:
        raise ValueError(f"The {name} session in the file has expired: sign in again and re-export the cookies")
    return own


def import_cookies_file(src: str, dest: str, platform: str = "instagram") -> dict[str, Any]:
    """Validate a user cookies.txt and store the site's cookies at `dest`. Returns Auth."""
    try:
        size = os.path.getsize(src)
    except OSError:
        raise ValueError("Cookies file not found") from None
    if size > MAX_IMPORT_BYTES:
        raise ValueError("The file is too large for cookies.txt")
    try:
        with open(src, "r", encoding="utf-8-sig", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        raise ValueError(f"Could not read the file: {exc.strerror or exc}") from None
    own = validate_cookies_text(text, platform=platform)
    write_netscape_cookies(own, dest, source="import")
    return read_auth_status(dest, platform=platform)


def copy_for_job(src: str, dest: str) -> bool:
    """Per-job copy of the jar (yt-dlp writes the jar back); False when there is no saved jar."""
    if not os.path.exists(src):
        return False
    shutil.copyfile(src, dest)
    return True


def delete_cookies(path: str) -> None:
    with _jar_lock:
        for p in (path, _meta_path(path)):
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
