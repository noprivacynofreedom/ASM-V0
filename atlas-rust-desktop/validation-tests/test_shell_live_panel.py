"""Live panel of the desktop shell: the resize edge (item 16) and THIS CHAT / ALL CHATS (item 17).

These are source checks, so CI can run them without a browser. The behaviour itself is proved by
e2e_shell_live_panel.mjs (headless browser, faked Atlas): drag over the chat frame, switch chats, stop a task.
"""
import re
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "features" / "live-sidebar"
RAIL = (SRC / "LiveSidebar.tsx").read_text(encoding="utf-8")
CSS = (SRC / "live-sidebar.css").read_text(encoding="utf-8")


class ResizeEdge(unittest.TestCase):
    """The chat is an iframe. A window mousemove listener stops getting events once the pointer is over it,
    so the panel moved 2-3 px per drag. The edge must capture the pointer and a shield must cover the frame."""

    def test_edge_captures_the_pointer(self):
        self.assertIn("setPointerCapture", RAIL)
        for handler in ("onPointerDown", "onPointerMove", "onPointerUp", "onPointerCancel", "onLostPointerCapture"):
            self.assertIn(handler + "={", RAIL, handler)

    def test_no_window_mousemove_drag(self):
        self.assertNotIn("addEventListener('mousemove'", RAIL)
        self.assertNotIn("onMouseDown={() => setDragging", RAIL)

    def test_a_shield_covers_the_frame_while_dragging(self):
        self.assertIn("{dragging && <div className=\"ls-drag-shield\"", RAIL)
        rule = re.search(r"\.ls-drag-shield\s*\{([^}]*)\}", CSS).group(1)
        self.assertIn("position: fixed", rule)
        self.assertIn("inset: 0", rule)

    def test_edge_works_with_the_keyboard(self):
        sep = RAIL[RAIL.index('role="separator"'):]
        sep = sep[:sep.index("/>")]
        for part in ("tabIndex={0}", "aria-valuenow", "onKeyDown={onEdgeKey}"):
            self.assertIn(part, sep)
        for key in ("ArrowLeft", "ArrowRight"):
            self.assertIn(key, RAIL)

    def test_width_is_kept_inside_its_limits_and_saved(self):
        self.assertIn("Math.min(MAX_WIDTH, Math.max(MIN_WIDTH", RAIL)
        self.assertIn("localStorage.setItem(WIDTH_KEY", RAIL)


class ThisChatFilter(unittest.TestCase):
    def test_a_run_with_no_chat_does_not_belong_to_this_chat(self):
        body = RAIL[RAIL.index("export function taskInChat"):]
        body = body[:body.index("}\n")]
        self.assertIn("task.conversation_id === chatId", body)
        self.assertIn("!!chatId", body)
        self.assertNotIn("!t.conversation_id ||", RAIL)

    def test_no_open_chat_never_shows_everything(self):
        self.assertNotIn("scope === 'chat' && activeChatId", RAIL)
        self.assertIn("No chat is open.", RAIL)

    def test_two_buttons_say_which_view_is_on_and_how_many_tasks_it_holds(self):
        group = RAIL[RAIL.index('className="ls-scope"'):]
        group = group[:group.index("</div>")]
        self.assertEqual(group.count("aria-pressed="), 2)
        self.assertIn("THIS CHAT", group)
        self.assertIn("ALL CHATS", group)
        self.assertEqual(group.count("ls-count"), 2)
        self.assertNotIn("setScope((s) =>", RAIL)  # one toggle that names the current state is what confused the tester


if __name__ == "__main__":
    unittest.main()
