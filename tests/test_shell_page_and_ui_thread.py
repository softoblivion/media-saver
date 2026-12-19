"""The shell's page server and its hand-off to the UI thread (audit defects D4 and D5).

D4: the port of the page is held from the moment it is chosen, so no other program can take it before the window
loads the page. D5: a function handed to the UI thread that raises runs once, and its error reaches the caller.
"""

import http.client
import os
import shutil
import socket
import sys
import tempfile
import types
import unittest
from unittest import mock

from app import main
from app.pageserver import PageServer


class FakeNative:
    """The WinForms form as `_on_ui_thread` sees it: Invoke runs the action at once and lets its error out, as
    .NET's Control.Invoke does; BeginInvoke queues it."""

    InvokeRequired = True

    def __init__(self):
        self.invoked = 0
        self.posted = []

    def Invoke(self, action):
        self.invoked += 1
        action()

    def BeginInvoke(self, action):
        self.posted.append(action)


class UiThreadTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(sys.modules, {"System": types.SimpleNamespace(Action=lambda fn: fn)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.window = types.SimpleNamespace(native=FakeNative())

    def test_a_failing_call_runs_once_and_its_error_reaches_the_caller(self):
        calls = []

        def boom():
            calls.append(1)
            raise ValueError("no")

        with self.assertRaises(ValueError):
            main._on_ui_thread(self.window, boom)
        self.assertEqual(calls, [1])
        self.assertEqual(self.window.native.invoked, 1)

    def test_a_call_that_works_runs_once_on_the_ui_thread(self):
        calls = []
        main._on_ui_thread(self.window, lambda: calls.append(1))
        self.assertEqual((calls, self.window.native.invoked), ([1], 1))

    def test_a_queued_call_that_fails_is_logged_not_raised(self):
        calls = []

        def boom():
            calls.append(1)
            raise ValueError("no")

        main._on_ui_thread(self.window, boom, wait=False)
        self.assertEqual(calls, [])
        with self.assertLogs("mediasaver.main", level="ERROR"):
            self.window.native.posted[0]()  # what the message loop does later
        self.assertEqual(calls, [1])

    def test_without_a_ui_thread_the_call_runs_here(self):
        calls = []
        main._on_ui_thread(types.SimpleNamespace(native=None), lambda: calls.append(1))
        self.assertEqual(calls, [1])


class PageServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ms_page_")
        self.ui = os.path.join(self.tmp, "ui")
        os.makedirs(os.path.join(self.ui, "js"))
        with open(os.path.join(self.ui, "index.html"), "w", encoding="utf-8") as fh:
            fh.write("<!doctype html><title>page</title>")
        with open(os.path.join(self.ui, "js", "api.js"), "w", encoding="utf-8") as fh:
            fh.write("export const x = 1;\n")
        with open(os.path.join(self.tmp, "secret.txt"), "w", encoding="utf-8") as fh:
            fh.write("outside")
        self.server = PageServer(self.ui)
        self.addCleanup(self.server.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def get(self, path, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
        conn.putrequest("GET", path, skip_host=True)
        conn.putheader("Host", host or f"127.0.0.1:{self.server.port}")
        conn.endheaders()
        res = conn.getresponse()
        body = res.read()
        conn.close()
        return res, body

    def test_the_port_is_held_from_the_moment_it_is_chosen(self):
        port = self.server.start(0)
        for reuse in (False, True):
            with self.subTest(reuse=reuse), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as other:
                if reuse:
                    other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with self.assertRaises(OSError):
                    other.bind(("127.0.0.1", port))

    def test_the_next_port_of_the_range_is_taken_when_one_is_busy(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
            busy.bind(("127.0.0.1", 0))
            first = busy.getsockname()[1]
            port = self.server.start(first, 5)
        self.assertNotEqual(port, first)
        self.assertEqual(self.server.url, f"http://127.0.0.1:{port}/")

    def test_the_page_and_its_modules_are_served(self):
        self.server.start(0)
        res, body = self.get("/?mock=1")
        self.assertEqual((res.status, res.getheader("Content-Type")), (200, "text/html; charset=utf-8"))
        self.assertIn(b"<title>page</title>", body)
        res, body = self.get("/js/api.js")
        self.assertEqual((res.status, res.getheader("Content-Type")), (200, "text/javascript; charset=utf-8"))
        self.assertEqual(res.getheader("Cache-Control"), "no-cache")

    def test_nothing_outside_the_folder_and_no_other_host(self):
        self.server.start(0)
        for path in ("/../secret.txt", "/%2e%2e/secret.txt", "/js/../../secret.txt", "/missing.js"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0].status, 404)
        self.assertEqual(self.get("/", host="evil.example:80")[0].status, 403)

    def test_the_shell_no_longer_probes_a_port_it_does_not_hold(self):
        self.assertFalse(hasattr(main, "pick_http_port"))


if __name__ == "__main__":
    unittest.main()
