"""Application entry: single instance, main pywebview window, engine lifecycle.

    python -m app.main [--debug] [--fake] [--ui-dir PATH]

Frozen builds start here through build/entry.py.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
import threading
from pathlib import Path
from typing import Any, Optional

from app import __version__, winutil
from app.bridge import Bridge, EventPump
from app.pageserver import PageServer
from app.core.settings import DEFAULT_SCALE, SCALE_STEPS, normalize_scale

WINDOW_TITLE = "Media Saver"
MUTEX_NAME = "Local\\MediaSaver.SingleInstance"
BACKGROUND = "#0b0d14"
# Window = page area in layout px (CSS px at Scale 100 %): resizable from MIN_SIZE (the size the layout and its
# media queries are designed for) up to the work area, never maximized; START_SIZE is the first launch's size.
START_SIZE = (1180, 780)
MIN_SIZE = (940, 640)
GEOMETRY_SAVE_DELAY = 0.6  # seconds after the last move or size change before the place and size are stored
DISPLAY_SETTLE_DELAY = 0.4  # seconds after a display or work-area change before the window is fitted again
HTTP_PORT_FIRST = 42001  # fixed port keeps the page origin (and its localStorage) stable between launches
HTTP_PORT_TRIES = 40

SHELL_LOGGERS = {"mediasaver.main", "mediasaver.bridge", "mediasaver.login", "mediasaver.winutil", "mediasaver.crash"}

log = logging.getLogger("mediasaver.main")
_keep_alive: list[Any] = []


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="MediaSaver", description="Media Saver")
    parser.add_argument("--debug", action="store_true", help="enable WebView2 dev tools and verbose logging")
    parser.add_argument("--fake", action="store_true", help="use the simulated engine (no network, no core)")
    parser.add_argument("--ui-dir", help="serve the UI from this folder instead of the bundled one")
    return parser.parse_args(argv)


def bundle_root() -> Path:
    """Folder that holds ui/ and the icon: PyInstaller's extraction dir when frozen, the project root otherwise."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


def resolve_ui_index(ui_dir: Optional[str]) -> Path:
    base = Path(ui_dir) if ui_dir else bundle_root() / "ui"
    return base / "index.html"


def resolve_icon() -> Optional[str]:
    for candidate in (bundle_root() / "icon.ico", bundle_root() / "build" / "icon.ico"):
        if candidate.is_file():
            return str(candidate)
    return None


def setup_logging(log_dir: Path, debug: bool) -> None:
    """File log for the shell (core keeps its own app.log). Safe in a windowed exe where sys.stderr is None."""
    # The core logs on the "mediasaver" logger into app.log; the shell's loggers are "mediasaver.main", "mediasaver.bridge", ... so they
    # land there too. shell.log keeps only the shell's own records (plus pywebview's) for easier triage.
    app_logger = logging.getLogger("mediasaver")
    app_logger.setLevel(logging.DEBUG if debug else logging.INFO)
    webview_logger = logging.getLogger("pywebview")
    webview_logger.setLevel(logging.DEBUG if debug else logging.WARNING)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(threadName)s] %(message)s")
    handlers: list[logging.Handler] = []
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_dir / "shell.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8", delay=True
        )
        file_handler.addFilter(lambda record: record.name.split(".")[0] == "pywebview" or record.name in SHELL_LOGGERS)
        handlers.append(file_handler)
    except OSError:
        pass
    if sys.stderr is not None:  # a windowed exe has no stderr
        handlers.append(logging.StreamHandler(sys.stderr))
    for handler in handlers:
        handler.setFormatter(fmt)
        app_logger.addHandler(handler)
        webview_logger.addHandler(handler)

    def _excepthook(exc_type, exc, tb):
        logging.getLogger("mediasaver.crash").critical("unhandled exception", exc_info=(exc_type, exc, tb))

    def _thread_excepthook(args):
        logging.getLogger("mediasaver.crash").critical(
            "unhandled exception in thread %s", getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook


def build_engine(args: argparse.Namespace, pump: EventPump) -> Any:
    if args.fake:
        from app.fake_engine import FakeEngine

        return FakeEngine(pump.emit, __version__)
    from app.core.engine import Engine

    return Engine(pump.emit, __version__, open_folder=winutil.open_path)


def _webview_dir(engine: Any) -> str:
    paths = engine.paths
    folder = getattr(paths, "webview_dir", None) or Path(paths.root) / "webview"
    Path(folder).mkdir(parents=True, exist_ok=True)
    return str(folder)


def main(argv: Optional[list[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "--apply-update":
        # The downloaded exe swaps the installed one and restarts it: no window, no mutex, no engine.
        from app.core.selfupdate import run_apply

        return run_apply(raw[1:])
    args = parse_args(raw)

    mutex = winutil.acquire_single_instance(MUTEX_NAME)
    if mutex is None:
        winutil.bring_window_to_front(WINDOW_TITLE)
        return 0

    index = resolve_ui_index(args.ui_dir)
    if not index.is_file():
        winutil.message_box(WINDOW_TITLE, f"UI file not found:\n{index}", error=True)
        return 2

    pump = EventPump()
    try:
        engine = build_engine(args, pump)
    except Exception as exc:  # noqa: BLE001 - frozen exe has no console; show the reason
        winutil.message_box(WINDOW_TITLE, f"Could not start the app engine:\n{exc}", error=True)
        return 3

    setup_logging(Path(getattr(engine.paths, "logs_dir", None) or Path(engine.paths.root) / "logs"), args.debug)
    log.info("Media Saver %s starting (fake=%s, debug=%s, ui=%s)", __version__, args.fake, args.debug, index)

    # Per-monitor DPI awareness before pywebview's own system-aware call: a move to a monitor of another DPI keeps
    # the page sharp and its layout size (bug of a stretched page on the second monitor).
    winutil.set_per_monitor_dpi_awareness()

    import webview  # imported late: pulls in pythonnet and WinForms

    from app.login import SIGN_IN, LoginController, clear_page_sessions

    # The page server holds its port from here on (a probe that lets the port go leaves it to any program).
    pages = PageServer(index.parent)
    pages.start(HTTP_PORT_FIRST, HTTP_PORT_TRIES)

    bridge = Bridge(engine, pump)
    logins = {platform: LoginController(engine, bridge._toast, platform=platform) for platform in SIGN_IN}
    bridge._set_login_opener(lambda platform: logins[platform].open())
    engine.set_session_renewer(lambda platform, cancel: logins[platform].renew(cancel))

    # The first place and size, so the form opens about where it ends up; the frame sets it exactly once shown.
    _, rect, monitor = winutil.start_layout(_setting(engine, "window"), winutil.list_monitors(),
                                            _setting_scale(engine), SCALE_STEPS, MIN_SIZE, START_SIZE)
    first_scale = monitor.scale if monitor else 1.0
    window = webview.create_window(
        WINDOW_TITLE,
        url=pages.url,
        js_api=bridge,
        width=int(rect[2] / first_scale),
        height=int(rect[3] / first_scale),
        x=int(rect[0] / first_scale),
        y=int(rect[1] / first_scale),
        frameless=True,
        easy_drag=False,
        # resizable=False keeps WS_MAXIMIZEBOX out of the WinForms style; the frame adds the sizing border itself
        resizable=False,
        shadow=True,
        text_select=True,  # the UI decides where selection is allowed; pywebview's global user-select:none is off
        background_color=BACKGROUND,
    )
    bridge._attach_window(window)
    bridge._set_logout_hook(lambda: clear_page_sessions(window))

    started = threading.Event()

    def on_loaded() -> None:
        if not started.is_set():
            started.set()
            engine.start()

    def on_closing() -> None:
        bridge._shutdown()  # stores a pending window place first

    def on_shown() -> None:
        _setup_native_window(window, bridge)

    window.events.loaded += on_loaded
    window.events.closing += on_closing
    window.events.shown += on_shown

    try:
        webview.start(
            gui="edgechromium",
            debug=args.debug,
            private_mode=False,
            storage_path=_webview_dir(engine),
            icon=resolve_icon(),
        )
    finally:
        bridge._shutdown()
        pages.stop()
        log.info("Media Saver stopped")
        logging.shutdown()
    # Non-daemon .NET / WebView2 helper threads can keep the process alive after the last window is gone.
    os._exit(0)


def _setting(engine: Any, key: str, default: Any = None) -> Any:
    try:
        return engine.get_settings().get(key, default)
    except Exception:  # noqa: BLE001
        log.exception("cannot read setting %s", key)
        return default


def _setting_scale(engine: Any) -> int:
    return normalize_scale(_setting(engine, "ui_scale", DEFAULT_SCALE))


class WindowFrame:
    """The resizable window around the page: its place and size at start, the Scale setting (WebView2 zoom factor
    and window size), the Scale steps that fit the screen, the hand-over of title-bar presses to the system, and the
    stored place and size. Native calls run on the UI thread; `apply_scale`, `begin_drag`, `fitting_scales` and
    `save_now` may be called from any thread.

    `stored` is the user's Scale step (Settings.ui_scale), never rewritten here; `percent` is the step applied in
    this session: the largest one up to `stored` whose minimum window fits the monitor the window is on, decided at
    start and again after a move to another monitor, a DPI change and a display or work-area change."""

    def __init__(self, window: Any, hook: winutil.ResizableHook, engine: Any, bridge: Bridge) -> None:
        self._window = window
        self._hook = hook
        self._engine = engine
        self._bridge = bridge
        self.stored = DEFAULT_SCALE
        self.percent = DEFAULT_SCALE
        self._fitting = list(SCALE_STEPS)
        self._lock = threading.Lock()
        self._pending: Optional[dict] = None
        self._timer: Optional[threading.Timer] = None
        self._display_timer: Optional[threading.Timer] = None
        self._ready = False  # no geometry is stored before the first place is set
        self._fitting_now = False  # inside _fit: the moves it makes report back through on_settled
        hook.on_settled = self._on_settled
        hook.on_dpi = self._on_dpi
        hook.on_display = self._on_display

    # -- any thread
    def fitting_scales(self) -> list[int]:
        return list(self._fitting)

    def apply_scale(self, percent: int) -> None:
        _on_ui_thread(self._window, lambda: self._apply_scale(int(percent)))

    def begin_drag(self, part: str) -> None:
        hwnd = self._hook.hwnd
        _on_ui_thread(self._window, lambda: winutil.begin_native_drag(hwnd, part), wait=False)

    def save_now(self) -> None:
        with self._lock:
            for timer in (self._timer, self._display_timer):
                if timer is not None:
                    timer.cancel()
            self._timer = self._display_timer = None
        self._store()

    # -- UI thread
    def restore(self, saved: Optional[dict], stored: int) -> None:
        """Open at the stored place and size (or the start size, centred), on a connected monitor, at the largest
        Scale step up to the stored one whose minimum window fits that monitor; the stored step stays as it is."""
        step, rect, monitor = winutil.start_layout(saved, winutil.list_monitors(), stored, SCALE_STEPS, MIN_SIZE,
                                                   START_SIZE)
        self.stored = stored
        self._set_step(step)
        if monitor is not None and abs(monitor.scale - self._hook.scale) > 1e-6:
            # Reach the monitor first: its WM_DPICHANGED is handled before the exact size is set.
            self._move_to(rect[0], rect[1])
        self._place(rect)
        self._ready = True
        self._refresh_fitting()
        if step != stored:
            log.info("Scale %s%% does not fit this screen; %s%% is used while the window is there", stored, step)
        log.info("window opens at %s physical (page %s layout px) at %s%%, dpi scale %.2f", rect,
                 winutil.layout_size(rect[2:], self._hook.zoom, self._hook.scale), step, self._hook.scale)

    def _set_step(self, step: int) -> None:
        self.percent = step
        self._hook.zoom = step / 100.0
        winutil.set_zoom_factor(self._window, self._hook.zoom)

    def _apply_scale(self, percent: int) -> None:
        """A Scale change by the user (a step that fits, set_scale): it becomes the stored and the applied step; the
        window grows or shrinks by the ratio of the steps around its centre (the page keeps its layout size), clamped
        to the work area and the new minimum."""
        old_zoom = self._hook.zoom or 1.0
        self.stored = percent
        current = self._hook.client_rect()
        self._set_step(percent)
        if current is not None:
            monitor = winutil.window_monitor(self._hook.hwnd)
            rect = winutil.scaled_rect(current, self._hook.zoom / old_zoom, monitor.work if monitor else None,
                                       self._hook.min_client_px())
            self._place(rect)
            log.info("Scale %s%%: page %s -> %s physical", percent, current, rect)
        self._refresh_fitting()

    def _fit(self, fit_place: bool) -> None:
        """Apply the step and the rect session_layout gives for the monitor the window is on now (never inside a
        move or size loop: its end decides)."""
        if not self._ready or self._fitting_now or not self._hook.is_normal() or self._hook.is_sizing():
            return
        rect = self._hook.client_rect()
        if rect is None:
            return
        monitor = winutil.window_monitor(self._hook.hwnd)
        step, target = winutil.session_layout(self.stored, self.percent, rect, monitor, SCALE_STEPS, MIN_SIZE,
                                              fit_place)
        self._fitting_now = True
        try:
            if step != self.percent:
                log.info("Scale %s%% on this screen (stored %s%%)", step, self.stored)
                self._set_step(step)
            if tuple(target) != tuple(rect):
                self._place(target)
                log.info("window fitted to its screen: page %s -> %s physical", rect, target)
        finally:
            self._fitting_now = False

    def _move_to(self, x: int, y: int) -> None:
        wx, wy, _, _ = self._hook.window_rect_for((x, y, 0, 0))
        self._window.native.Location = _point(wx, wy)

    def _place(self, rect: tuple[int, int, int, int]) -> None:
        self._hook.set_client_rect(rect, apply=self._window.native.SetBounds)

    def _refresh_fitting(self) -> None:
        monitor = winutil.window_monitor(self._hook.hwnd)
        self._fitting = winutil.fitting_scales(SCALE_STEPS, MIN_SIZE, monitor)
        self._bridge._on_window_state(scales=self._fitting, scale=self.percent)

    def _on_settled(self) -> None:
        """The end of a move or size loop, or a place or size set by code: fit the window to its monitor (a move
        to another monitor may change the step) and store the geometry soon."""
        if not self._ready or not self._hook.is_normal():
            return
        self._fit(fit_place=False)
        rect = self._hook.client_rect()
        if rect is None:
            return
        width, height = winutil.layout_size(rect[2:], self._hook.zoom, self._hook.scale)
        value = {"x": rect[0], "y": rect[1], "width": width, "height": height}
        with self._lock:
            self._pending = value
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(GEOMETRY_SAVE_DELAY, self._store)
            self._timer.daemon = True
            self._timer.start()
        self._refresh_fitting()

    def _on_dpi(self) -> None:
        """A DPI change: during a drag the end of the move decides (on_settled); otherwise (a keyboard move, a
        changed display scale) the window is fitted at once."""
        self._fit(fit_place=True)
        self._refresh_fitting()

    def _on_display(self) -> None:
        """A display or work-area change: the system may still be moving windows and the taskbar, so the fit runs
        on the UI thread once that settles."""
        def later() -> None:
            with self._lock:
                self._display_timer = None
            _on_ui_thread(self._window, self._after_display, wait=False)

        with self._lock:
            if self._display_timer is not None:
                self._display_timer.cancel()
            self._display_timer = threading.Timer(DISPLAY_SETTLE_DELAY, later)
            self._display_timer.daemon = True
            self._display_timer.start()

    def _after_display(self) -> None:
        self._fit(fit_place=True)
        self._refresh_fitting()

    def _store(self) -> None:
        with self._lock:
            value, self._pending, self._timer = self._pending, None, None
        if value is None:
            return
        try:
            self._engine.set_settings({"window": value})
        except Exception:  # noqa: BLE001 - a lost place is not worth an error on screen
            log.exception("window place could not be stored")


def _point(x: int, y: int) -> Any:
    from System.Drawing import Point  # pythonnet

    return Point(int(x), int(y))


def _on_ui_thread(window: Any, fn, wait: bool = True) -> None:
    """Run `fn` on the WinForms UI thread (pywebview calls event handlers and API methods on worker threads), once:
    its error reaches the caller. `wait=False` queues it and returns at once; a queued call that fails is logged,
    since nothing waits for it. Without a UI thread to hand it to (no form yet, or already on it) it runs here."""
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as error:  # noqa: BLE001 - carried back to the caller's thread
            outcome["error"] = error

    def posted() -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 - an exception must not reach the WinForms message loop
            log.exception("a queued window update failed")

    native = getattr(window, "native", None)
    try:
        if native is not None and native.InvokeRequired:
            from System import Action  # pythonnet

            if not wait:
                native.BeginInvoke(Action(posted))
                return
            native.Invoke(Action(run))
    except Exception:  # noqa: BLE001 - the hand-off itself failed, before `fn` ran
        log.debug("UI-thread invoke failed; running directly", exc_info=True)
    if not outcome:
        run()
    if "error" in outcome:
        raise outcome["error"]


def _setup_native_window(window: Any, bridge: Bridge) -> None:
    """After the form is shown: the sizing border and the minimum size, no maximize, the stored place and size at
    the saved Scale, DWM corners and border colour, focus tracking. The place, size and zoom are set on the UI thread
    before the page shows anything (the page waits for the bridge)."""
    native = window.native
    if native is None:
        return
    engine = bridge._engine
    try:
        hwnd = int(native.Handle.ToInt64())
        winutil.set_rounded_corners(hwnd)
        winutil.set_border_color(hwnd, BACKGROUND)
        hook = winutil.ResizableHook(hwnd, MIN_SIZE)
        if hook.install():
            _keep_alive.append(hook)  # the ctypes callback must outlive the window
            frame = WindowFrame(window, hook, engine, bridge)
            _on_ui_thread(window, lambda: frame.restore(_setting(engine, "window"), _setting_scale(engine)))
            bridge._set_window_frame(frame)
        else:
            log.warning("window hook was not installed")
    except Exception:  # noqa: BLE001
        log.exception("DWM / window setup failed")
    try:
        native.Activated += lambda *_: bridge._on_window_state(focused=True)
        native.Deactivate += lambda *_: bridge._on_window_state(focused=False)
    except Exception:  # noqa: BLE001
        log.exception("focus tracking unavailable")


if __name__ == "__main__":
    sys.exit(main())
