"""Sign-in per platform: the saved sessions of Instagram, YouTube, TikTok and X (auth files, the auth ladder,
messages, the pipeline with a scripted runner and the engine facade). No network."""
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core_fakes import X_INFO, YT_BOT, YT_INFO, CoreTestBase, ScriptedRunner  # noqa: E402

from app.core import auth  # noqa: E402
from app.core import settings as S  # noqa: E402
from app.core.downloader import (Failure, Rung, can_login_for, classify_error, message_for,  # noqa: E402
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
