"""write_file / write_project_file / patch_file: create/edit safely, stay inside root, refuse protected paths."""
import importlib.util, json, os, pathlib, sys, tempfile, unittest
from unittest import mock

ATLAS_DIR = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
SRC = ATLAS_DIR / "src" / "mcp_commander.py"
# Before the class-level patch below: mock.patch imports mcp_chat when each test starts, so a standalone run
# of this file needs the shipped backend on sys.path first.
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))


def load(root, readonly=""):
    os.environ["ATLAS_WORKSPACE"] = str(root)
    os.environ["ATLAS_COMMANDER_READONLY"] = readonly
    spec = importlib.util.spec_from_file_location("cmd_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.m = load(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_both_names_create_file_and_folders(self):
        for name, rel in (("write_file", "a/b.txt"), ("write_project_file", "c.txt")):
            out = self.m.call_tool(name, {"path": rel, "content": "héllo"})
            self.assertTrue(out["created"])
            self.assertEqual((self.root / rel).read_text(encoding="utf-8"), "héllo")

    def test_existing_file_needs_overwrite(self):
        self.m.call_tool("write_file", {"path": "x.txt", "content": "1"})
        with self.assertRaises(ValueError):
            self.m.call_tool("write_file", {"path": "x.txt", "content": "2"})
        out = self.m.call_tool("write_file", {"path": "x.txt", "content": "2", "overwrite": True})
        self.assertTrue(out["overwritten"])
        self.assertEqual((self.root / "x.txt").read_text(), "2")
        self.assertFalse(list(self.root.glob("*.atlas-tmp")))

    def test_refuses_outside_secret_and_git(self):
        for bad in ("../evil.txt", ".env", ".git/config", "node_modules/x.js", "k.pem", "."):
            with self.assertRaises(ValueError, msg=bad):
                self.m.call_tool("write_file", {"path": bad, "content": "x"})

    def test_bad_arguments_and_size(self):
        with self.assertRaises(ValueError):
            self.m.call_tool("write_file", {"path": "x.txt"})
        with self.assertRaises(ValueError):
            self.m.call_tool("write_file", {"path": "x.txt", "content": "a" * (self.m.MAX_WRITE_BYTES + 1)})

    def test_readonly_switch_hides_and_blocks(self):
        m = load(self.root, "1")
        self.assertFalse([t for t in m.tool_definitions() if t["name"] in m.WRITE_TOOLS])
        with self.assertRaises(ValueError):
            m.call_tool("write_file", {"path": "x.txt", "content": "x"})

    def test_tools_listed_and_json_rpc(self):
        names = {t["name"] for t in self.m.tool_definitions()}
        self.assertTrue({"write_file", "write_project_file", "patch_file"} <= names)

    def test_overwrite_coercion_and_write_project_file_default(self):
        self.m.call_tool("write_file", {"path": "x.txt", "content": "1"})
        for truthy in ("true", "TRUE", "1", "yes"):
            out = self.m.call_tool("write_file", {"path": "x.txt", "content": truthy, "overwrite": truthy})
            self.assertTrue(out["overwritten"])
            self.assertEqual((self.root / "x.txt").read_text(encoding="utf-8"), truthy)
        out = self.m.call_tool("write_project_file", {"path": "x.txt", "content": "project-default"})
        self.assertTrue(out["overwritten"])
        self.assertEqual((self.root / "x.txt").read_text(encoding="utf-8"), "project-default")
        with self.assertRaises(ValueError):
            self.m.call_tool("write_project_file", {"path": "x.txt", "content": "blocked", "overwrite": False})

    def test_path_key_aliases_and_leading_slash(self):
        self.m.call_tool("write_file", {"file_path": "alias1.txt", "content": "a"})
        self.m.call_tool("write_file", {"filename": "alias2.txt", "content": "b"})
        self.m.call_tool("write_file", {"path": "", "target": "alias3.txt", "content": "c"})
        self.assertEqual((self.root / "alias1.txt").read_text(encoding="utf-8"), "a")
        self.assertEqual((self.root / "alias2.txt").read_text(encoding="utf-8"), "b")
        self.assertEqual((self.root / "alias3.txt").read_text(encoding="utf-8"), "c")
        if os.name == "nt":
            self.m.call_tool("write_file", {"path": "/sub/win.txt", "content": "slash"})
            self.m.call_tool("write_file", {"path": "\\sub\\win2.txt", "content": "backslash"})
            self.assertEqual((self.root / "sub" / "win.txt").read_text(encoding="utf-8"), "slash")
            self.assertEqual((self.root / "sub" / "win2.txt").read_text(encoding="utf-8"), "backslash")
            with self.assertRaises(ValueError):
                self.m.call_tool("write_file", {"path": "/../escape.txt", "content": "x"})

    def test_patch_file_and_guards(self):
        self.m.call_tool("write_file", {"path": "app.py", "content": "a = 1\nb = 2\na = 1\n"})
        out = self.m.call_tool("patch_file", {"file_path": "app.py", "old_text": "a = 1", "new_text": "a = 42"})
        self.assertTrue(out["patched"])
        self.assertEqual(out["path"], "app.py")
        self.assertEqual((self.root / "app.py").read_text(encoding="utf-8"), "a = 42\nb = 2\na = 1\n")
        with self.assertRaises(ValueError):
            self.m.call_tool("patch_file", {"path": "app.py", "old_text": "not-present", "new_text": "x"})
        with self.assertRaises(ValueError):
            self.m.call_tool("patch_file", {"path": "missing.py", "old_text": "a", "new_text": "b"})
        for bad in ("../evil.txt", ".env", ".git/config", "node_modules/x.js", "."):
            with self.assertRaises(ValueError, msg=bad):
                self.m.call_tool("patch_file", {"path": bad, "old_text": "a", "new_text": "b"})
        ro = load(self.root, "1")
        with self.assertRaises(ValueError):
            ro.call_tool("patch_file", {"path": "app.py", "old_text": "b = 2", "new_text": "b = 3"})

    def test_temp_file_cleaned_up_on_replace_failure(self):
        with mock.patch.object(self.m.os, "replace", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                self.m.call_tool("write_file", {"path": "locked.txt", "content": "data"})
        self.assertFalse(list(self.root.glob("*.atlas-tmp")))


# Never ask the live llama-swap which models are loaded (Atlas may be open on this PC).
@mock.patch("mcp_chat._is_loaded", new=lambda host, port, model: None)
class McpChatRoundLimitTests(unittest.TestCase):
    def test_patch_file_tier_and_round_limit_12(self):
        if str(ATLAS_DIR) not in sys.path:
            sys.path.insert(0, str(ATLAS_DIR))
        import mcp_chat

        self.assertEqual(mcp_chat.tool_tier("patch_file"), "write")

        class _FakeMonitor:
            def status(self):
                return {"servers": [{
                    "name": "atlas-commander", "state": "online",
                    "tools": [{"name": "read_workspace_file", "description": "read", "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}}}],
                }]}

            def call_tool(self, server_name, tool_name, arguments=None, timeout=30):
                return {"status": "EXECUTED_UNVERIFIED", "verification": "not_performed", "result": {"content": [{"type": "text", "text": "ok"}]}}

        calls = {"n": 0}

        def fake_complete(host, port, req):
            calls["n"] += 1
            if req.get("tools"):
                return {"choices": [{"message": {
                    "role": "assistant", "content": "",
                    "tool_calls": [{"id": f"c{calls['n']}", "type": "function",
                                    "function": {"name": "atlas-commander__read_workspace_file",
                                                 "arguments": json.dumps({"path": f"f{calls['n']}.txt"})}}],
                }}]}
            return {"choices": [{"message": {"role": "assistant", "content": "done"}}]}

        with mock.patch.object(mcp_chat, "_post_completion", side_effect=fake_complete):
            _comp, events = mcp_chat.run_tool_loop(
                {"model": "test", "messages": [{"role": "user", "content": "go"}]},
                _FakeMonitor(), lambda ev: ev, "127.0.0.1", 8080, max_rounds=20,
            )
        # 12 tool rounds + 1 final no-tools summary round = 13 upstream calls
        self.assertEqual(len(events), 12)
        self.assertEqual(calls["n"], 13)


class WebSearchTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        for k in ("ATLAS_BRAVE_API_KEY", "ATLAS_SEARXNG_URL", "ATLAS_COMMANDER_OFFLINE"):
            os.environ.pop(k, None)
        self.m = load(pathlib.Path(self.d.name))

    def tearDown(self):
        os.environ.pop("ATLAS_COMMANDER_OFFLINE", None)
        self.d.cleanup()

    def test_parse_brave_and_searxng(self):
        brave = {"web": {"results": [{"title": "A <b>x</b>", "url": "https://a.test", "description": "d &amp; e"}]}}
        searx = {"results": [{"title": "B", "url": "https://b.test", "content": "c"}]}
        self.assertEqual(self.m.parse_search_results(brave, 5), [{"title": "A x", "url": "https://a.test", "snippet": "d & e"}])
        self.assertEqual(self.m.parse_search_results(searx, 5)[0]["snippet"], "c")

    def test_not_configured_and_empty_query(self):
        with self.assertRaises(ValueError) as ctx:
            self.m.call_tool("web_search", {"query": "x"})
        self.assertIn("ATLAS_BRAVE_API_KEY", str(ctx.exception))
        with self.assertRaises(ValueError):
            self.m.call_tool("web_search", {"query": " "})

    def test_offline_switch(self):
        os.environ["ATLAS_COMMANDER_OFFLINE"] = "1"
        self.assertFalse([t for t in self.m.tool_definitions() if t["name"] == "web_search"])
        with self.assertRaises(ValueError):
            self.m.call_tool("web_search", {"query": "x"})


if __name__ == "__main__":
    unittest.main()
