"""Live sidebar: live reply state, a quiet Background list, a document search that closes, thin scrollbars."""
import re
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "features" / "live-sidebar"
RAIL = (SRC / "LiveSidebar.tsx").read_text(encoding="utf-8")
TABS = (SRC / "LiveReplyTabs.tsx").read_text(encoding="utf-8")
CSS = (SRC / "live-sidebar.css").read_text(encoding="utf-8")
CHAT = (SRC.parents[2] / "src-tauri" / "resources" / "atlas" / "index.html").read_text(encoding="utf-8")


class ReplyTabs(unittest.TestCase):
    def test_tool_steps_arrive_live(self):
        self.assertIn("addEventListener('task.steps'", RAIL)
        self.assertIn("reply.steps", TABS)

    def test_each_tab_shows_recorded_facts_not_only_a_model_summary(self):
        for label in ("Asked", "Answered by", "Tool steps", "Result", "Problems"):
            self.assertIn(label, TABS)
        self.assertNotIn("Cloud models do not send it to Atlas", TABS)


class QuietBackground(unittest.TestCase):
    def test_cards_never_get_squashed(self):
        self.assertRegex(CSS, r"\.ls-scroll > \* \{\s*flex: 0 0 auto;")

    def test_finished_cards_close_themselves(self):
        self.assertIn("expandedIds[task.id] ?? isRunningTask(task)", RAIL.replace("\n", " "))
        self.assertNotIn("next[t.id] = true", RAIL)

    def test_a_long_finished_list_is_cut_short(self):
        self.assertIn("FINISHED_PREVIEW", RAIL)

    def test_no_document_is_pinned_by_itself(self):
        self.assertNotIn("initializedTabsRef", RAIL)


class Picker(unittest.TestCase):
    def test_search_closes_on_outside_click_chat_click_and_escape(self):
        effect = RAIL[RAIL.index("if (!pickerOpen) return;"):]
        effect = effect[:effect.index("}, [pickerOpen]);")]
        for needle in ("'pointerdown'", "'blur'", "'Escape'"):
            self.assertIn(needle, effect)


class Scrollbars(unittest.TestCase):
    def test_sidebar_uses_one_thin_bar_without_arrows(self):
        # Chromium ignores ::-webkit-scrollbar (and shows the Windows bar with arrows) once these are set.
        self.assertNotIn("scrollbar-width: thin", CSS)
        self.assertNotIn("scrollbar-color", CSS)
        self.assertRegex(CSS, r"\.ls-rail ::-webkit-scrollbar-button \{\s*display: none;")

    def test_chat_stream_bar_can_use_the_slim_style(self):
        rule = re.search(r"^#log\{[^}]*scrollbar[^}]*\}", CHAT, re.M).group(0)
        self.assertEqual(rule, "#log{scrollbar-width:auto;scrollbar-color:auto}")


if __name__ == "__main__":
    unittest.main()
