"""Live sidebar: a tool run must show as a task, and Stop on its card must cancel the reply.

Both failed without any message (2026-11-28): the tool loop used a name `cancel` that does not exist
there, and `server.py` used `uuid` while it imports the module as `_uuid`. The `except Exception` around
the sidebar code hid the first one. The last test finds every name of this kind in the two files.
"""
from __future__ import annotations

import builtins
import json
import os
import symtable
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import live_hub
import mcp_chat

CALL_ID = "call_live_1"


class _OneToolMonitor:
    """One online server with one tool. `during_call` runs while the tool is 'working'."""

    def __init__(self, during_call):
        self.during_call = during_call
        self.calls = []

    def status(self):
        tool = {"name": "write_file", "description": "write",
                "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}}}
        return {"online": 1, "configured": 1, "servers": [{"name": "atlas-commander", "state": "online", "tools": [tool]}]}

    def call_tool(self, server, tool, arguments, timeout=60):
        self.calls.append(arguments.get("path"))
        self.during_call()
        return {"status": "OK", "duration_ms": 1.0,
                "result": {"content": [{"type": "text", "text": '{"path":"a.py","created":true}'}]}}


def _tool_tasks(hub):
    snap = hub.snapshot()
    return [t for t in snap["running"] + snap["finished"] if t["kind"] == "mcp"]


def _run_tool_calls(hub, during_call=lambda: None, cancel=None, paths=("a.py",), approval="auto", on_event=None, max_rounds=5):
    """One reply: the model asks for one write_file call per path (same call ids every reply), then answers."""
    replies = []
    monitor = _OneToolMonitor(during_call)

    def complete(payload):
        replies.append(payload)
        if len(replies) > 1:
            return {"choices": [{"message": {"role": "assistant", "content": "Done."}}]}
        calls = [{"id": CALL_ID if n == 0 else f"{CALL_ID}_{n}", "type": "function",
                  "function": {"name": "atlas-commander__write_file",
                               "arguments": json.dumps({"path": path, "content": "x = 1"})}}
                 for n, path in enumerate(paths)]
        return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": calls}}]}

    request = {"model": "coder", "messages": [{"role": "user", "content": "create a.py"}],
               "atlas_conversation_id": "conv_live_names", "atlas_live_harness": True}
    stopped = False
    env = mock.patch.dict(os.environ, {"ATLAS_WRITE_APPROVAL": approval})
    with env, mock.patch.object(mcp_chat, "_get_live_hub", return_value=hub):
        try:
            mcp_chat.run_tool_loop(request, monitor, lambda ev: ev, "127.0.0.1", 8080,
                                   cancel=cancel, complete_fn=complete, on_event=on_event,
                                   max_rounds=max_rounds)
        except mcp_chat.Cancelled:
            stopped = True
    return monitor, stopped


class ToolRunInLiveSidebar(unittest.TestCase):
    def test_tool_run_shows_as_a_running_task(self):
        hub = live_hub.LiveHub()
        seen = {}
        _run_tool_calls(hub, lambda: seen.update(tasks=_tool_tasks(hub)))
        self.assertEqual(len(seen["tasks"]), 1, "the tool run did not register a task in the live hub")
        self.assertEqual(seen["tasks"][0]["status"], "running")
        self.assertIn("write_file", seen["tasks"][0]["title"])

    def test_stop_on_the_task_card_cancels_the_reply(self):
        hub = live_hub.LiveHub()
        cancel = mcp_chat.CancelToken()
        _run_tool_calls(hub, lambda: hub.stop_task(_tool_tasks(hub)[0]["id"]), cancel=cancel)
        self.assertTrue(cancel.is_set(), "Stop on the tool task did not reach the reply's cancel token")

    def test_two_replies_with_the_same_call_id_get_two_tasks(self):
        hub = live_hub.LiveHub()
        _run_tool_calls(hub)
        _run_tool_calls(hub)
        self.assertEqual(len({t["id"] for t in _tool_tasks(hub)}), 2,
                         "a second reply reused the first reply's live task (same upstream call id)")


class StopHoldsBackToolCalls(unittest.TestCase):
    def test_stop_during_one_call_keeps_the_next_call_from_running(self):
        hub = live_hub.LiveHub()
        cancel = mcp_chat.CancelToken()
        monitor, stopped = _run_tool_calls(hub, cancel.set, cancel=cancel, paths=("a.py", "b.py"))
        self.assertEqual(monitor.calls, ["a.py"], "a tool call ran after Stop")
        self.assertTrue(stopped)

    def test_stop_during_the_running_update_keeps_the_tool_from_running(self):
        hub = live_hub.LiveHub()
        cancel = mcp_chat.CancelToken()

        def stop_on_running(steps):
            if any(step.get("status") == "RUNNING" for step in steps):
                cancel.set()

        monitor, stopped = _run_tool_calls(hub, cancel=cancel, on_event=stop_on_running)
        self.assertEqual(monitor.calls, [], "the tool ran although Stop came before it started")
        self.assertTrue(stopped)
        self.assertEqual([t["status"] for t in _tool_tasks(hub)], ["stopped"])

    def test_stop_in_the_last_round_makes_no_closing_model_call(self):
        hub = live_hub.LiveHub()
        cancel = mcp_chat.CancelToken()
        with mock.patch.object(mcp_chat, "_complete") as closing_call:
            _, stopped = _run_tool_calls(hub, cancel.set, cancel=cancel, max_rounds=1)
        closing_call.assert_not_called()
        self.assertTrue(stopped)

    def test_stop_ends_a_wait_for_approval(self):
        hub = live_hub.LiveHub()
        cancel = mcp_chat.CancelToken()
        timer = threading.Timer(0.3, cancel.set)
        timer.start()
        started = time.time()
        try:
            with mock.patch.object(mcp_chat, "APPROVAL_TIMEOUT", 6):
                monitor, stopped = _run_tool_calls(hub, cancel=cancel, approval="ask")
        finally:
            timer.cancel()
        self.assertLess(time.time() - started, 3, "Stop did not end the wait for Approve / Deny")
        self.assertEqual(monitor.calls, [], "the tool ran although the reply was stopped")
        self.assertTrue(stopped)
        self.assertEqual(mcp_chat.pending_approvals(), [], "the approval card stayed after Stop")
        self.assertEqual([t["status"] for t in _tool_tasks(hub)], ["stopped"])


def _unbound_names(path):
    """Names a function reads as globals that the module binds nowhere (scope-aware, like a linter)."""
    top = symtable.symtable(path.read_text(encoding="utf-8"), str(path), "exec")
    known = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__spec__", "__builtins__", "__package__"}
    used = {}

    def walk(table):
        for sym in table.get_symbols():
            if table is top or (sym.is_global() and sym.is_assigned()):
                known.add(sym.get_name())
            elif sym.is_global() and sym.is_referenced():
                used.setdefault(sym.get_name(), table.get_name())
        for child in table.get_children():
            walk(child)

    walk(top)
    return {name: where for name, where in used.items() if name not in known}


class NoUnboundNames(unittest.TestCase):
    def test_server_and_tool_loop_use_no_name_that_is_bound_nowhere(self):
        for name in ("server.py", "mcp_chat.py"):
            with self.subTest(file=name):
                self.assertEqual(_unbound_names(ATLAS_DIR / name), {})


if __name__ == "__main__":
    unittest.main()
