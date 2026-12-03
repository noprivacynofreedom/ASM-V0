"""summarize_tool_events must carry the backend's duplicate_suppressed marker through to the
client (as a strict bool), or the amber "no action needed" styling never fires for a real skip."""
import sys
import unittest
from pathlib import Path

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import mcp_chat


class DuplicateSuppressedFlagTests(unittest.TestCase):
    def test_flag_is_preserved_as_strict_true(self):
        rows = mcp_chat.summarize_tool_events([
            {"tool": "web_search", "status": "FAILED", "error": "Duplicate: ...", "duplicate_suppressed": True},
        ])
        self.assertIs(rows[0]["duplicate_suppressed"], True)

    def test_absent_flag_is_strict_false(self):
        rows = mcp_chat.summarize_tool_events([
            {"tool": "web_search", "status": "FAILED", "error": "connection refused"},
        ])
        self.assertIs(rows[0]["duplicate_suppressed"], False)

    def test_truthy_but_not_true_is_coerced_to_false(self):
        # Only the real backend marker (is True) should count, not a stray truthy value.
        rows = mcp_chat.summarize_tool_events([
            {"tool": "web_search", "status": "FAILED", "error": "x", "duplicate_suppressed": "yes"},
        ])
        self.assertIs(rows[0]["duplicate_suppressed"], False)


if __name__ == "__main__":
    unittest.main()
