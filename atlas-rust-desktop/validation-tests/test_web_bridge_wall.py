"""Items 22 and 23: a web model that cannot answer must say why, fast, and /weblogin must be honest.

Seen on the PC (2026-12-02): `web:claude` showed "0 tokens, first token not received" and no error text.
Playwright and Firefox were fine (the bundled Python starts Firefox in about 3 s). The bridge browser is
hidden on purpose, so no window opens; the user waited 20 s or more with no word and pressed Stop.
Causes in code: the sign-in check waited 20 s for each of four selectors one after another, and the error
text sent the user to "the window that opens", which never opens. No real browser here: fakes only.
"""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(APP))

import browser_bridge as bb  # noqa: E402


class _Page:
    def __init__(self, url="https://claude.ai/new", title="Just a moment...", has_composer=False):
        self.url = url
        self._title = title
        self.has_composer = has_composer
        self.waits = []

    async def goto(self, url, **kwargs):
        pass

    async def title(self):
        return self._title

    async def wait_for_selector(self, selector, timeout=None, state=None):
        self.waits.append((selector, timeout))
        if not self.has_composer:
            raise TimeoutError("no composer")

    def is_closed(self):
        return False


def _manager(page):
    mgr = bb._Manager()

    async def ensure(_headed):
        return None

    async def page_for(_provider):
        return page

    mgr._ensure_context = ensure
    mgr._page_for = page_for
    return mgr


def _turn(mgr):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(mgr._turn("claude", "hi", lambda _p: None, loop.time() + 60))
    finally:
        loop.close()


class SignInCheck(unittest.TestCase):
    def test_one_wait_for_all_selectors_not_one_per_selector(self):
        page = _Page()
        mgr = _manager(page)
        ok = asyncio.run(mgr._check_login("claude", page))
        self.assertFalse(ok)
        self.assertEqual(len(page.waits), 1, "four sequential 20 s waits left the user with no word for 80 s")
        self.assertLessEqual(page.waits[0][1], bb.COMPOSER_TIMEOUT_MS)
        for selector in bb.PROVIDERS["claude"]["composer_selectors"]:
            self.assertIn(selector, page.waits[0][0])

    def test_found_composer_means_signed_in(self):
        page = _Page(has_composer=True)
        self.assertTrue(asyncio.run(_manager(page)._check_login("claude", page)))


class WallMessage(unittest.TestCase):
    def test_error_names_the_page_and_points_to_weblogin_not_to_a_window(self):
        page = _Page(title="Just a moment...")
        with self.assertRaises(bb.WebBridgeError) as caught:
            _turn(_manager(page))
        text = str(caught.exception)
        self.assertTrue(caught.exception.needs_login)
        self.assertIn("/weblogin claude", text)
        self.assertIn("Just a moment", text)           # what the hidden browser actually saw
        self.assertNotIn("window that opens", text)


class EmptyAnswer(unittest.TestCase):
    def test_an_empty_answer_is_an_error_not_a_blank_reply(self):
        async def fake_run(*_a, **_k):
            return "  "

        with patch.object(bb.MANAGER, "_run_chat", fake_run), \
                patch.object(bb.MANAGER, "_call", lambda coro, timeout: asyncio.run(coro)):
            with self.assertRaises(bb.WebBridgeError) as caught:
                bb.chat_completion({"messages": [{"role": "user", "content": "hi"}]},
                                   {"provider": "web_claude"})
        self.assertIn("no text", str(caught.exception))


class WebLoginHonesty(unittest.TestCase):
    def _login(self, logged_in):
        opened = []

        async def fake_login(providers, cookies):
            return {p: {"opened": True, "url": "https://claude.ai/login", "logged_in": logged_in}
                    for p in providers}

        with patch.object(bb, "session_cookies", lambda p: [{"name": "sessionKey"}]), \
                patch.object(bb, "_open_signin", lambda p: opened.append(p) or True), \
                patch.object(bb, "_find_firefox", lambda: None), \
                patch.object(bb.MANAGER, "_login", fake_login):
            return bb.login("claude"), opened

    def test_cookies_the_site_rejects_do_not_read_as_signed_in(self):
        out, opened = self._login(False)
        info = out["claude"]
        self.assertFalse(info.get("opened"))
        self.assertTrue(info["needs_signin"])
        self.assertTrue(info["signin_opened"])
        self.assertEqual(opened, ["claude"])
        self.assertNotIn("cookies_copied", info)

    def test_cookies_the_site_accepts_count_as_signed_in(self):
        out, opened = self._login(True)
        self.assertTrue(out["claude"]["opened"])
        self.assertEqual(out["claude"]["cookies_copied"], 1)
        self.assertEqual(opened, [])


if __name__ == "__main__":
    unittest.main()
