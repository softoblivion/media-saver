"""The page over HTTP on this machine: `http://127.0.0.1:<port>/` (docs/BRIDGE_API.md section 1).

ES modules do not load from `file://`, so the UI folder is served by a small server of this process. It takes the
first free port of the app's fixed range and holds it from that moment until `stop()`, bound for this process
alone, so no other program can take it before the window loads the page. A fixed range keeps the page's origin, and
with it `localStorage`, the same between launches.

Every answer says `Cache-Control: no-cache` with a content ETag: a reload after an update asks again and an
unchanged file costs a 304. Read only: GET and HEAD of files inside the folder, asked for under this machine's own
address.
"""

from __future__ import annotations

import hashlib
import logging
import os
import socket
import socketserver
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path

log = logging.getLogger("mediasaver.pageserver")

HOST = "127.0.0.1"
PAGE = "index.html"
TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".json": "application/json", ".map": "application/json", ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif", ".ico": "image/x-icon",
    ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf", ".wasm": "application/wasm",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".mp4": "video/mp4", ".webm": "video/webm",
}


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = False  # with it Windows lets a second program bind the same port
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64

    def server_bind(self) -> None:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:  # Windows: nobody else binds this port while it is held
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()

    def handle_error(self, request, client_address) -> None:
        log.debug("a page request failed", exc_info=True)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "page"
    sys_version = ""
    timeout = 30  # an idle keep-alive connection gives its thread back

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - the name of the base class
        log.debug("page %s", format % args)

    def _answer(self, status: int, headers: list[tuple[str, str]], body: bytes = b"") -> None:
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _plain(self, status: int, text: str, extra: tuple[tuple[str, str], ...] = ()) -> None:
        self._answer(status, [("Content-Type", "text/plain; charset=utf-8"), ("Cache-Control", "no-store"),
                              *extra], text.encode("utf-8"))

    def _refuse(self) -> None:
        length = self.headers.get("Content-Length")
        if length and length.isdigit():
            self.rfile.read(min(int(length), 1 << 20))  # keep the connection readable for the next request
        self._plain(405, "method not allowed", (("Allow", "GET, HEAD"),))

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        page: PageServer = self.server.page  # type: ignore[attr-defined]
        if not page.host_allowed(self.headers.get("Host", "")):
            self._plain(403, "forbidden")
            return
        file = page.resolve(urllib.parse.unquote(urllib.parse.urlsplit(self.path).path))
        if file is None:
            self._plain(404, "not found")
            return
        try:
            body = file.read_bytes()
        except OSError:
            self._plain(404, "not found")
            return
        etag = '"' + hashlib.sha1(body).hexdigest() + '"'
        head = [("Cache-Control", "no-cache"), ("ETag", etag)]
        if self.headers.get("If-None-Match") == etag:
            self._answer(304, head)
            return
        content_type = TYPES.get(file.suffix.lower(), "application/octet-stream")
        self._answer(200, [*head, ("Content-Type", content_type)], body)


class PageServer:
    """Serves the UI folder `root` on the first free port of a range."""

    def __init__(self, root: str | os.PathLike) -> None:
        self.root = Path(root).resolve()
        self.port = 0
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    def start(self, first_port: int, count: int = 20) -> int:
        """Bind the first free port of `first_port` .. `first_port + count - 1` and serve from it; the port is held
        from here on. When the whole range is taken, a port the system picks is used (the page then starts with an
        empty `localStorage` for this run); `first_port` 0 asks for such a port at once. Returns the port. Raises
        OSError when nothing can be bound."""
        if self._server is not None:
            return self.port
        server = None
        for port in ([*range(first_port, first_port + count), 0] if first_port else [0]):
            try:
                server = _Server((HOST, port), _Handler)
                break
            except OSError:
                continue
        if server is None:
            raise OSError(f"no local port could be bound ({first_port} to {first_port + count - 1})")
        self.port = server.server_address[1]
        if first_port and not first_port <= self.port < first_port + count:
            log.warning("ports %s to %s are taken; the page is served from %s", first_port,
                        first_port + count - 1, self.port)
        server.page = self  # type: ignore[attr-defined]
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                                        name="page-server", daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(2)

    @property
    def url(self) -> str:
        """The address the window opens (the page itself)."""
        return f"http://{HOST}:{self.port}/"

    def host_allowed(self, host: str) -> bool:
        """Only requests made to this machine's own address are answered (a page of another site that reaches this
        port through a name of its own is refused)."""
        return host in (f"{HOST}:{self.port}", f"localhost:{self.port}")

    def resolve(self, path: str) -> Path | None:
        """The file a request path names, or None: inside the folder, an existing file; `/` is the page."""
        rel = path.lstrip("/") or PAGE
        if "\\" in rel or ":" in rel or "\0" in rel:
            return None
        try:
            file = (self.root / rel).resolve()
        except (OSError, ValueError):
            return None
        if self.root not in file.parents or not file.is_file():
            return None
        return file
