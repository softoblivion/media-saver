"""Sign-in per platform: the saved sessions of Instagram, YouTube, TikTok and X (auth files, the auth ladder,
messages, the pipeline with a scripted runner and the engine facade). No network."""
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core_fakes import X_INFO, YT_BOT, YT_INFO, CoreTestBase, ScriptedRunner  # noqa: E402

from app.core import auth  # noqa: E402
from app.core import settings as S  # noqa: E402
from app.core.downloader import (Failure, ProcessResult, Rung, can_login_for, classify_error, message_for,  # noqa: E402
                                 pick_final_error, plan_ladder)
from app.core.paths import AppPaths  # noqa: E402

FAR = time.time() + 3600 * 24 * 300
ANON, SESS, BROW = Rung("yt-dlp", "anonymous"), Rung("yt-dlp", "session"), Rung("yt-dlp", "browser")
GDL = Rung("gallery-dl", "session")

YT_URL = "https://www.youtube.com/watch?v=aqz-KE-bpKQ"
X_URL = "https://x.com/oshtru/status/1577855540407197696"
X_ID = "1577855540407197696"
X_NSFW = ("ERROR: [twitter] 1000000000000000001: NSFW tweet requires authentication. Use --cookies-from-browser or "
          "--cookies for the authentication")

# yt-dlp's own texts (cookies.py and the YouTube extractor, 2026)
CHROME_LOCKED = ("ERROR: Could not copy Chrome cookie database. See  https://github.com/yt-dlp/yt-dlp/issues/7271  "
                 "for more info")
DPAPI = ("WARNING: Failed to decrypt with DPAPI. See  https://github.com/yt-dlp/yt-dlp/issues/10927  for more info\n"
         "ERROR: 'NoneType' object has no attribute 'decode'")
FIREFOX_MISSING = ("ERROR: could not find firefox cookies database in "
                   "C:\\Users\\u\\AppData\\Roaming\\Mozilla\\Firefox\\Profiles")
YT_REJECTED = ("WARNING: [youtube] The provided YouTube account cookies are no longer valid. They have likely been "
               "rotated in the browser as a security measure. For tips on how to effectively export YouTube cookies, "
               "refer to  https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies  .\n" + YT_BOT)


def cookie(name: str, value: str, domain: str, expires: float | None = FAR) -> dict:
    return {"name": name, "value": value, "domain": domain, "path": "/", "secure": True, "http_only": True,
            "expires": expires}


YT_SIGNED_IN = [cookie("SAPISID", "aBc/dEf", ".youtube.com"), cookie("__Secure-3PAPISID", "aBc/dEf", ".youtube.com"),
                cookie("LOGIN_INFO", "AFmmF2sw", ".youtube.com"), cookie("PREF", "f6=40000000", ".youtube.com")]
YT_SIGNED_OUT = [cookie("VISITOR_INFO1_LIVE", "v", ".youtube.com"), cookie("YSC", "y", ".youtube.com", None)]
TT_SIGNED_IN = [cookie("sessionid", "tt1", ".tiktok.com"), cookie("tt_csrf_token", "t", ".tiktok.com", None)]
X_SIGNED_IN = [cookie("auth_token", "a1", ".x.com"), cookie("ct0", "c1", ".x.com"),
               cookie("twid", "u%3D1577855540", ".x.com")]
IG_SIGNED_IN = [cookie("sessionid", "ig1", ".instagram.com"), cookie("ds_user_id", "42", ".instagram.com")]


class SessionFilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ms_accounts_")
        self.paths = AppPaths(os.path.join(self.tmp, "home"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_each_platform_has_its_own_file(self):
        self.assertEqual(self.paths.cookies_file_for("instagram"), self.paths.cookies_file)
        files = {p: self.paths.cookies_file_for(p) for p in S.PLATFORMS}
        self.assertEqual(len(set(files.values())), 4)
        for p in ("youtube", "tiktok", "twitter"):
            self.assertEqual(files[p], os.path.join(self.paths.auth_dir, p, "cookies.txt"))
            self.assertTrue(os.path.isdir(os.path.dirname(files[p])))
        with self.assertRaises(ValueError):
            self.paths.cookies_file_for("vimeo")

    def test_youtube_session_is_read_from_its_own_file(self):
        jar = self.paths.cookies_file_for("youtube")
        auth.write_netscape_cookies(YT_SIGNED_IN, jar)
        st = auth.read_auth_status(jar, platform="youtube")
        self.assertEqual(set(st), {"platform", "logged_in", "user_id", "source", "saved_at"})
        self.assertEqual((st["platform"], st["logged_in"], st["user_id"], st["source"]),
                         ("youtube", True, None, "session"))
        self.assertTrue(auth.has_session(jar, "youtube"))
        ig = auth.read_auth_status(self.paths.cookies_file)
        self.assertEqual((ig["platform"], ig["logged_in"]), ("instagram", False))

    def test_a_session_counts_only_on_its_own_site(self):
        cases = [("youtube", YT_SIGNED_IN, True, None), ("youtube", YT_SIGNED_OUT, False, None),
                 ("tiktok", TT_SIGNED_IN, True, None), ("twitter", X_SIGNED_IN, True, "1577855540"),
                 ("instagram", IG_SIGNED_IN, True, "42"),
                 ("tiktok", IG_SIGNED_IN, False, None),  # an Instagram sessionid is no TikTok session
                 ("youtube", [cookie("SAPISID", "x", ".google.com")], False, None)]
        for platform, cookies, logged_in, user in cases:
            with self.subTest(platform=platform, names=[c["name"] for c in cookies]):
                jar = self.paths.cookies_file_for(platform)
                auth.write_netscape_cookies(cookies, jar)
                st = auth.read_auth_status(jar, platform=platform)
                self.assertEqual((st["logged_in"], st["user_id"]), (logged_in, user if logged_in else None))
                self.assertEqual(auth.jar_has_session(jar, platform=platform), logged_in)

    def test_old_twitter_domain_counts_for_x(self):
        jar = self.paths.cookies_file_for("twitter")
        auth.write_netscape_cookies([cookie("auth_token", "a", ".twitter.com")], jar)
        self.assertTrue(auth.has_session(jar, "twitter"))

    def test_marks_and_deletes_stay_with_their_platform(self):
        yt, ig = self.paths.cookies_file_for("youtube"), self.paths.cookies_file
        auth.write_netscape_cookies(YT_SIGNED_IN, yt)
        auth.write_netscape_cookies(IG_SIGNED_IN, ig)
        auth.mark_invalid(yt)
        self.assertFalse(auth.has_session(yt, "youtube"))
        self.assertTrue(auth.has_session(ig, "instagram"))
        auth.write_netscape_cookies(YT_SIGNED_IN, yt)
        auth.delete_cookies(yt)
        self.assertFalse(os.path.exists(yt))
        self.assertTrue(auth.has_session(ig, "instagram"))

    def test_import_keeps_the_sites_cookies_and_names_the_site(self):
        src = os.path.join(self.tmp, "export.txt")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write(auth.format_netscape(YT_SIGNED_IN + [cookie("SID", "g", ".google.com")]))
        jar = self.paths.cookies_file_for("youtube")
        st = auth.import_cookies_file(src, jar, platform="youtube")
        self.assertEqual((st["platform"], st["logged_in"], st["source"]), ("youtube", True, "import"))
        with open(jar, encoding="utf-8") as fh:
            names = {c["name"] for c in auth.parse_netscape(fh.read())}
        self.assertEqual(names, {"SAPISID", "__Secure-3PAPISID", "LOGIN_INFO", "PREF"})
        cases = {auth.format_netscape(IG_SIGNED_IN): "no YouTube cookies",
                 auth.format_netscape(YT_SIGNED_OUT): "no YouTube sign-in"}
        for text, needle in cases.items():
            with self.subTest(needle=needle):
                with open(src, "w", encoding="utf-8") as fh:
                    fh.write(text)
                with self.assertRaises(ValueError) as ctx:
                    auth.import_cookies_file(src, jar, platform="youtube")
                self.assertIn(needle, str(ctx.exception))


class LadderAndMessagesTest(unittest.TestCase):
    def test_a_saved_session_joins_the_ladder_of_every_platform(self):
        for platform in ("youtube", "tiktok", "twitter"):
            with self.subTest(platform=platform):
                self.assertEqual(plan_ladder("auto", False, "", platform), [ANON])
                self.assertEqual(plan_ladder("auto", True, "", platform), [ANON, SESS])
                self.assertEqual(plan_ladder("auto", True, "firefox", platform), [ANON, SESS, BROW])
                self.assertEqual(plan_ladder("auto", False, "firefox", platform), [ANON, BROW])
                # "When to sign in" is an Instagram setting: the other platforms always try without signing in first
                self.assertEqual(plan_ladder("never", True, "", platform), [ANON, SESS])
                self.assertEqual(plan_ladder("always", True, "", platform), [ANON, SESS])
        self.assertEqual(plan_ladder("auto", True, "", "instagram"), [ANON, SESS, GDL])

    def test_sign_in_is_offered_on_every_platform(self):
        for platform in S.PLATFORMS:
            with self.subTest(platform=platform):
                self.assertTrue(can_login_for("login_required", False, platform))
                self.assertTrue(can_login_for("login_required", True, platform))  # a dead session: sign in again
                self.assertTrue(can_login_for("private", False, platform))
                self.assertFalse(can_login_for("private", True, platform))
                self.assertFalse(can_login_for("network", False, platform))

    def test_sign_in_texts_point_to_the_app(self):
        for platform, name in (("youtube", "YouTube"), ("tiktok", "TikTok"), ("twitter", "X")):
            with self.subTest(platform=platform):
                for key in ("login_required", "rate_limited", "session_invalid", "session_rejected"):
                    text = message_for(key, platform)
                    self.assertIn(name, text)
                    self.assertNotIn("Instagram", text)
                    self.assertNotIn("Browser cookies", text)
                self.assertIn(f"Sign in to {name}", message_for("login_required", platform))

    def test_browser_cookie_failures_are_named(self):
        for text in (CHROME_LOCKED, DPAPI, FIREFOX_MISSING):
            for platform, name in (("youtube", "YouTube"), ("twitter", "X")):
                with self.subTest(text=text[:40], platform=platform):
                    code, msg = classify_error(text, platform)
                    self.assertEqual(code, "login_required")
                    self.assertIn("browser", msg.lower())
                    self.assertIn(f"Sign in to {name}", msg)

    def test_the_browser_failure_wins_over_the_anonymous_text(self):
        anon = Failure(ANON, *classify_error(YT_BOT, "youtube"))
        browser = Failure(BROW, *classify_error(CHROME_LOCKED, "youtube"))
        self.assertIs(pick_final_error([anon, browser]), browser)


class AccountPipelineTest(CoreTestBase, unittest.TestCase):
    def run_one(self, dl, url=YT_URL, code="aqz-KE-bpKQ", platform="youtube", kind="video"):
        job = dl.get(dl.add(url, code, platform, kind, "mp4")["id"])
        dl._run_job(job)
        return job

    def test_youtube_bot_check_then_the_saved_session(self):
        jar = self.paths.cookies_file_for("youtube")
        auth.write_netscape_cookies(YT_SIGNED_IN, jar)
        runner = ScriptedRunner(YT_INFO, probes=[("fail", YT_BOT), ("ok", None)])
        job = self.run_one(self.make(runner))
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual(job.attempt, {"engine": "yt-dlp", "auth": "session"})
        probes = runner.ytdlp_calls("-J")
        self.assertNotIn("--cookies", probes[0])
        used = probes[1][probes[1].index("--cookies") + 1]
        self.assertIn(os.path.join("cache", "jobs"), used)  # a per-job copy: yt-dlp writes its jar back
        self.assertNotIn("--cookies-from-browser", probes[1])
        download = runner.ytdlp_calls("--load-info-json")[0]
        self.assertIn("--cookies", download)
        self.assertIn("Trying with your account", [p["stage_text"] for p in self.job_events(job.id)])

    def test_youtube_without_a_session_offers_the_sign_in(self):
        auth.write_netscape_cookies(IG_SIGNED_IN, self.paths.cookies_file)  # Instagram's session never counts here
        runner = ScriptedRunner(YT_INFO, probes=[("fail", YT_BOT)])
        job = self.run_one(self.make(runner))
        self.assertEqual(job.error["code"], "login_required")
        self.assertTrue(job.error["can_login"])
        self.assertIn("Sign in to YouTube", job.error["message"])
        self.assertEqual(len(runner.ytdlp_calls("-J")), 1)

    def test_a_rejected_youtube_session_is_marked_and_named(self):
        jar = self.paths.cookies_file_for("youtube")
        auth.write_netscape_cookies(YT_SIGNED_IN, jar)
        runner = ScriptedRunner(YT_INFO, probes=[("fail", YT_BOT), ("fail", YT_REJECTED)])
        job = self.run_one(self.make(runner))
        self.assertEqual(job.error["code"], "login_required")
        self.assertTrue(job.error["can_login"])
        self.assertEqual(job.error["message"], message_for("session_rejected", "youtube"))
        self.assertFalse(auth.has_session(jar, "youtube"))
        toasts = [p for t, p in self.events if t == "toast"]
        self.assertIn({"level": "warning", "text": message_for("session_invalid", "youtube")}, toasts)

    def test_the_browser_failure_is_what_the_card_shows(self):
        runner = ScriptedRunner(YT_INFO, probes=[("fail", YT_BOT), ("fail", FIREFOX_MISSING)])
        job = self.run_one(self.make(runner, browser_cookies="firefox"))
        self.assertEqual(job.error["code"], "login_required")
        self.assertIn("browser", job.error["message"].lower())
        self.assertNotIn("Choose a browser", job.error["message"])

    def test_x_uses_its_own_session(self):
        auth.write_netscape_cookies(X_SIGNED_IN, self.paths.cookies_file_for("twitter"))
        runner = ScriptedRunner(X_INFO, probes=[("fail", X_NSFW), ("ok", X_INFO)])
        job = self.run_one(self.make(runner), X_URL, X_ID, "twitter", "post")
        self.assertEqual(job.status, "done", job.error)
        self.assertEqual(job.attempt, {"engine": "yt-dlp", "auth": "session"})


class YouTubeAccountRunner(ScriptedRunner):
    """YouTube as seen through yt-dlp: no video without an account, and only the newest cookies of the session are
    accepted. `renews`: an accepted probe hands out newer cookies, which yt-dlp writes into its --cookies file."""

    def __init__(self, renews=False, refusal=YT_REJECTED):
        super().__init__(YT_INFO)
        self.renews, self.refusal, self.newest = renews, refusal, 1
        self.on_download = None

    def run(self, argv, **kw):
        if "-J" in argv:
            if "--cookies" not in argv:
                return ProcessResult(1, "", YT_BOT)
            jar = argv[argv.index("--cookies") + 1]
            if token_of(jar) != str(self.newest):
                return ProcessResult(1, "", self.refusal)
            if self.renews:
                self.newest += 1
                foreign = [cookie("NID", "g", ".google.com")]
                with open(jar, "w", encoding="utf-8") as fh:
                    fh.write(auth.format_netscape(yt_session(self.newest) + foreign))
        elif "--load-info-json" in argv and self.on_download:
            self.on_download()
        return super().run(argv, **kw)


def yt_session(token) -> list[dict]:
    return YT_SIGNED_IN + [cookie("__Secure-3PSIDTS", str(token), ".youtube.com")]


def token_of(jar) -> str:
    with open(jar, encoding="utf-8") as fh:
        return next(c["value"] for c in auth.parse_netscape(fh.read()) if c["name"] == "__Secure-3PSIDTS")


class SessionRenewalTest(CoreTestBase, unittest.TestCase):
    """YouTube replaces the cookies of a live session: the app keeps up with it and asks to sign in only when its
    own sign-in window is signed out."""

    def setUp(self):
        super().setUp()
        self.jar = self.paths.cookies_file_for("youtube")
        auth.write_netscape_cookies(yt_session(1), self.jar)
        self.renewals = []

    def start(self, runner, signed_in=True):
        """A Downloader whose renewal stands for the hidden sign-in window."""
        def renew(platform, cancel):
            self.renewals.append(platform)
            if signed_in:
                auth.write_netscape_cookies(yt_session(runner.newest), self.jar)
            return signed_in

        dl = self.make(runner)
        dl.renew_session = renew
        return dl

    def download(self, dl, code="aqz-KE-bpKQ"):
        job = dl.get(dl.add(f"https://www.youtube.com/watch?v={code}", code, "youtube", "video", "mp4")["id"])
        dl._run_job(job)
        return job

    def toasts(self):
        return [p["text"] for t, p in self.events if t == "toast"]

    def test_cookies_renewed_during_a_download_serve_the_next_one(self):
        runner = YouTubeAccountRunner(renews=True)
        before = auth.read_auth_status(self.jar, platform="youtube")
        dl = self.start(runner)
        for code in ("aqz-KE-bpKQ", "jNQXAC9IVRw", "dQw4w9WgXcQ"):
            self.assertEqual(self.download(dl, code).status, "done", code)
        self.assertEqual(token_of(self.jar), str(runner.newest))
        self.assertEqual(self.renewals, [])
        self.assertEqual(auth.read_auth_status(self.jar, platform="youtube"), before)  # still the same sign-in
        with open(self.jar, encoding="utf-8") as fh:
            self.assertEqual({c["domain"] for c in auth.parse_netscape(fh.read())}, {".youtube.com"})

    def test_a_replaced_session_is_renewed_and_the_video_retried(self):
        for refusal in (YT_REJECTED, YT_BOT):
            with self.subTest(refusal=refusal[:40]):
                self.renewals.clear()
                auth.write_netscape_cookies(yt_session(1), self.jar)
                runner = YouTubeAccountRunner(refusal=refusal)
                runner.newest = 2
                dl = self.start(runner)
                job = self.download(dl)
                self.assertEqual(job.status, "done", job.error)
                self.assertEqual(self.download(dl, "jNQXAC9IVRw").status, "done")
                self.assertEqual(self.renewals, ["youtube"])
                self.assertEqual(self.toasts(), [])
                self.assertTrue(auth.has_session(self.jar, "youtube"))
                self.assertIn("Renewing the YouTube sign-in", [p["stage_text"] for p in self.job_events(job.id)])

    def test_a_signed_out_window_asks_to_sign_in_and_is_not_tried_again(self):
        runner = YouTubeAccountRunner()
        runner.newest = 2
        dl = self.start(runner, signed_in=False)
        job = self.download(dl)
        self.assertEqual(job.error["message"], message_for("session_rejected", "youtube"))
        self.assertTrue(job.error["can_login"])
        self.assertFalse(auth.has_session(self.jar, "youtube"))
        self.assertEqual(self.toasts(), [message_for("session_invalid", "youtube")])
        self.assertEqual(self.download(dl, "jNQXAC9IVRw").error["code"], "login_required")
        self.assertEqual(self.renewals, ["youtube"])

    def test_renewed_cookies_that_are_refused_too_end_in_the_sign_in(self):
        runner = YouTubeAccountRunner()
        runner.newest = 2
        dl = self.make(runner)

        def renew(platform, cancel):
            self.renewals.append(platform)
            auth.write_netscape_cookies(yt_session(1), self.jar)
            return True

        dl.renew_session = renew
        job = self.download(dl)
        self.assertEqual(job.error["code"], "login_required")
        self.assertEqual(self.renewals, ["youtube"])
        self.assertFalse(auth.has_session(self.jar, "youtube"))

    def test_imported_cookies_are_not_replaced_by_the_window(self):
        auth.write_netscape_cookies(yt_session(1), self.jar, source="import")
        runner = YouTubeAccountRunner()
        runner.newest = 2
        job = self.download(self.start(runner))
        self.assertEqual(job.error["code"], "login_required")
        self.assertEqual(self.renewals, [])

    def test_a_running_download_never_overwrites_a_newer_sign_in(self):
        runner = YouTubeAccountRunner(renews=True)
        runner.on_download = lambda: auth.write_netscape_cookies(yt_session("newer"), self.jar)
        self.assertEqual(self.download(self.start(runner)).status, "done")
        self.assertEqual(token_of(self.jar), "newer")

    def test_a_sign_out_during_a_download_stays_signed_out(self):
        runner = YouTubeAccountRunner(renews=True)
        runner.on_download = lambda: auth.delete_cookies(self.jar)
        self.assertEqual(self.download(self.start(runner)).status, "done")
        self.assertFalse(os.path.exists(self.jar))

    def test_parallel_downloads_share_one_renewal(self):
        runner = YouTubeAccountRunner()
        runner.newest = 2
        dl = self.make(runner)
        both_refused = threading.Barrier(2, timeout=10)
        real_renew = dl._renew_session

        def renew_together(job, job_dir):
            both_refused.wait()
            return real_renew(job, job_dir)

        def renew(platform, cancel):
            self.renewals.append(platform)
            time.sleep(0.1)
            auth.write_netscape_cookies(yt_session(2), self.jar)
            return True

        dl._renew_session, dl.renew_session = renew_together, renew
        jobs = []
        threads = [threading.Thread(target=lambda c=c: jobs.append(self.download(dl, c)))
                   for c in ("aqz-KE-bpKQ", "jNQXAC9IVRw")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual([j.status for j in jobs], ["done", "done"])
        self.assertEqual(self.renewals, ["youtube"])

    def test_a_cancel_during_the_renewal_keeps_the_sign_in(self):
        runner = YouTubeAccountRunner()
        runner.newest = 2
        dl = self.make(runner)

        def renew(platform, cancel):
            cancel.set()
            return False

        dl.renew_session = renew
        self.assertEqual(self.download(dl).status, "canceled")
        self.assertTrue(auth.has_session(self.jar, "youtube"))
        self.assertEqual(self.toasts(), [])


class BrowserSettingTest(unittest.TestCase):
    def test_only_firefox_is_offered(self):
        self.assertEqual(S.BROWSERS, ("", "firefox"))
        for name in ("edge", "chrome", "brave", "opera"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                S.apply_patch(S.defaults(), {"browser_cookies": name})

    def test_a_stored_chromium_browser_loads_as_none(self):
        tmp = tempfile.mkdtemp(prefix="ms_browser_")
        try:
            path = os.path.join(tmp, "settings.json")
            for name in ("edge", "chrome", "brave", "opera", "firefox"):
                with self.subTest(name=name):
                    S.save(path, {**S.defaults(), "browser_cookies": name})
                    self.assertEqual(S.load(path)["browser_cookies"], "firefox" if name == "firefox" else "")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
