"""The web bridge opens Firefox by default and never swaps to another browser by itself.

No real browser: a fake Playwright records what the bridge asks it to launch.
"""
import asyncio
import hashlib
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _AESGCM  # noqa: F401
    _HAVE_AESGCM = True
except Exception:
    _HAVE_AESGCM = False

APP = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(APP))

import browser_bridge as bb  # noqa: E402
import cloud_llm  # noqa: E402


class _Context:
    async def add_init_script(self, script):
        pass

    async def expose_binding(self, name, fn):
        pass

    def on(self, event, fn):
        pass

    async def close(self):
        pass


class _Engine:
    def __init__(self, name, calls, fail):
        self.name, self.calls, self.fail = name, calls, fail

    async def launch_persistent_context(self, profile, **kwargs):
        self.calls.append((self.name, profile, kwargs.get("channel")))
        if self.fail:
            raise RuntimeError("browser is missing")
        return _Context()


class _Playwright:
    def __init__(self, calls, fail):
        self.firefox = _Engine("firefox", calls, fail)
        self.chromium = _Engine("chromium", calls, fail)

    async def start(self):
        return self

    async def stop(self):
        pass


class LaunchTest(unittest.TestCase):
    def launch(self, env=None, fail=False):
        calls = []
        module = types.ModuleType("playwright.async_api")
        module.async_playwright = lambda: _Playwright(calls, fail)
        data = tempfile.mkdtemp()
        clean = {k: v for k, v in os.environ.items() if not k.startswith("ATLAS_WEB_BRIDGE_")}
        clean.update({"ATLAS_DATA_DIR": data, **(env or {})})
        error = None
        with patch.dict(os.environ, clean, clear=True), \
                patch.dict(sys.modules, {"playwright": types.ModuleType("playwright"), "playwright.async_api": module}), \
                patch.object(cloud_llm, "egress_required", lambda: False):
            try:
                asyncio.run(bb._Manager()._ensure_context(True))
            except bb.WebBridgeError as exc:
                error = str(exc)
        return calls, error, Path(data)

    def test_default_is_firefox_with_its_own_profile(self):
        calls, error, data = self.launch()
        self.assertIsNone(error)
        self.assertEqual(calls, [("firefox", str(data / "web_browser_profile_firefox"), None)])

    def test_failed_firefox_never_falls_back_and_says_how_to_install(self):
        calls, error, _ = self.launch(fail=True)
        self.assertEqual([c[0] for c in calls], ["firefox"])
        self.assertIn("playwright install firefox", error)

    def test_chrome_only_when_asked_and_keeps_the_old_profile(self):
        calls, error, data = self.launch({"ATLAS_WEB_BRIDGE_BROWSER": "chrome"})
        self.assertIsNone(error)
        self.assertEqual(calls, [("chromium", str(data / "web_browser_profile"), "chrome")])

    def test_bundled_chromium_has_no_channel(self):
        calls, _, _ = self.launch({"ATLAS_WEB_BRIDGE_BROWSER": "chromium"})
        self.assertEqual((calls[0][0], calls[0][2]), ("chromium", None))

    def test_unknown_browser_name_is_refused(self):
        calls, error, _ = self.launch({"ATLAS_WEB_BRIDGE_BROWSER": "safari"})
        self.assertEqual(calls, [])
        self.assertIn("firefox", error)


class LoginCommandTest(unittest.TestCase):
    def test_chat_has_the_command_the_login_error_names(self):
        page = (APP / "index.html").read_text(encoding="utf-8")
        self.assertIn('["/weblogin", ', page)
        self.assertRegex(page, r"function isSlashCommand.*\|weblogin\)")
        self.assertIn('case "weblogin"', page)
        self.assertIn('"/api/browser/login"', page)
        self.assertIn("/weblogin {provider}", (APP / "browser_bridge.py").read_text(encoding="utf-8"))


LATER = 4_000_000_000          # a date far in the future, in seconds


def fake_firefox(appdata, rows, profile="abc.default-release"):
    """Write a Firefox-shaped cookies.sqlite with made-up values. Never touches the real one."""
    folder = Path(appdata) / "Mozilla" / "Firefox" / "Profiles" / profile
    folder.mkdir(parents=True)
    db = sqlite3.connect(folder / "cookies.sqlite")
    db.execute("CREATE TABLE moz_cookies (name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER,"
               " isSecure INTEGER, isHttpOnly INTEGER, sameSite INTEGER, originAttributes TEXT)")
    for row in rows:
        full = {"path": "/", "expiry": LATER, "secure": 1, "http": 1, "same": 1, "attrs": "", **row}
        db.execute("INSERT INTO moz_cookies VALUES (?,?,?,?,?,?,?,?,?)",
                   (full["name"], "made-up-" + full["name"], full["host"], full["path"], full["expiry"],
                    full["secure"], full["http"], full["same"], full["attrs"]))
    db.commit()
    db.close()
    return folder


class FirefoxCookieTest(unittest.TestCase):
    def setUp(self):
        self.appdata = tempfile.mkdtemp()
        patcher = patch.dict(os.environ, {"APPDATA": self.appdata})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_the_provider_domains_are_read(self):
        fake_firefox(self.appdata, [
            {"name": "a", "host": ".claude.ai"}, {"name": "b", "host": "claude.ai"},
            {"name": "c", "host": "api.claude.ai"}, {"name": "mail", "host": ".google.com"},
            {"name": "look1", "host": "evilclaude.ai"}, {"name": "look2", "host": "claude.ai.evil.com"},
            {"name": "container", "host": ".claude.ai", "attrs": "^userContextId=2"},
            {"name": "old", "host": ".claude.ai", "expiry": 1000},
            {"name": "gpt", "host": ".chatgpt.com"}])
        cookies = bb.firefox_cookies("claude")
        self.assertEqual(sorted(c["name"] for c in cookies), ["a", "b", "c"])

    def test_cookie_fields_and_millisecond_expiry(self):
        fake_firefox(self.appdata, [{"name": "s", "host": ".openai.com", "expiry": LATER * 1000, "same": 2}])
        self.assertEqual(bb.firefox_cookies("chatgpt"), [{
            "name": "s", "value": "made-up-s", "domain": ".openai.com", "path": "/", "expires": LATER,
            "secure": True, "httpOnly": True, "sameSite": "Strict"}])

    def test_reads_cookies_still_in_the_write_ahead_log(self):
        folder = fake_firefox(self.appdata, [])
        db = sqlite3.connect(folder / "cookies.sqlite")
        self.addCleanup(db.close)                    # stays open, like a running Firefox
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("INSERT INTO moz_cookies VALUES ('w','made-up','.claude.ai','/',?,1,1,1,'')", (LATER,))
        db.commit()
        self.assertEqual([c["name"] for c in bb.firefox_cookies("claude")], ["w"])

    def test_uses_the_profile_used_last(self):
        old = fake_firefox(self.appdata, [{"name": "old", "host": ".claude.ai"}], "one.default")
        fake_firefox(self.appdata, [{"name": "new", "host": ".claude.ai"}], "two.default-release")
        os.utime(old / "cookies.sqlite", (1000, 1000))
        self.assertEqual([c["name"] for c in bb.firefox_cookies("claude")], ["new"])

    def test_gemini_reads_the_google_account_cookies(self):
        fake_firefox(self.appdata, [{"name": "SID", "host": ".google.com"},
                                    {"name": "g", "host": "accounts.google.com"},
                                    {"name": "other", "host": ".example.com"}])
        for provider in ("gemini", "web_gemini"):
            self.assertEqual(sorted(c["name"] for c in bb.firefox_cookies(provider)), ["SID", "g"])

    def test_unknown_and_unnamed_provider_are_refused(self):
        fake_firefox(self.appdata, [{"name": "g", "host": ".google.com"}])
        for provider in ("bing", "", None):
            with self.assertRaises(bb.WebBridgeError):
                bb.firefox_cookies(provider)

    def test_clear_errors_without_cookie_values(self):
        with self.assertRaisesRegex(bb.WebBridgeError, "No Firefox profile"):
            bb.firefox_cookies("claude")
        fake_firefox(self.appdata, [{"name": "gpt", "host": ".chatgpt.com"}])
        with self.assertRaisesRegex(bb.WebBridgeError, "Sign in to claude.ai in Firefox"):
            bb.firefox_cookies("claude")

    def test_failed_add_does_not_leak_the_value(self):
        class Bad:
            async def add_cookies(self, cookies):
                raise RuntimeError("bad cookie " + cookies[0]["value"])

        manager = bb._Manager()

        async def ready(headed):
            manager._ctx = Bad()

        with patch.object(manager, "_ensure_context", ready):
            with self.assertRaises(bb.WebBridgeError) as caught:
                asyncio.run(manager._login(["claude"], {"claude": [{"name": "s", "value": "made-up-secret"}]}))
        self.assertNotIn("made-up-secret", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_login_imports_the_real_browser_session_by_default(self):
        fake_firefox(self.appdata, [{"name": "sessionKey", "host": ".claude.ai"}])
        events = []

        class Page:
            url = "https://claude.ai/new"

            async def goto(self, url, **kwargs):
                events.append("goto")

            async def wait_for_selector(self, selector, **kwargs):
                pass                      # the site shows the message box: it took the sign-in

        class Context:
            async def add_cookies(self, cookies):
                events.append(("add", [c["name"] for c in cookies]))

        async def ready(headed):
            bb.MANAGER._ctx = Context()

        async def page_for(provider):
            return Page()

        with patch.object(bb.MANAGER, "_ensure_context", ready), \
                patch.object(bb.MANAGER, "_page_for", page_for), \
                patch.object(bb.MANAGER, "_call", lambda coro, timeout: asyncio.run(coro)), \
                patch.object(bb.MANAGER, "_ctx", None):
            res = bb.login("claude")
        # cookies are injected before the site loads; no manual sign-in in the bridge
        self.assertEqual(events, [("add", ["sessionKey"]), "goto"])
        self.assertEqual(res["claude"]["cookies_copied"], 1)

    def test_login_opens_the_default_browser_when_no_session_yet(self):
        opened = []

        def never(*a, **k):
            raise AssertionError("the automated bridge browser must not open for sign-in")

        with patch.object(bb, "chromium_cookies", lambda domains, name: []), \
                patch.object(bb, "_find_firefox", lambda: None), \
                patch.object(bb.webbrowser, "open", lambda url, **k: opened.append(url) or True), \
                patch.object(bb.MANAGER, "_call", never):
            res = bb.login("claude")                      # no Firefox profile / no cookies anywhere
        self.assertTrue(res["claude"]["needs_signin"])
        self.assertTrue(res["claude"]["signin_opened"])
        self.assertEqual(opened, ["https://claude.ai/"])


class LoginWindowModeTest(unittest.TestCase):
    def test_bridge_is_hidden_by_default_and_env_can_show_it(self):
        env = dict(os.environ)
        env.pop("ATLAS_WEB_BRIDGE_HEADED", None)
        with patch.dict(os.environ, env, clear=True):
            self.assertFalse(bb._env_headed())             # hidden by default: no bridge window
        with patch.dict(os.environ, {"ATLAS_WEB_BRIDGE_HEADED": "1"}):
            self.assertTrue(bb._env_headed())              # escape hatch brings the window back

    def test_cookie_import_never_forces_a_visible_window(self):
        seen = []

        class Page:
            url = "https://claude.ai/new"

            async def goto(self, url, **kwargs):
                pass

        class Context:
            async def add_cookies(self, cookies):
                pass

        async def ready(headed):
            seen.append(headed)
            bb.MANAGER._ctx = Context()

        async def page_for(provider):
            return Page()

        env = dict(os.environ)
        env.pop("ATLAS_WEB_BRIDGE_HEADED", None)
        with patch.dict(os.environ, env, clear=True), \
                patch.object(bb.MANAGER, "_ensure_context", ready), \
                patch.object(bb.MANAGER, "_page_for", page_for), \
                patch.object(bb.MANAGER, "_ctx", None):
            asyncio.run(bb.MANAGER._login(["claude"], {"claude": [{"name": "sessionKey"}]}))
        # the import runs in the default (hidden) mode, not a forced-headed window
        self.assertEqual(seen, [False])


class CookieTurnLockTest(unittest.TestCase):
    def test_cookies_wait_for_the_running_reply(self):
        events = []

        class Page:
            url = "https://claude.ai/new"

            async def goto(self, url, **kwargs):
                events.append("goto")

        class Context:
            async def add_cookies(self, cookies):
                events.append("add")

        async def run():
            manager = bb._Manager()
            manager._ctx = Context()

            async def ready(headed):
                pass

            async def page_for(provider):
                return Page()

            manager._ensure_context, manager._page_for = ready, page_for
            async with manager._turn_lock("claude"):       # a reply is running
                login = asyncio.create_task(manager._login(["claude"], {"claude": [{"name": "a"}]}))
                await asyncio.sleep(0.05)
                during = list(events)
            await login
            return during

        self.assertEqual(asyncio.run(run()), [])
        self.assertEqual(events, ["add", "goto"])


class InstallerTest(unittest.TestCase):
    def test_firefox_install_is_not_skipped_for_any_firefox_folder(self):
        script = (APP.parents[1] / "nsis" / "installer.nsi").read_text(encoding="utf-8")
        section = script.split("Section PlaywrightFirefox", 1)[1].split("SectionEnd", 1)[0]
        # Only Playwright knows which Firefox revision it needs, so it always gets to decide.
        self.assertNotIn("FindFirst", section)
        self.assertIn("-m playwright install firefox", section)
        self.assertEqual(section.count("${If} "), section.count("${EndIf}"))


class LoginCookieWiringTest(unittest.TestCase):
    def test_weblogin_imports_by_default_with_a_signin_flag(self):
        page = (APP / "index.html").read_text(encoding="utf-8")
        self.assertIn('how === "signin"', page)
        self.assertIn("importing your browser sign-in", page)
        server = (APP / "server.py").read_text(encoding="utf-8")
        self.assertIn('payload.get("signin") is True', server)


def _raise(*a, **k):
    raise bb.WebBridgeError("no session")


class ChromiumCookieTest(unittest.TestCase):
    def test_app_bound_v20_and_empty_values_are_skipped(self):
        self.assertIsNone(bb._chromium_decrypt(b"v20" + b"x" * 40, b"\x00" * 32))
        self.assertIsNone(bb._chromium_decrypt(b"", b"\x00" * 32))

    def test_no_chromium_profiles_returns_empty(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": tempfile.mkdtemp()}), \
                patch.object(bb.sys, "platform", "win32"):
            self.assertEqual(bb.chromium_cookies(("claude.ai",), "claude"), [])

    def test_chromium_skips_pref_only_profile_and_picks_the_authed_one(self):
        local = tempfile.mkdtemp()
        ud = Path(local) / "Google" / "Chrome" / "User Data"
        for prof in ("Default", "Profile 1"):
            (ud / prof / "Network").mkdir(parents=True)
            (ud / prof / "Network" / "Cookies").write_text("x")
        # Make the preference-only Default the NEWEST so the descending-mtime sort visits it first;
        # the auth guard must skip it and move on to the authenticated (older) Profile 1. Without
        # that ordering a "return first non-empty profile" bug would also pass this test.
        os.utime(ud / "Default" / "Network" / "Cookies", (2000, 2000))
        os.utime(ud / "Profile 1" / "Network" / "Cookies", (1000, 1000))
        seen = []

        def fake_read(db_path, key, domains):
            prof = "Default" if "Default" in str(db_path) else "Profile 1"
            seen.append(prof)
            if prof == "Profile 1":
                return [{"name": "sessionKey", "value": "v"}]
            return [{"name": "CH-prefers-color-scheme", "value": "x"}]   # pref-only, no session

        with patch.dict(os.environ, {"LOCALAPPDATA": local}), \
                patch.object(bb.sys, "platform", "win32"), \
                patch.object(bb, "_chromium_key", lambda ud: b"k"), \
                patch.object(bb, "_read_chromium_db", fake_read):
            got = bb.chromium_cookies(("claude.ai",), "claude")
        self.assertEqual(got, [{"name": "sessionKey", "value": "v"}])
        self.assertEqual(seen, ["Default", "Profile 1"])   # pref-only read first, then skipped

    def test_session_cookies_falls_back_to_chromium_when_firefox_has_no_session(self):
        chrome = [{"name": "sessionKey", "value": "v"}]            # a real auth cookie
        with patch.object(bb, "firefox_cookies", _raise), \
                patch.object(bb, "chromium_cookies", lambda domains, name: chrome):
            self.assertEqual(bb.session_cookies("claude"), chrome)

    def test_session_cookies_ignores_a_stray_non_auth_cookie(self):
        # Firefox has only a preference cookie (no sessionKey) and Chrome has no session:
        # that is not a signed-in session, so login() must fall through to the sign-in page.
        with patch.object(bb, "firefox_cookies", lambda p: [{"name": "CH-prefers-color-scheme", "value": "x"}]), \
                patch.object(bb, "chromium_cookies", lambda domains, name: []):
            self.assertEqual(bb.session_cookies("claude"), [])

    def test_has_session_recognizes_each_provider_auth_cookie(self):
        self.assertTrue(bb._has_session("claude", [{"name": "sessionKey"}]))
        self.assertTrue(bb._has_session("chatgpt", [{"name": "__Secure-next-auth.session-token.0"}]))
        self.assertTrue(bb._has_session("gemini", [{"name": "__Secure-1PSID"}]))
        self.assertFalse(bb._has_session("claude", [{"name": "lastActiveOrg"}]))

    @unittest.skipUnless(_HAVE_AESGCM, "cryptography not installed")
    def test_chromium_v24_domain_hash_is_stripped_or_rejected(self):
        import os as _os
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = _os.urandom(32)
        host = ".claude.ai"

        def encrypt(plain_bytes):
            nonce = _os.urandom(12)
            return b"v10" + nonce + AESGCM(key).encrypt(nonce, plain_bytes, None)

        good = hashlib.sha256(host.encode()).digest() + b"real-token"       # schema v24 layout
        self.assertEqual(bb._chromium_decrypt(encrypt(good), key, host, 24), "real-token")
        # v24 row whose 32-byte prefix is not SHA256(host) is malformed -> rejected
        self.assertIsNone(bb._chromium_decrypt(encrypt(b"\x00" * 32 + b"real-token"), key, host, 24))
        self.assertIsNone(bb._chromium_decrypt(encrypt(b"short"), key, host, 24))
        # pre-v24 rows have no prefix and pass through unchanged
        self.assertEqual(bb._chromium_decrypt(encrypt(b"plain-token"), key, host, 0), "plain-token")

    def test_session_cookies_refuses_unknown_provider(self):
        with self.assertRaises(bb.WebBridgeError):
            bb.session_cookies("bing")


if __name__ == "__main__":
    unittest.main()
