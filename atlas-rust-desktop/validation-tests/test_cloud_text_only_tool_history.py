import no_real_keys  # noqa: F401  (must run before cloud_llm is imported)
"""A text-only Claude call with tool history must still be a request Anthropic accepts.

The tool loop takes `tools` out of its round-limit summary and its empty-answer retry, but the history keeps
its tool_use and tool_result blocks. Anthropic is reported to refuse that with HTTP 400 "Requests which
include `tool_use` or `tool_result` blocks must define tools." The direct Anthropic path therefore declares
the names from the history and sends `tool_choice: none`, so no new call can start.

No network and no real key: both cloud transports are fakes that apply that rule, and every local
transport of the tool loop is replaced.
"""
import copy
import os
import pathlib
import sys
import unittest
from unittest import mock

ATLAS_DIR = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import cloud_llm  # noqa: E402
import mcp_chat  # noqa: E402

SIGNED = {"type": "thinking", "thinking": "plan", "signature": "sig-1"}


def call(call_id, name):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": '{"path":"a.txt"}'}}


def history():
    """Two tool rounds, one tool name used twice, then the loop's text-only instruction."""
    return [
        {"role": "user", "content": "write the files"},
        {"role": "assistant", "content": "", "atlas_thinking_blocks": [SIGNED],
         "tool_calls": [call("t1", "atlas__write_file"), call("t2", "atlas__read_file")]},
        {"role": "tool", "tool_call_id": "t1", "content": "written"},
        {"role": "tool", "tool_call_id": "t2", "content": "read"},
        {"role": "assistant", "content": "", "tool_calls": [call("t3", "atlas__write_file")]},
        {"role": "tool", "tool_call_id": "t3", "content": "written again"},
        {"role": "user", "content": "The MCP tool-round limit was reached. Do not call tools."},
    ]


def blocks_of(body, kind):
    return [b for m in body["messages"] if isinstance(m["content"], list) for b in m["content"] if b["type"] == kind]


class _StrictAnthropic(unittest.TestCase):
    model_env = None  # value for ATLAS_ANTHROPIC_MODEL; None = the default model

    def setUp(self):
        self.sent, self.replies = [], []

        def check(body):
            self.sent.append(copy.deepcopy(body))
            if (blocks_of(body, "tool_use") or blocks_of(body, "tool_result")) and not body.get("tools"):
                raise cloud_llm.CloudError(
                    "cloud model returned HTTP 400: Requests which include `tool_use` or `tool_result` "
                    "blocks must define tools.", 400)
            return self.replies.pop(0) if self.replies else [{"type": "text", "text": "SUMMARY"}]

        env = mock.patch.dict(os.environ, {"ATLAS_CLOUD_SWARM": "1", "ANTHROPIC_API_KEY": "test-ant-key",
                                           "ATLAS_CLOUD_THINKING": "1", "ATLAS_WRITE_APPROVAL": "auto"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ATLAS_ANTHROPIC_MODEL", None)
        if self.model_env:
            os.environ["ATLAS_ANTHROPIC_MODEL"] = self.model_env
        for p in (mock.patch.object(cloud_llm, "_load_store", return_value={"providers": {}}),
                  mock.patch.object(cloud_llm, "_post",
                                    new=lambda url, headers, body, timeout: {"content": check(body)}),
                  mock.patch.object(cloud_llm, "_post_sse",
                                    new=lambda url, headers, body, timeout: iter(
                                        [{"type": "message", "content": check(body)}])),
                  mock.patch.object(cloud_llm, "_opener", side_effect=AssertionError("network used")),
                  mock.patch.object(cloud_llm, "record_success"),
                  mock.patch.object(cloud_llm, "record_failure")):
            p.start()
            self.addCleanup(p.stop)

    def chat(self, messages, **kwargs):
        request = {"model": "cloud:anthropic", "messages": messages}
        request.update(kwargs.pop("extra", {}))
        return cloud_llm.chat_completion(request, **kwargs)[0]["choices"][0]["message"]

    def assert_text_only(self, body):
        self.assertEqual(body["tool_choice"], {"type": "none"})
        self.assertEqual([t["name"] for t in body["tools"]], ["atlas__write_file", "atlas__read_file"])
        for tool in body["tools"]:
            self.assertEqual(tool["input_schema"], {"type": "object"})
        self.assertEqual([b["id"] for b in blocks_of(body, "tool_use")], ["t1", "t2", "t3"])
        self.assertEqual([b["tool_use_id"] for b in blocks_of(body, "tool_result")], ["t1", "t2", "t3"])
        # `tools` is not what it was when Claude signed its thinking, so the signed blocks stay out.
        self.assertEqual(blocks_of(body, "thinking"), [])


class TextOnlyCallTests(_StrictAnthropic):
    def test_declares_history_tools_and_forbids_a_call(self):
        self.assertEqual(self.chat(history())["content"], "SUMMARY")
        self.assertEqual(len(self.sent), 1)
        self.assert_text_only(self.sent[0])

    def test_streamed_with_live_reasoning_is_valid_on_the_first_try(self):
        self.assertEqual(self.chat(history(), on_delta=lambda p: None, on_reasoning=lambda p: None)["content"],
                         "SUMMARY")
        self.assertEqual(len(self.sent), 1)
        self.assert_text_only(self.sent[0])
        self.assertEqual(self.sent[0]["thinking"]["type"], "adaptive")

    def test_request_with_tools_is_unchanged(self):
        tools = [{"type": "function", "function": {"name": "atlas__write_file", "description": "write",
                                                   "parameters": {"type": "object", "properties": {}}}}]
        self.chat(history(), on_reasoning=lambda p: None, extra={"tools": tools, "tool_choice": "auto"})
        body = self.sent[0]
        self.assertEqual(body["tools"], [{"name": "atlas__write_file", "description": "write",
                                          "input_schema": {"type": "object", "properties": {}}}])
        self.assertNotIn("tool_choice", body)
        self.assertEqual(blocks_of(body, "thinking"), [SIGNED])

    def test_chat_without_tool_history_declares_nothing(self):
        self.chat([{"role": "user", "content": "hi"}])
        self.assertNotIn("tools", self.sent[0])
        self.assertNotIn("tool_choice", self.sent[0])


class BudgetModelTextOnlyTests(_StrictAnthropic):
    """A fixed-budget model wants each tool turn to start with its signed block. Those stay out, so thinking does too."""
    model_env = "claude-haiku-4-5"

    def test_no_thinking_setting_without_the_signed_blocks(self):
        messages = history()
        messages[4]["atlas_thinking_blocks"] = [SIGNED]  # every tool turn has one
        self.chat(messages, on_reasoning=lambda p: None)
        self.assertEqual(len(self.sent), 1)
        self.assert_text_only(self.sent[0])
        self.assertNotIn("thinking", self.sent[0])


class FakeMonitor:
    def status(self):
        return {"servers": [{"name": "atlas", "state": "online", "process_running": True,
                             "tools": [{"name": "write_file", "description": "write",
                                        "inputSchema": {"type": "object", "properties": {}}}]}]}

    def call_tool(self, server, tool, args, timeout=45):
        return {"server": server, "tool": tool, "status": "EXECUTED_UNVERIFIED",
                "verification": "not_performed", "result": {"note": "done"}}


class ToolLoopEndToEndTests(_StrictAnthropic):
    """The real tool loop and the real Anthropic request builder, with only the transports faked."""

    def setUp(self):
        super().setUp()

        def no_local(*args, **kwargs):
            raise AssertionError("local model server used")

        for p in (mock.patch.object(mcp_chat, "_post_completion", new=no_local),
                  mock.patch.object(mcp_chat, "_stream_completion", new=no_local),
                  mock.patch.object(mcp_chat, "_is_loaded", new=lambda host, port, model: None),
                  mock.patch.object(mcp_chat.chat_timing, "write")):
            p.start()
            self.addCleanup(p.stop)

    def test_round_limit_summary_reaches_claude(self):
        self.replies = [[{"type": "tool_use", "id": "t1", "name": "atlas__write_file", "input": {}}]]
        request = {"model": "cloud:anthropic", "messages": [{"role": "user", "content": "write a file"}]}
        result, _events = mcp_chat.run_tool_loop(
            request, FakeMonitor(), lambda event: None, "127.0.0.1", 9, max_rounds=1,
            complete_fn=lambda payload: cloud_llm.chat_completion(payload)[0])
        self.assertEqual(result["choices"][0]["message"]["content"], "SUMMARY")
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[-1]["tool_choice"], {"type": "none"})
        self.assertEqual([t["name"] for t in self.sent[-1]["tools"]], ["atlas__write_file"])


if __name__ == "__main__":
    unittest.main()
