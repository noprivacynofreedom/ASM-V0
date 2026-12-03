"""Unit tests for Phase 3: Live mid-reply step SSE events & in-app control UI contract."""
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import mcp_chat


class _FakeMonitor:
    def __init__(self, call_fn):
        self._call_fn = call_fn

    def status(self):
        return {
            "servers": [{
                "name": "demo-srv",
                "state": "online",
                "tools": [{
                    "name": "run_probe",
                    "description": "Run a probe command",
                    "inputSchema": {"type": "object", "properties": {"cmd": {"type": "string"}}},
                }],
            }]
        }

    def call_tool(self, server, tool, arguments, timeout=60):
        return self._call_fn(server, tool, arguments, timeout)


class LiveStepSseContractTests(unittest.TestCase):
    def test_emits_running_step_before_tool_completes_and_includes_result_preview(self):
        entered = threading.Event()
        release = threading.Event()
        snapshots = []

        def fake_call(server, tool, arguments, timeout):
            entered.set()
            release.wait(timeout=3.0)
            return {
                "status": "COMPLETED",
                "duration_ms": 42.5,
                "result": {"stdout": "all tests passed\n", "stderr": ""},
            }

        def on_event(summary):
            snapshots.append([dict(ev) for ev in summary])
            if summary and summary[-1].get("status") == "RUNNING":
                release.set()

        round_no = [0]

        def fake_complete(payload):
            round_no[0] += 1
            if round_no[0] == 1:
                return {
                    "id": "chatcmpl-1",
                    "model": "test-model",
                    "choices": [{
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "call_live_1",
                                "type": "function",
                                "function": {
                                    "name": "demo-srv__run_probe",
                                    "arguments": '{"cmd":"pytest -q"}',
                                },
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                }
            return {
                "id": "chatcmpl-2",
                "model": "test-model",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Done!"},
                    "finish_reason": "stop",
                }],
            }

        with mock.patch.dict(mcp_chat.TOOL_TIERS, {"run_probe": "read"}):
            completion, events = mcp_chat.run_tool_loop(
                request={"model": "test-model", "messages": [{"role": "user", "content": "check"}]},
                monitor=_FakeMonitor(fake_call),
                record=lambda ev: ev,
                host="127.0.0.1",
                port=8080,
                max_rounds=3,
                on_event=on_event,
                complete_fn=fake_complete,
            )

        self.assertTrue(entered.is_set(), "tool was never called")
        self.assertGreaterEqual(len(snapshots), 2, f"expected RUNNING then COMPLETED snapshots, got {snapshots}")

        first = snapshots[0][0]
        self.assertEqual(first["status"], "RUNNING")
        self.assertEqual(first["tool"], "run_probe")
        self.assertEqual(first["server"], "demo-srv")
        self.assertIn("pytest -q", first["args_preview"])
        self.assertIsNotNone(first["started_at"])
        self.assertIsNotNone(first["elapsed_ms"])
        self.assertEqual(first["round"], 1)
        self.assertEqual(first["trace_id"], "call_live_1")

        final = snapshots[-1][0]
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["duration_ms"], 42.5)
        self.assertIn("all tests passed", final["result_preview"] or "")
        self.assertEqual(len(events), 1)
        self.assertIn("atlas_tool_events", completion)

    def test_emits_failed_step_with_error_preview(self):
        snapshots = []

        def failing_call(server, tool, arguments, timeout):
            raise RuntimeError("boom: exit code 2")

        round_no = [0]

        def fake_complete(payload):
            round_no[0] += 1
            if round_no[0] == 1:
                return {
                    "id": "chatcmpl-err-1",
                    "model": "test-model",
                    "choices": [{
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "call_err_1",
                                "type": "function",
                                "function": {"name": "demo-srv__run_probe", "arguments": '{"cmd":"bad"}'},
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                }
            return {
                "id": "chatcmpl-err-2",
                "model": "test-model",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Handled error."},
                    "finish_reason": "stop",
                }],
            }

        with mock.patch.dict(mcp_chat.TOOL_TIERS, {"run_probe": "read"}):
            mcp_chat.run_tool_loop(
                request={"model": "test-model", "messages": [{"role": "user", "content": "fail"}]},
                monitor=_FakeMonitor(failing_call),
                record=lambda ev: ev,
                host="127.0.0.1",
                port=8080,
                max_rounds=3,
                on_event=lambda s: snapshots.append([dict(ev) for ev in s]),
                complete_fn=fake_complete,
            )

        self.assertEqual(snapshots[0][0]["status"], "RUNNING")
        self.assertEqual(snapshots[-1][0]["status"], "FAILED")
        self.assertIn("boom: exit code 2", snapshots[-1][0]["error"] or "")

    def test_summarize_tool_events_computes_live_elapsed_and_mcp_content(self):
        started = time.time() - 0.5
        out = mcp_chat.summarize_tool_events([
            {
                "tool": "slow_step",
                "server": "srv",
                "status": "RUNNING",
                "started_at": started,
                "args_preview": "x=1",
                "call_id": "c1",
            },
            {
                "tool": "read_doc",
                "server": "srv",
                "status": "COMPLETED",
                "duration_ms": 12.3,
                "result": {"content": [{"type": "text", "text": "hello world"}]},
                "call_id": "c2",
            },
        ])
        self.assertGreaterEqual(out[0]["elapsed_ms"], 400.0)
        self.assertIsNone(out[0]["duration_ms"])
        self.assertEqual(out[1]["result_preview"], "hello world")
        self.assertEqual(out[1]["elapsed_ms"], 12.3)

    def test_index_html_wires_phase3_live_steps_and_control_panel(self):
        html = (ATLAS_DIR / "index.html").read_text(encoding="utf-8")
        for needle in (
            "function renderToolStepRowHtml(",
            "openStepKeys",
            'id="runtimeBtn"',
            'id="runtimePanel"',
            "function renderProblemSolutionAlert(",
            "/api/system/runtime",
            "/api/cloud/runpod/status",
            "/api/cloud/runpod/start",
            "/api/cloud/runpod/stop",
            "/api/cloud/runpod/deploy",
            "/api/cloud/runpod/watchdog",
            "/api/docker/status",
            "/api/docker/container",
        ):
            self.assertIn(needle, html, f"missing Phase 3 wiring in index.html: {needle}")


if __name__ == "__main__":
    unittest.main()
