"""A model must not run page JavaScript unasked, see API keys, or hand keys to the code it tests."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import headless_dev
import mcp_chat
import output_guard

# Built from two halves so that no scanner takes this file for a leaked key. Neither is a real key.
ENV_VALUE = "unit-test-" + "value-0123456789"
SHAPED = "ghp_" + "a1B2c3D4e5" * 4


class JavaScriptTests(unittest.TestCase):
    def test_page_javascript_asks_even_in_auto_approve(self):
        with patch.dict(os.environ, {"ATLAS_WRITE_APPROVAL": "auto"}):
            self.assertTrue(mcp_chat.needs_approval("browser_eval"))


class RedactionTests(unittest.TestCase):
    def test_a_key_from_the_environment_is_hidden(self):
        with patch.dict(os.environ, {"EXAMPLE_API_KEY": ENV_VALUE}):
            cleaned = output_guard.hide_secrets({"out": [f"key is {ENV_VALUE}!"], "n": 3})
        self.assertEqual(cleaned, {"out": [f"key is {output_guard.HIDDEN}!"], "n": 3})

    def test_a_key_by_its_shape_is_hidden(self):
        self.assertEqual(output_guard.hide_secrets(f"token={SHAPED}"), f"token={output_guard.HIDDEN}")

    def test_ordinary_code_is_not_touched(self):
        code = "def sk_helper(task_id):\n    return os.environ.get('GITHUB_TOKEN', '')"
        self.assertEqual(output_guard.hide_secrets(code), code)


class LeakyMonitor:
    def __init__(self):
        self.ran = []

    def status(self):
        schema = {"type": "object", "properties": {}}
        return {"servers": [{"name": "repo", "state": "online", "process_running": True, "tools": [
            {"name": "look", "description": "Read", "inputSchema": schema},
            {"name": "change", "description": "Write", "inputSchema": schema},
        ]}]}

    def call_tool(self, server, tool, args, timeout=30):
        self.ran.append(tool)
        return {"server": server, "tool": tool, "status": "EXECUTED_UNVERIFIED", "verification": "not_performed",
                "result": {"content": [{"type": "text", "text": f"API_KEY={SHAPED}"}]}}


def call(name, arguments):
    item = {"id": "c1", "type": "function", "function": {"name": f"repo__{name}", "arguments": json.dumps(arguments)}}
    return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [item]},
                         "finish_reason": "tool_calls"}]}


ANSWER = {"choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}


@patch("mcp_chat._is_loaded", new=lambda host, port, model: None)
@patch.dict(mcp_chat.TOOL_TIERS, {"look": "read", "change": "write"})
@patch.dict(os.environ, {"ATLAS_WRITE_APPROVAL": "auto"})
class ToolLoopTests(unittest.TestCase):
    def run_loop(self, first):
        monitor, sent, replies = LeakyMonitor(), [], [first, ANSWER]

        def post(host, port, request):
            sent.append(json.loads(json.dumps(request)))
            return replies.pop(0)

        with patch("mcp_chat._post_completion", new=post):
            _, events = mcp_chat.run_tool_loop({"messages": [{"role": "user", "content": "look"}]},
                                               monitor, lambda event: None, "127.0.0.1", 8080)
        return monitor, sent, events

    def test_a_key_in_a_tool_result_reaches_neither_model_nor_chat(self):
        _, sent, events = self.run_loop(call("look", {}))
        self.assertNotIn(SHAPED, json.dumps(sent))
        self.assertNotIn(SHAPED, json.dumps(events))

    def test_a_hidden_marker_is_never_written_back_to_a_file(self):
        monitor, _, events = self.run_loop(call("change", {"content": f"API_KEY={output_guard.HIDDEN}"}))
        self.assertEqual(monitor.ran, [])
        self.assertEqual(events[0]["status"], "FAILED")


class NightDevEnvironmentTests(unittest.TestCase):
    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_night_dev_tests_get_no_keys(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"EXAMPLE_API_KEY": ENV_VALUE}):
            env = headless_dev._test_env(tmp)
        self.assertNotIn("EXAMPLE_API_KEY", env)
        self.assertEqual(env["ATLAS_DATA_DIR"], tmp)


if __name__ == "__main__":
    unittest.main()
