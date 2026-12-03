"""Card web-login: "Sign in doesnt parse back to browser" (2026-12-03).

A sign-in made in the user's own browser comes back to Atlas only as cookies Atlas can read, and that is
Firefox: current Chrome, Edge and Brave app-bound (v20) their cookie values. /weblogin opened the DEFAULT
browser and asked the user to run the command again, which could never work. It must open Firefox when it
is installed, and say the truth when it is not. Fakes only: no browser starts, no cookie store is read.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(APP))

import browser_bridge as bb  # noqa: E402

FIREFOX = r"C:\fake\Mozilla Firefox\firefox.exe"


def _never(*a, **k):
    raise AssertionError("the automated bridge browser must not open for sign-in")


class SignInComesBack(unittest.TestCase):
    def _login(self, firefox):
        launched, default = [], []
        with patch.object(bb, "session_cookies", lambda p: []), \
                patch.object(bb, "_find_firefox", lambda: firefox, create=True), \
                patch("subprocess.Popen", lambda args, **k: launched.append(list(args))), \
                patch.object(bb.webbrowser, "open", lambda url, **k: default.append(url) or True), \
                patch.object(bb.MANAGER, "_call", _never):
            info = bb.login("claude")["claude"]
        return info, launched, default

    def test_opens_firefox_the_browser_atlas_can_read_not_the_default_one(self):
        info, launched, default = self._login(FIREFOX)
        self.assertEqual(launched, [[FIREFOX, "https://claude.ai/"]])
        self.assertEqual(default, [], "a sign-in in a browser Atlas cannot read never comes back")
        self.assertTrue(info["signin_opened"])
        self.assertIn("Firefox", info["message"])
        self.assertIn("/weblogin claude", info["message"])

    def test_without_firefox_it_says_the_sign_in_cannot_be_copied(self):
        info, launched, default = self._login(None)
        self.assertEqual(launched, [])
        self.assertEqual(default, ["https://claude.ai/"])
        for words in ("Firefox was not found", "Chrome", "Install Firefox", "/weblogin claude"):
            self.assertIn(words, info["message"])

    def test_the_chat_shows_the_message_of_the_bridge(self):
        page = (APP / "index.html").read_text(encoding="utf-8")
        case = page[page.index('case "weblogin"'):page.index('case "auto"')]
        self.assertIn(".message", case)
        self.assertNotIn("your own browser opened", case)


if __name__ == "__main__":
    unittest.main()
