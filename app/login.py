"""Sign-in windows of Instagram, YouTube, TikTok and X (docs/ARCHITECTURE.md section 5.6).

A second pywebview window shows the site's real sign-in page; the user types the credentials there. This module
only polls the window's cookie jar until one of the site's session cookies appears (`app.core.auth.SITES`), then
hands all cookies of the site's domains to `app.core.auth.write_netscape_cookies` (the platform's own jar), tells
the engine to reload that sign-in and closes the window. It never sees or stores the password.

YouTube replaces the cookies of a live session, so a saved jar goes stale while the window's browser profile stays
signed in. `LoginController.renew` then opens the same page in a hidden window and saves the cookies as they are now.

HttpOnly finding (verified on pywebview 6.2.1, edgechromium): `window.get_cookies()` goes through the WebView2
CookieManager and does return HttpOnly cookies (`sessionid` is HttpOnly), so no extra native access is needed. It
returns the cookies of the page the window shows now, so a sign-in that starts on another domain (Google's for
YouTube) is seen once the window is back on the site.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from typing import Any, Callable, Iterable, Optional

from app.core import auth as authmod

log = logging.getLogger("mediasaver.login")

# Window title and the page it opens, per platform. YouTube signs in on Google's page, which returns to YouTube.
SIGN_IN = {
    "instagram": ("Sign in to Instagram", "https://www.instagram.com/accounts/login/"),
    "youtube": ("Sign in to YouTube",
                "https://accounts.google.com/ServiceLogin?service=youtube&uilel=3&passive=true&hl=en&continue="
                "https%3A%2F%2Fwww.youtube.com%2Fsignin%3Faction_handle_signin%3Dtrue%26app%3Ddesktop%26hl%3Den"
                "%26next%3Dhttps%253A%252F%252Fwww.youtube.com%252F"),
    "tiktok": ("Sign in to TikTok", "https://www.tiktok.com/login"),
    "twitter": ("Sign in to X", "https://x.com/i/flow/login"),
}
POLL_INTERVAL = 1.5
POLL_TIMEOUT = 20 * 60  # give up after 20 minutes without a session
RENEW_INTERVAL = 0.5
RENEW_TIMEOUT = 25.0     # a signed-out profile stays on the sign-in page: the renewal gives up
RENEW_SAME_AFTER = 10.0  # the page has not replaced the cookies by then: they are taken as they are
RENEW_GRACE = 5.0        # on top of the timeout, for a window that no longer answers
# A page of the site without scripts, where the cookies are read: nothing on it replaces them once more (the way
# yt-dlp's wiki describes for exporting YouTube cookies).
QUIET_PAGE = {"youtube": "https://www.youtube.com/robots.txt"}


def _parse_expires(raw: Any) -> Optional[float]:
    """Epoch seconds, or None for session cookies (WebView2 reports year 0001 for those)."""
    if not raw:
        return None
    text = str(raw)
    # email.utils reads the year "0001" as 2001, so reject the .NET "not set" date before parsing.
    year = re.search(r"(\d{4})\s+\d\d:\d\d:\d\d", text)
    if year and int(year.group(1)) < 1971:
        return None
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if moment.year < 1971:
        return None
    return moment.timestamp()


def cookies_to_dicts(jar: Iterable[Any], platform: str = "instagram") -> list[dict]:
    """Convert pywebview's `get_cookies()` result (SimpleCookie objects) to the dicts auth.write_netscape_cookies takes.

    Only the cookies of the platform's domains are kept. Dict keys: name, value, domain, path, secure, http_only,
    expires.
    """
    out: list[dict] = []
    for item in jar:
        if not isinstance(item, SimpleCookie):
            continue
        for name, morsel in item.items():
            domain = morsel["domain"] or ""
            if not authmod.belongs(domain, platform):
                continue
            out.append(
                {
                    "name": name,
                    "value": morsel.value,
                    "domain": domain,
                    "path": morsel["path"] or "/",
                    "secure": bool(morsel["secure"]),
                    "http_only": bool(morsel["httponly"]),
                    "expires": _parse_expires(morsel["expires"]),
                }
            )
    return out


def has_session(cookies: Iterable[dict], platform: str = "instagram") -> bool:
    names = authmod.site(platform).session
    return any(c["name"] in names and c["value"] and authmod.belongs(c["domain"], platform) for c in cookies)


def clear_page_sessions(main_window: Any) -> None:
    """Forget the sites' page sessions of the WebView2 profile (called on a sign-out). WebView2 keeps one cookie
    store for every window, and pywebview clears all of it; the saved jars of every platform stay."""
    try:
        main_window.clear_cookies()
    except Exception:  # noqa: BLE001
        log.debug("clear_cookies failed", exc_info=True)


def default_cookie_writer(cookies: list[dict], path: Any) -> None:
    authmod.write_netscape_cookies(cookies, path)


class LoginController:
    """Owns at most one sign-in window of its platform at a time."""

    def __init__(
        self,
        engine: Any,
        toast: Callable[[str, str], None],
        platform: str = "instagram",
        create_window: Optional[Callable[..., Any]] = None,
        cookie_writer: Callable[[list[dict], Any], None] = default_cookie_writer,
        poll_interval: float = POLL_INTERVAL,
        background_color: str = "#0b0d14",
        renew_timeout: float = RENEW_TIMEOUT,
        renew_same_after: float = RENEW_SAME_AFTER,
    ) -> None:
        if platform not in SIGN_IN:
            raise ValueError(f"Unknown platform: {platform!r}")
        self.platform = platform
        self._engine = engine
        self._toast = toast
        self._create_window = create_window
        self._write = cookie_writer
        self._interval = poll_interval
        self._renew_timeout = renew_timeout
        self._renew_same_after = renew_same_after
        self._bg = background_color
        self._lock = threading.Lock()
        self._window: Any = None
        self._closed = threading.Event()
        self._poller: Optional[threading.Thread] = None

    # -- public entry points
    def open(self) -> None:
        """Open the login window, or bring the existing one to front."""
        with self._lock:
            window = self._window
            if window is not None and not self._closed.is_set():
                try:
                    window.restore()
                    window.show()
                except Exception:  # noqa: BLE001
                    log.debug("cannot raise login window", exc_info=True)
                return
            self._closed = threading.Event()
            window = self._new_window()
            self._window = window
            closed = self._closed
            window.events.closed += lambda *_: closed.set()
            window.events.loaded += self._on_loaded

    def _new_window(self, **options: Any) -> Any:
        factory = self._create_window
        if factory is None:
            import webview

            factory = webview.create_window
        title, url = SIGN_IN[self.platform]
        return factory(
            title,
            url,
            width=480,
            height=760,
            min_size=(420, 560),
            resizable=True,
            background_color=self._bg,
            text_select=True,
            **options,
        )

    def renew(self, cancel: threading.Event) -> bool:
        """Save the session's current cookies from the browser profile through a window that is never shown. False
        when the profile is signed out, the user has the sign-in window open, or `cancel` is set. Called from a
        download's thread; the window is driven by a thread of its own, so one that stops answering (or waits for
        the UI thread while the app closes) never holds the download."""
        with self._lock:
            if self._window is not None and not self._closed.is_set():
                return False
        stop, done = threading.Event(), threading.Event()
        saved: list[bool] = []

        def run() -> None:
            try:
                saved.append(self._renew(stop))
            except Exception:  # noqa: BLE001
                log.exception("renewing the %s session failed", authmod.site(self.platform).name)
            finally:
                done.set()

        threading.Thread(target=run, name=f"login-renew-{self.platform}", daemon=True).start()
        deadline = time.monotonic() + self._renew_timeout + RENEW_GRACE
        while not done.wait(0.05):
            if cancel.is_set() or time.monotonic() > deadline:
                stop.set()
                return False
        return saved == [True]

    def _renew(self, stop: threading.Event) -> bool:
        path = self._engine.paths.cookies_file_for(self.platform)
        window = self._new_window(hidden=True, focus=False)
        try:
            cookies = self._current_cookies(window, authmod.read_cookies(path), stop)
            # no jar any more: the user signed out meanwhile
            if cookies is None or stop.is_set() or authmod.jar_version(path) is None:
                return False
            self._write(cookies, path)
        finally:
            try:
                window.destroy()
            except Exception:  # noqa: BLE001
                log.debug("destroy renewal window failed", exc_info=True)
        self._engine.reload_auth(self.platform)
        return True

    def _current_cookies(self, window: Any, old: list[dict], stop: threading.Event) -> Optional[list[dict]]:
        """The session's cookies once the page has replaced the `old` ones; None when it shows no session."""
        started = time.monotonic()
        quiet = QUIET_PAGE.get(self.platform)
        while not stop.wait(min(self._interval, RENEW_INTERVAL)):
            waited = time.monotonic() - started
            if waited > self._renew_timeout:
                return None
            if not window.events.loaded.is_set():
                continue
            try:
                cookies = cookies_to_dicts(window.get_cookies(), self.platform)
            except Exception:  # noqa: BLE001 - the window might be navigating
                log.debug("get_cookies failed", exc_info=True)
                continue
            if not authmod.usable_session(cookies, self.platform):
                continue
            if quiet is None:
                return cookies
            if waited < self._renew_same_after and not authmod.session_replaced(old, cookies, self.platform):
                continue
            window.load_url(quiet)
            quiet = None  # read once more when that page is there
        return None

    # -- polling
    def _on_loaded(self, *_: Any) -> None:
        with self._lock:
            if self._poller is not None and self._poller.is_alive():
                return
            self._poller = threading.Thread(target=self._poll, args=(self._window, self._closed),
                                            name=f"login-poll-{self.platform}", daemon=True)
            self._poller.start()

    def _poll(self, window: Any, closed: threading.Event) -> None:
        deadline = time.monotonic() + POLL_TIMEOUT
        while not closed.is_set() and time.monotonic() < deadline:
            time.sleep(self._interval)
            if closed.is_set():
                return
            try:
                cookies = cookies_to_dicts(window.get_cookies(), self.platform)
            except Exception:  # noqa: BLE001 - window might be navigating or closing
                log.debug("get_cookies failed", exc_info=True)
                continue
            if has_session(cookies, self.platform):
                self._finish(window, cookies, closed)
                return

    def _finish(self, window: Any, cookies: list[dict], closed: threading.Event) -> None:
        name = authmod.site(self.platform).name
        try:
            self._write(cookies, self._engine.paths.cookies_file_for(self.platform))
            self._engine.reload_auth(self.platform)
        except Exception:  # noqa: BLE001
            log.exception("saving the %s session failed", name)
            self._toast("error", f"Could not save the {name} session. See the log for details.")
            return
        self._toast("success", f"Signed in. {name} session saved.")
        closed.set()
        try:
            window.destroy()
        except Exception:  # noqa: BLE001
            log.debug("destroy login window failed", exc_info=True)
