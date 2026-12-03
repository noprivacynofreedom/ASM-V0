"""Unit tests for MCP tool calling across cloud providers (Gemini, Anthropic, OpenAI-compat) + mcp_chat complete_fn."""
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

ATLAS_DIR = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import cloud_llm
import mcp_chat


SAMPLE_TOOLS = [{
    "type": "function",
    "function": {
        "name": "atlas-commander__read_workspace_file",
        "description": "Read a file",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Relative path"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}]


class CloudMcpToolTests(unittest.TestCase):
    def test_gemini_tools_roundtrip(self):
        captured = []

        def fake_post(url, headers, body, timeout):
            captured.append(body)
            if len(captured) == 1:
                return {"candidates": [{"content": {"parts": [
                    {"functionCall": {"name": "atlas-commander__read_workspace_file", "args": {"path": "INBOX.md"}}}
                ]}}]}
            return {"candidates": [{"content": {"parts": [{"text": "Read INBOX.md successfully."}]}}]}

        with mock.patch.dict(os.environ, {"ATLAS_CLOUD_SWARM": "1", "GEMINI_API_KEY": "test-gem-key"}), \
             mock.patch.object(cloud_llm, "_post", side_effect=fake_post):
            comp1, _ = cloud_llm.chat_completion({
                "model": "cloud:gemini",
                "messages": [{"role": "user", "content": "Read INBOX.md"}],
                "tools": SAMPLE_TOOLS,
            })
            # Verify Gemini schema stripped additionalProperties and uppercased types
            decl = captured[0]["tools"][0]["functionDeclarations"][0]
            self.assertNotIn("additionalProperties", decl["parameters"])
            self.assertEqual(decl["parameters"]["type"], "OBJECT")
            tcs = comp1["choices"][0]["message"]["tool_calls"]
            self.assertEqual(len(tcs), 1)
            self.assertEqual(tcs[0]["function"]["name"], "atlas-commander__read_workspace_file")

            # Round 2 with tool result
            comp2, _ = cloud_llm.chat_completion({
                "model": "cloud:gemini",
                "messages": [
                    {"role": "user", "content": "Read INBOX.md"},
                    comp1["choices"][0]["message"],
                    {"role": "tool", "tool_call_id": tcs[0]["id"], "content": "hello inbox"},
                ],
                "tools": SAMPLE_TOOLS,
            })
            self.assertEqual(comp2["choices"][0]["message"]["content"], "Read INBOX.md successfully.")
            # Verify functionResponse was sent
            last_parts = captured[1]["contents"][-1]["parts"]
            self.assertIn("functionResponse", last_parts[0])

    def test_anthropic_tools_roundtrip(self):
        captured = []

        def fake_post(url, headers, body, timeout):
            captured.append(body)
            if len(captured) == 1:
                return {"content": [{"type": "tool_use", "id": "toolu_1", "name": "atlas-commander__read_workspace_file", "input": {"path": "a.txt"}}]}
            return {"content": [{"type": "text", "text": "Anthropic done."}]}

        with mock.patch.dict(os.environ, {"ATLAS_CLOUD_SWARM": "1", "ANTHROPIC_API_KEY": "test-ant-key"}), \
             mock.patch.object(cloud_llm, "_post", side_effect=fake_post):
            comp1, _ = cloud_llm.chat_completion({
                "model": "cloud:anthropic",
                "messages": [{"role": "user", "content": "Read a.txt"}],
                "tools": SAMPLE_TOOLS,
            })
            self.assertEqual(captured[0]["tools"][0]["name"], "atlas-commander__read_workspace_file")
            tcs = comp1["choices"][0]["message"]["tool_calls"]
            self.assertEqual(tcs[0]["id"], "toolu_1")

            comp2, _ = cloud_llm.chat_completion({
                "model": "cloud:anthropic",
                "messages": [
                    {"role": "user", "content": "Read a.txt"},
                    comp1["choices"][0]["message"],
                    {"role": "tool", "tool_call_id": "toolu_1", "content": "file body"},
                ],
                "tools": SAMPLE_TOOLS,
            })
            self.assertEqual(comp2["choices"][0]["message"]["content"], "Anthropic done.")
            self.assertEqual(captured[1]["messages"][-1]["content"][0]["type"], "tool_result")

    def test_run_tool_loop_with_cloud_complete_fn(self):
        class _FakeMonitor:
            def status(self):
                return {"servers": [{
                    "name": "atlas-commander", "state": "online",
                    "tools": [{"name": "read_workspace_file", "description": "read", "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}}}],
                }]}

            def call_tool(self, server_name, tool_name, arguments=None, timeout=30):
                return {"status": "EXECUTED_UNVERIFIED", "verification": "not_performed",
                        "result": {"content": [{"type": "text", "text": "contents of notes.txt"}]}}

        step = {"n": 0}

        def cloud_complete(payload):
            step["n"] += 1
            if step["n"] == 1:
                return {"choices": [{"message": {
                    "role": "assistant", "content": "",
                    "tool_calls": [{"id": "c1", "type": "function",
                                    "function": {"name": "atlas-commander__read_workspace_file",
                                                 "arguments": json.dumps({"path": "notes.txt"})}}],
                }}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
            return {"choices": [{"message": {"role": "assistant", "content": "Found notes.txt"}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}}

        comp, events = mcp_chat.run_tool_loop(
            {"model": "cloud:gemini", "messages": [{"role": "user", "content": "read notes.txt"}]},
            _FakeMonitor(), lambda ev: ev, "127.0.0.1", 8080, max_rounds=12, complete_fn=cloud_complete,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["tool"], "read_workspace_file")
        self.assertEqual(comp["choices"][0]["message"]["content"], "Found notes.txt")
        self.assertEqual(comp["atlas_usage_total"]["total_tokens"], 40)


if __name__ == "__main__":
    unittest.main()
