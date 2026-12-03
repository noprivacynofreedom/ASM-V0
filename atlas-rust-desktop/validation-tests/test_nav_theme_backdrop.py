"""One Test Suite button (top bar, left of LIVE), darker Atlas Web blacks, and the grid + two-glow backdrop."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ATLAS = ROOT / "src-tauri" / "resources" / "atlas"
CHAT = (ATLAS / "index.html").read_text(encoding="utf-8")
APP = (ROOT / "src" / "App.tsx").read_text(encoding="utf-8")


class NavThemeBackdrop(unittest.TestCase):
    def test_chat_header_has_no_test_suite_button(self):
        self.assertNotIn('id="testSuiteBtn"', CHAT)
        self.assertNotIn("openTestSuiteOverlay", CHAT)

    def test_top_bar_button_sits_between_nav_and_live(self):
        nav = re.search(r'<nav className="desktop-nav".*?</nav>', APP).group(0)
        self.assertNotIn("TEST SUITE", nav)
        after_nav = APP.split(nav, 1)[1]
        self.assertTrue(after_nav.startswith("<button className={`frame-tests-btn"))
        self.assertLess(after_nav.index("TEST SUITE</button>"), after_nav.index("frame-live-btn"))
        self.assertEqual(after_nav.split("TEST SUITE</button>", 1)[1].find("<button className={`frame-live-btn"), 0)

    def test_atlas_web_keeps_two_glows_and_grid(self):
        rule = re.search(r'^html\[data-theme="atlasweb"\],html\[data-theme="atlasweb"\] body\{(.*)\}$', CHAT, re.M).group(1)
        self.assertNotIn("background-image:none", rule)
        self.assertEqual(rule.count("radial-gradient("), 2)
        self.assertEqual(rule.count("1px,transparent 1px"), 2)
        colours = set(re.findall(r"rgba\(([0-9]+,[0-9]+,[0-9]+),", rule))
        self.assertEqual(colours, {"167,107,206", "131,71,169"}, "backdrop uses the web app purples only")

    def test_old_grey_surfaces_are_gone(self):
        frame = (ROOT / "src" / "atlas-web-theme.css").read_text(encoding="utf-8")
        chat_theme = "\n".join(l for l in CHAT.splitlines() if "atlasweb" in l or l.lstrip().startswith("--bg:#0d0e12"))
        for old in ("#0d0e12", "#111013", "#1c1a26", "#1a1722"):
            self.assertNotIn(old, frame)
            self.assertNotIn(old, chat_theme)
        self.assertIn("--bg:#0a080e", CHAT)
        self.assertIn("--aw-bg: #0a080e", frame)


if __name__ == "__main__":
    unittest.main()
