"""A local model must not spend its whole reply on thinking or on repeating the same tool call.

Measured on the installed app 2026-12-03: replies of 8192 tokens with 31,000 characters of thinking,
no answer and no tool call (about 280 s each), and runs that kept asking for git_status again.
"""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import mcp_chat
import output_guard


class ThinkingBudgetTests(unittest.TestCase):
    def test_thinking_request_gets_a_budget(self):
        request = {}
        output_guard.cap_thinking(request)
        self.assertEqual(request["thinking_budget_tokens"], output_guard.THINKING_BUDGET)

    def test_caller_value_is_kept(self):
        request = {"thinking_budget_tokens": 100}
        output_guard.cap_thinking(request)
        self.assertEqual(request["thinking_budget_tokens"], 100)

    def test_thinking_off_gets_no_budget(self):
        request = {"chat_template_kwargs": {"enable_thinking": False}}
        output_guard.cap_thinking(request)
        self.assertNotIn("thinking_budget_tokens", request)

    def test_zero_in_the_environment_turns_the_cap_off(self):
        request = {}
        with patch.dict(os.environ, {"ATLAS_THINKING_BUDGET": "0"}):
            output_guard.cap_thinking(request)
        self.assertNotIn("thinking_budget_tokens", request)


class FakeMonitor:
    def __init__(self):
        self.ran = []

    def status(self):
        schema = {"type": "object", "properties": {}}
        return {"servers": [{"name": "repo", "state": "online", "process_running": True, "tools": [
            {"name": "look", "description": "Read state", "inputSchema": schema},
            {"name": "change", "description": "Change state", "inputSchema": schema},
        ]}]}

    def call_tool(self, server, tool, args, timeout=30):
        self.ran.append(tool)
        return {"server": server, "tool": tool, "status": "EXECUTED_UNVERIFIED",
                "verification": "not_performed", "result": {"content": [{"type": "text", "text": "ok"}]}}


def tool_call(name, number):
    call = {"id": f"c{number}", "type": "function", "function": {"name": f"repo__{name}", "arguments": "{}"}}
    message = {"role": "assistant", "content": None, "tool_calls": [call]}
    return {"choices": [{"message": message, "finish_reason": "tool_calls"}]}


ANSWER = {"choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}


@patch("mcp_chat._is_loaded", new=lambda host, port, model: None)
@patch.dict(mcp_chat.TOOL_TIERS, {"look": "read", "change": "write"})
@patch.dict(os.environ, {"ATLAS_WRITE_APPROVAL": "auto"})
class ToolLoopTests(unittest.TestCase):
    def run_loop(self, replies):
        monitor, sent = FakeMonitor(), []

        def post(host, port, request):
            sent.append(json.loads(json.dumps(request)))
            return json.loads(json.dumps(replies.pop(0) if replies else ANSWER))

        with patch("mcp_chat._post_completion", new=post):
            result, events = mcp_chat.run_tool_loop(
                {"messages": [{"role": "user", "content": "check the repo"}]},
                monitor, lambda event: None, "127.0.0.1", 8080, max_rounds=12)
        return monitor, sent, events, result

    def test_tool_rounds_send_the_thinking_budget(self):
        _, sent, _, _ = self.run_loop([ANSWER])
        self.assertEqual(sent[0]["thinking_budget_tokens"], output_guard.THINKING_BUDGET)

    def test_same_read_runs_again_after_a_change(self):
        replies = [tool_call("look", 1), tool_call("change", 2), tool_call("look", 3)]
        monitor, _, _, _ = self.run_loop(replies)
        self.assertEqual(monitor.ran, ["look", "change", "look"])

    def test_same_change_is_still_run_only_once(self):
        replies = [tool_call("change", 1), tool_call("change", 2)]
        monitor, _, _, _ = self.run_loop(replies)
        self.assertEqual(monitor.ran, ["change"])

    def test_three_repeats_in_a_row_end_the_tool_rounds(self):
        replies = [tool_call("look", number) for number in range(1, 10)]
        monitor, sent, events, _ = self.run_loop(replies[:4])
        self.assertEqual(monitor.ran, ["look"])
        self.assertEqual(len(events), 4)
        self.assertEqual(len(sent), 5)            # 4 tool rounds, then one closing call
        self.assertNotIn("tools", sent[-1])       # the closing call cannot call tools again


if __name__ == "__main__":
    unittest.main()
