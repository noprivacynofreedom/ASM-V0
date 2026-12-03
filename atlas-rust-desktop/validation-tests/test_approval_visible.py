"""A tool call that waits for Approve must be visible: in the reply (a WAITING_APPROVAL step) and in the
Live list (a waiting_approval task), for every tier that asks. And a model whose chat template drops the
tool list must be named, because then no tool call and no approval card can ever happen (test round
2026-12-02: the local DeepSeek answered "Would you like to proceed?" in plain text)."""
import json
import os
import pathlib
import sys
import threading
import time
import unittest
from unittest.mock import patch

ATLAS = pathlib.Path(__file__).resolve().parent.parent / "src-tauri" / "resources" / "atlas"
if str(ATLAS) not in sys.path:
    sys.path.insert(0, str(ATLAS))

import mcp_chat  # noqa: E402


class Monitor:
    """One tool named like a real one, plus enough padding tools that the list is as big as the real one."""

    def __init__(self, tool="web_search", padding=0):
        self.tool, self.padding, self.ran = tool, padding, []

    def status(self):
        tools = [{"name": self.tool, "description": "x", "inputSchema": {"type": "object", "properties": {}}}]
        tools += [{"name": f"pad_{i}", "description": "a long description " * 20,
                   "inputSchema": {"type": "object", "properties": {"a": {"type": "string"}}}} for i in range(self.padding)]
        return {"servers": [{"name": "srv", "state": "online", "process_running": True, "tools": tools}]}

    def call_tool(self, server, tool, args, timeout=30):
        self.ran.append(tool)
        return {"status": "EXECUTED_UNVERIFIED", "result": {"ok": True}}


class Hub:
    def __init__(self):
        self.started = []

    def start_task(self, task_id, **kw):
        self.started.append((task_id, kw.get("status")))

    def finish_task(self, *a, **kw):
        pass


def tool_call(name):
    return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": f"srv__{name}", "arguments": "{}"}}]}}]}


def text(answer, prompt_tokens=None):
    row = {"choices": [{"message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}]}
    if prompt_tokens is not None:
        row["usage"] = {"prompt_tokens": prompt_tokens, "completion_tokens": 20}
    return row


def approve_when_pending(tool, seen_at_click):
    def run():
        for _ in range(6000):
            rows = [r for r in mcp_chat.pending_approvals() if r["tool"] == tool]
            if rows:
                seen_at_click.append(True)
                time.sleep(0.05)  # let the loop publish its steps first, as a person needs a moment too
                mcp_chat.decide_approval(rows[0]["id"], True)
                return
            time.sleep(0.01)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


class WaitingIsVisible(unittest.TestCase):
    def run_loop(self, tool, env=None):
        hub, steps, clicked = Hub(), [], []
        waiting_before_click = []

        def on_event(rows):
            steps.append([r.get("status") for r in rows])

        def approve():
            def run():
                for _ in range(6000):
                    rows = [r for r in mcp_chat.pending_approvals() if r["tool"] == tool]
                    if rows:
                        time.sleep(0.2)  # the loop announces the wait around the gate: give it the time a person takes
                        waiting_before_click.append(any("WAITING_APPROVAL" in s for s in steps)
                                                    and any(st == "waiting_approval" for _id, st in hub.started))
                        mcp_chat.decide_approval(rows[0]["id"], True)
                        return
                    time.sleep(0.01)
            threading.Thread(target=run, daemon=True).start()

        with patch.dict(os.environ, env or {}), patch("mcp_chat._get_live_hub", return_value=hub), \
                patch("mcp_chat._post_completion", side_effect=[tool_call(tool), text("done")]):
            approve()
            mcp_chat.run_tool_loop({"messages": [{"role": "user", "content": "go"}]}, Monitor(tool), lambda e: None,
                                   "127.0.0.1", 1, on_event=on_event)
        return waiting_before_click, steps, hub

    def test_consequential_tool_announces_the_wait(self):
        before, steps, hub = self.run_loop("web_search")
        self.assertEqual(before, [True], "no WAITING_APPROVAL step or Live task while the call waited for Approve")

    def test_write_tool_announces_the_wait(self):
        before, _steps, _hub = self.run_loop("write_file", {"ATLAS_WRITE_APPROVAL": "ask"})
        self.assertEqual(before, [True])

    def test_read_tool_and_auto_write_do_not_wait(self):
        self.assertFalse(mcp_chat.needs_approval("read_workspace_file"))
        with patch.dict(os.environ, {"ATLAS_WRITE_APPROVAL": "auto"}):
            self.assertFalse(mcp_chat.needs_approval("write_file"))
            self.assertTrue(mcp_chat.needs_approval("web_search"))
            self.assertTrue(mcp_chat.needs_approval("a_tool_nobody_listed"))
        with patch.dict(os.environ, {"ATLAS_WRITE_APPROVAL": "ask"}):
            self.assertTrue(mcp_chat.needs_approval("write_file"))


class ToolsDroppedByTheTemplate(unittest.TestCase):
    # Real rows of chat-timing.jsonl (test round 2026-12-02): message chars, tool chars, prompt tokens read.
    def msgs(self, chars):
        return [{"role": "system", "content": "s" * chars}]

    def tools(self, chars):
        return [{"type": "function", "function": {"name": "t", "description": "d" * chars}}]

    def test_deepseek_rows_are_flagged(self):
        for chars, tool_chars, tokens in ((7206, 12925, 1575), (7373, 12835, 1534), (13567, 12835, 2833), (21654, 12835, 3159)):
            self.assertTrue(mcp_chat.tools_ignored(tokens, self.msgs(chars), self.tools(tool_chars - 80)), (chars, tokens))

    def test_models_that_take_tools_are_not_flagged(self):
        for chars, tool_chars, tokens in ((15392, 12224, 7153), (5429, 7676, 3259), (5788, 7676, 3362), (11200, 6052, 3653)):
            self.assertFalse(mcp_chat.tools_ignored(tokens, self.msgs(chars), self.tools(tool_chars - 80)), (chars, tokens))

    def test_small_tool_lists_and_unknown_counts_are_never_flagged(self):
        self.assertFalse(mcp_chat.tools_ignored(10, self.msgs(8000), self.tools(500)))
        self.assertFalse(mcp_chat.tools_ignored(0, self.msgs(8000), self.tools(12000)))

    def test_loop_tells_the_user_and_sse_carries_it(self):
        monitor = Monitor("web_search", padding=40)
        reply = text("Would you like to proceed?", prompt_tokens=1500)
        with patch("mcp_chat._post_completion", side_effect=[reply]):
            completion, _events = mcp_chat.run_tool_loop(
                {"messages": [{"role": "system", "content": "s" * 7000}, {"role": "user", "content": "edit 1.txt"}]},
                monitor, lambda e: None, "127.0.0.1", 1)
        self.assertIn("chat template", completion.get("atlas_notice", ""))
        self.assertEqual(monitor.ran, [])
        sse = mcp_chat.as_sse(completion)
        payload = json.loads(sse.split("data: ")[1])
        self.assertEqual(payload["atlas_notice"], completion["atlas_notice"])
        self.assertIn("atlas_notice", json.loads(mcp_chat.as_sse_trailer(completion).split("data: ")[1]))

    def test_loop_stays_quiet_when_the_prompt_holds_the_tools(self):
        monitor = Monitor("web_search", padding=40)
        reply = text("Hello.", prompt_tokens=9000)
        with patch("mcp_chat._post_completion", side_effect=[reply]):
            completion, _events = mcp_chat.run_tool_loop(
                {"messages": [{"role": "system", "content": "s" * 7000}, {"role": "user", "content": "hi"}]},
                monitor, lambda e: None, "127.0.0.1", 1)
        self.assertNotIn("atlas_notice", completion)


if __name__ == "__main__":
    unittest.main()
