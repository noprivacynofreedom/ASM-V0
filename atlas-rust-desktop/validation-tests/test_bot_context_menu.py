"""Edit bot lives in a right-click menu on each bot card, not in the chat header."""
import pathlib
import re
import unittest

HTML = (pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas" / "index.html").read_text(encoding="utf-8")


class BotContextMenuTests(unittest.TestCase):
    def test_header_has_no_edit_bot_button(self):
        self.assertNotIn('id="editBot"', HTML)
        self.assertNotIn('$("#editBot")', HTML)

    def test_menu_has_edit_duplicate_delete(self):
        m = re.search(r'<div id="botMenu"[^>]*role="menu"[^>]*>(.*?)</div>', HTML)
        self.assertIsNotNone(m, "bot menu markup missing")
        acts = re.findall(r'role="menuitem"[^>]*data-bot-act="(\w+)"', m.group(1))
        self.assertEqual(acts, ["edit", "dup", "del"])

    def test_each_bot_card_opens_the_menu_by_mouse_and_keyboard(self):
        body = HTML[HTML.index("function renderBots(){"):HTML.index("function swarmBadge(")]
        self.assertIn('el.addEventListener("contextmenu", e => openBotMenu(e, b.id, el));', body)
        self.assertIn('e.key === "ContextMenu" || (e.shiftKey && e.key === "F10")', body)

    def test_menu_actions_reuse_the_existing_bot_actions(self):
        h = HTML[HTML.index('$("#botMenu").addEventListener("click"'):]
        h = h[:h.index("});")]
        self.assertIn("openEditor()", h)
        self.assertIn('$("#dupBot").onclick()', h)
        self.assertIn('$("#delBot").onclick()', h)

    def test_menu_closes_on_escape_and_outside_click(self):
        self.assertIn('if (e.key === "Escape"){ e.preventDefault(); closeBotMenu(true); }', HTML)
        self.assertIn('if (!e.target.closest("#botMenu")) closeBotMenu(false);', HTML)


if __name__ == "__main__":
    unittest.main()
