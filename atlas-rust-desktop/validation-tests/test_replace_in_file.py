"""replace_in_file: dependency-free SEARCH/REPLACE matcher + tool wiring.

The matcher is a pure function (old_content, diff_text) -> (new_content, notes):
exact match first, then a per-line whitespace-stripped retry. No fuzzy anchor tier.
Failures raise ReplaceError (a ValueError) with a message that tells the model to retry.
"""
import importlib.util, os, pathlib, sys, tempfile, unittest

ATLAS_DIR = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
MATCHER_SRC = ATLAS_DIR / "src" / "replace_in_file.py"
CMD_SRC = ATLAS_DIR / "src" / "mcp_commander.py"
sys.path.insert(0, str(ATLAS_DIR))  # so mcp_chat's own imports (chat_timing, ...) resolve


def load(src, name):
    spec = importlib.util.spec_from_file_location(name, src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def block(search, replace):
    return f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE"


class MatcherTests(unittest.TestCase):
    def setUp(self):
        self.m = load(MATCHER_SRC, "replace_in_file_under_test")

    def test_exact_single_block(self):
        old = "def f():\n    return 1\n"
        new, notes = self.m.apply_search_replace(old, block("    return 1", "    return 2"))
        self.assertEqual(new, "def f():\n    return 2\n")
        self.assertEqual(notes, [])

    def test_whitespace_tolerant_match_is_noted(self):
        # File is indented with a tab; the model's SEARCH uses spaces. strip() matches.
        old = "def f():\n\treturn 1\n"
        new, notes = self.m.apply_search_replace(old, block("    return 1", "\treturn 2"))
        self.assertEqual(new, "def f():\n\treturn 2\n")
        self.assertTrue(notes, "a whitespace-tolerant match must be reported in notes")

    def test_multiple_blocks_applied_in_order(self):
        old = "a\nb\nc\nd\n"
        diff = block("a", "A") + "\n" + block("c", "C")
        new, _ = self.m.apply_search_replace(old, diff)
        self.assertEqual(new, "A\nb\nC\nd\n")

    def test_repeated_search_maps_to_successive_regions(self):
        old = "x\nx\n"
        diff = block("x", "first") + "\n" + block("x", "second")
        new, _ = self.m.apply_search_replace(old, diff)
        self.assertEqual(new, "first\nsecond\n")

    def test_search_not_found_raises(self):
        with self.assertRaises(self.m.ReplaceError) as cm:
            self.m.apply_search_replace("hello\n", block("goodbye", "hi"))
        self.assertIn("not found", str(cm.exception).lower())

    def test_malformed_markers_raise(self):
        bad = "<<<<<<< SEARCH\nfoo\n>>>>>>> REPLACE"  # no ======= divider
        with self.assertRaises(self.m.ReplaceError):
            self.m.apply_search_replace("foo\n", bad)

    def test_empty_diff_raises(self):
        with self.assertRaises(self.m.ReplaceError):
            self.m.apply_search_replace("foo\n", "   \n")

    def test_noop_result_raises(self):
        with self.assertRaises(self.m.ReplaceError):
            self.m.apply_search_replace("foo\n", block("foo", "foo"))

    def test_replacement_with_marker_text_is_not_reparsed(self):
        old = "placeholder\n"
        payload = "line with ======= inside"
        new, _ = self.m.apply_search_replace(old, block("placeholder", payload))
        self.assertEqual(new, payload + "\n")


class WiringTests(unittest.TestCase):
    """The tool must route through the same guards + atomic write as patch_file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name).resolve()
        os.environ["ATLAS_WORKSPACE"] = str(self.root)
        os.environ["ATLAS_COMMANDER_READONLY"] = ""
        self.cmd = load(CMD_SRC, "cmd_replace_under_test")

    def tearDown(self):
        self.tmp.cleanup()

    def test_replace_in_file_edits_through_tool(self):
        (self.root / "f.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        out = self.cmd.call_tool("replace_in_file", {"path": "f.py", "diff": block("    return 1", "    return 2")})
        self.assertTrue(out["patched"])
        self.assertEqual((self.root / "f.py").read_text(encoding="utf-8"), "def f():\n    return 2\n")
        self.assertIn("_ui_diff", out)

    def test_missing_file_is_recoverable_error(self):
        with self.assertRaises(ValueError):
            self.cmd.call_tool("replace_in_file", {"path": "nope.py", "diff": block("x", "y")})

    def test_search_not_found_is_recoverable_error(self):
        (self.root / "f.py").write_text("hello\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.cmd.call_tool("replace_in_file", {"path": "f.py", "diff": block("goodbye", "hi")})

    def test_protected_path_refused(self):
        with self.assertRaises(ValueError):
            self.cmd.call_tool("replace_in_file", {"path": ".git/config", "diff": block("a", "b")})

    def test_registered_as_write_tier(self):
        import mcp_chat
        self.assertEqual(mcp_chat.tool_tier("replace_in_file"), "write")


if __name__ == "__main__":
    unittest.main()
