"""Tests for Live Task Hub, SSE streaming, external wrapper ingest, harness flag,
pre-approval diff preview, and zero-token-overhead inline Git Diff cards.
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import live_hub
import mcp_chat
import optional_modules


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class TestLiveHubUnit(unittest.TestCase):
    def test_lifecycle_chunks_stop_clear_and_sse_framing(self):
        hub = live_hub.LiveHub()
        stopped_flag = []

        t = hub.start_task(
            "t4_run",
            kind="shell",
            title="Arm the T4 rerun waiter",
            command="> powershell -File rerun_t4.ps1",
            conversation_id="conv_1",
            pid=25148,
            stop_fn=lambda: stopped_flag.append(True),
        )
        self.assertEqual(t["status"], "running")
        self.assertTrue(t["stoppable"])
        self.assertEqual(t["pid"], 25148)

        hub.append_output("t4_run", "| T4 | working | 14 |\n")
        hub.append_output("t4_run", "| T5 | working | 7 |\n")
        got = hub.get_task("t4_run")
        assert got is not None
        self.assertIn("T4 | working", got["output"])
        self.assertIn("T5 | working", got["output"])

        # Stop triggers callback and sets stop_requested
        res_stop = hub.stop_task("t4_run")
        assert res_stop is not None
        self.assertTrue(res_stop["stop_requested"])
        self.assertEqual(stopped_flag, [True])

        done = hub.finish_task("t4_run", status="done", exit_code=0)
        assert done is not None
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["exit_code"], 0)

        snap_all = hub.snapshot()
        self.assertEqual(snap_all["counts"]["running"], 0)
        self.assertEqual(snap_all["counts"]["finished"], 1)

        snap_other = hub.snapshot(conversation_id="conv_other")
        self.assertEqual(snap_other["counts"]["finished"], 0)

        cleared = hub.clear_finished()
        self.assertEqual(cleared, 1)
        self.assertEqual(hub.snapshot()["counts"]["finished"], 0)

        # SSE framing uses real newlines (regression test against literal \\n bug)
        frame = live_hub.format_sse({"seq": 7, "type": "task.chunk", "data": {"id": "t4_run"}})
        text = frame.decode("utf-8")
        self.assertIn("\nevent: task.chunk\n", text)
        self.assertTrue(text.endswith("\n\n"))
        self.assertNotIn("\\n", text)

    def test_doc_security_and_mtime_change_events(self):
        hub = live_hub.LiveHub()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prog = root / "progress.md"
            prog.write_text("# Progress\n- Step 1\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=123\n", encoding="utf-8")
            (root / ".git").mkdir()
            (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

            docs = live_hub.list_live_docs(root)
            self.assertTrue(any(d["path"] == "progress.md" for d in docs))
            self.assertFalse(any(".env" in d["path"] for d in docs))

            doc = live_hub.read_live_doc(root, "progress.md")
            self.assertIn("Step 1", doc["content"])

            # Path traversal & secret files must be rejected
            with self.assertRaises(ValueError):
                live_hub.read_live_doc(root, "../outside.txt")
            with self.assertRaises(ValueError):
                live_hub.read_live_doc(root, ".env")
            with self.assertRaises(ValueError):
                live_hub.read_live_doc(root, ".git/HEAD")

            # Seed mtimes, then modify file -> doc.changed event emitted
            self.assertEqual(hub.check_doc_changes(root, ["progress.md"]), [])
            time.sleep(0.02)
            prog.write_text("# Progress\n- Step 1\n- Step 2\n", encoding="utf-8")
            os.utime(prog, (time.time() + 2, time.time() + 2))
            changed = hub.check_doc_changes(root, ["progress.md"])
            self.assertEqual(len(changed), 1)
            self.assertEqual(changed[0]["type"], "doc.changed")
            self.assertEqual(changed[0]["data"]["path"], "progress.md")


class TestInlineDiffCapture(unittest.TestCase):
    def test_mcp_commander_write_and_patch_emit_zero_bloat_ui_diff(self):
        cmd_path = ATLAS_DIR / "src" / "mcp_commander.py"
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"ATLAS_WORKSPACE": td, "ATLAS_COMMANDER_READONLY": "0"}):
                mc = _load_module("mcp_commander_test_diff", cmd_path)

                # 1. Create new file
                r1 = mc.call_tool("write_file", {"path": "t4_new.ps1", "content": "line1\nline2\nline3\n"})
                self.assertTrue(r1["created"])
                self.assertEqual(r1["added_lines"], 3)
                self.assertEqual(r1["removed_lines"], 0)
                self.assertEqual(r1["_ui_diff"]["action"], "created")
                self.assertIn("+line2", r1["_ui_diff"]["unified_diff"])

                # tool_result must exclude _ui_diff from LLM text while keeping it in structuredContent
                wrapped = mc.tool_result(r1)
                llm_text = wrapped["content"][0]["text"]
                self.assertNotIn("_ui_diff", llm_text)
                self.assertIn("_ui_diff", wrapped["structuredContent"])

                # 2. Patch file
                r2 = mc.call_tool("patch_file", {"path": "t4_new.ps1", "old_text": "line2", "new_text": "line2_edited\nline2b"})
                self.assertTrue(r2["patched"])
                self.assertEqual(r2["added_lines"], 2)
                self.assertEqual(r2["removed_lines"], 1)
                self.assertEqual(r2["_ui_diff"]["action"], "edited")
                self.assertIn("-line2", r2["_ui_diff"]["unified_diff"])
                self.assertIn("+line2_edited", r2["_ui_diff"]["unified_diff"])

    def test_pre_approval_diff_preview_and_tool_loop_stripping(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "demo.py"
            target.write_text("def hi():\n    return 1\n", encoding="utf-8")

            preview = mcp_chat.build_preview_diff(
                "patch_file",
                {"path": "demo.py", "old_text": "return 1", "new_text": "return 42"},
                workspace_root=td,
            )
            assert preview is not None
            self.assertEqual(preview["action"], "edited")
            self.assertEqual(preview["added"], 1)
            self.assertEqual(preview["removed"], 1)
            self.assertIn("+    return 42", preview["unified_diff"])

            # Verify approval_gate exposes file_diff on pending_approvals() while waiting
            gate_result = {}
            def _run_gate():
                with mock.patch.dict(os.environ, {"ATLAS_WRITE_APPROVAL": "ask", "ATLAS_WORKSPACE": td}):
                    gate_result["out"] = mcp_chat.approval_gate(
                        "atlas-commander",
                        "patch_file",
                        {"path": "demo.py", "old_text": "return 1", "new_text": "return 99"},
                        timeout=5,
                    )

            th = threading.Thread(target=_run_gate, daemon=True)
            th.start()
            seen = None
            for _ in range(50):
                pend = mcp_chat.pending_approvals()
                if pend:
                    seen = pend[0]
                    mcp_chat.decide_approval(seen["id"], True)
                    break
                time.sleep(0.02)
            th.join(timeout=3)
            assert seen is not None
            self.assertEqual(gate_result["out"], (True, "approved"))
            self.assertIsInstance(seen.get("file_diff"), dict)
            self.assertEqual(seen["file_diff"]["display_path"], "demo.py")

        # Verify tool loop strips _ui_diff from LLM message content while preserving it in summarize_tool_events
        class _FakeMonitor:
            def status(self):
                return {
                    "online": 1,
                    "configured": 1,
                    "servers": [{
                        "name": "atlas-commander",
                        "state": "online",
                        "tools": [{
                            "name": "write_file",
                            "description": "write",
                            "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}},
                        }],
                    }],
                }

            def call_tool(self, server, tool, arguments, timeout=60):
                return {
                    "status": "OK",
                    "duration_ms": 12.5,
                    "result": {
                        "content": [{"type": "text", "text": '{"path":"a.py","created":true}'}],
                        "structuredContent": {
                            "path": "a.py",
                            "created": True,
                            "_ui_diff": {
                                "path": "a.py",
                                "display_path": "a.py",
                                "action": "created",
                                "added": 2,
                                "removed": 0,
                                "unified_diff": "--- /dev/null\n+++ b/a.py\n@@ -0,0 +1,2 @@\n+x = 1\n+y = 2",
                                "truncated": False,
                            },
                        },
                    },
                }

        seen_payloads = []
        def _fake_complete(payload):
            seen_payloads.append(payload)
            if len(seen_payloads) == 1:
                return {
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "call_diff_1",
                                "type": "function",
                                "function": {"name": "atlas-commander__write_file", "arguments": json.dumps({"path": "a.py", "content": "x = 1\ny = 2\n"})},
                            }],
                        }
                    }]
                }
            return {"choices": [{"message": {"role": "assistant", "content": "Done!"}}]}

        with mock.patch.dict(os.environ, {"ATLAS_WRITE_APPROVAL": "auto"}):
            completion, events = mcp_chat.run_tool_loop(
                {
                    "model": "coder",
                    "messages": [{"role": "user", "content": "create a.py"}],
                    "atlas_conversation_id": "conv_diff_test",
                    "atlas_live_harness": True,
                },
                _FakeMonitor(),
                lambda ev: ev,
                "127.0.0.1",
                8080,
                complete_fn=_fake_complete,
            )

        # Upstream payload must NOT leak internal atlas_* keys or _ui_diff
        self.assertNotIn("atlas_conversation_id", seen_payloads[0])
        self.assertNotIn("atlas_live_harness", seen_payloads[0])
        tool_msg = [m for m in seen_payloads[1]["messages"] if m.get("role") == "tool"][0]
        self.assertNotIn("_ui_diff", tool_msg["content"])

        # UI summary must carry file_diff intact
        summary = completion["atlas_tool_events"]
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["file_diff"]["display_path"], "a.py")
        self.assertEqual(summary[0]["file_diff"]["added"], 2)


class TestLiveHttpEndpointsAndWrapper(unittest.TestCase):
    @unittest.skip("needs a file that is not part of the public build")
    def test_live_api_cors_sse_harness_and_atlas_live_wrap(self):
        import server as srv_mod
        wrap_mod = _load_module("atlas_live_wrap_test", REPO_ROOT / "tools" / "atlas_live_wrap.py")

        self.assertIn("live_sidebar", optional_modules.DEFAULT_MODULES)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "progress.md").write_text("# Live Progress\n- Ready\n", encoding="utf-8")
            settings_path = root / "settings.json"
            settings_path.write_text("{}", encoding="utf-8")

            test_hub = live_hub.LiveHub()
            httpd = srv_mod.ThreadingHTTPServer(("127.0.0.1", 0), srv_mod.Handler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                with mock.patch.object(live_hub, "HUB", test_hub), \
                     mock.patch.object(srv_mod, "SETTINGS_PATH", str(settings_path)), \
                     mock.patch.object(srv_mod, "workspace_root", return_value=str(root)):

                    # 1. CORS preflight for Tauri WebView origin
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("OPTIONS", "/api/live/tasks", headers={"Origin": "http://tauri.localhost"})
                    r = conn.getresponse()
                    r.read()
                    self.assertEqual(r.status, 204)
                    self.assertEqual(r.getheader("Access-Control-Allow-Origin"), "http://tauri.localhost")

                    # 2. Run external wrapper CLI (tools/atlas_live_wrap.py) against live endpoint!
                    rc = wrap_mod.run_wrapped(
                        [sys.executable, "-c", "print('hello from burst runner')"],
                        title="Wrapped Python check",
                        task_id="ext_wrap_1",
                        base_url=f"http://127.0.0.1:{port}",
                        flush_interval=0.05,
                    )
                    self.assertEqual(rc, 0)

                    # 3. Verify GET /api/live/tasks returns wrapped task + CORS header + progress.md
                    conn.request("GET", "/api/live/tasks", headers={"Origin": "http://tauri.localhost"})
                    r = conn.getresponse()
                    body = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.getheader("Access-Control-Allow-Origin"), "http://tauri.localhost")
                    self.assertTrue(any(x["id"] == "ext_wrap_1" and "hello from burst runner" in x["output"] for x in body["finished"]))
                    self.assertTrue(any(d["path"] == "progress.md" for d in body["docs"]))

                    # 4. Verify GET /api/live/doc and traversal rejection
                    conn.request("GET", "/api/live/doc?path=progress.md", headers={"Origin": "http://tauri.localhost"})
                    r = conn.getresponse()
                    doc_body = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(r.status, 200)
                    self.assertIn("Live Progress", doc_body["content"])

                    conn.request("GET", "/api/live/doc?path=../secret.txt")
                    r = conn.getresponse()
                    r.read()
                    self.assertEqual(r.status, 400)

                    # 5. Verify GET /api/live/stream SSE frame replay
                    sse_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    sse_conn.request("GET", "/api/live/stream?after=0&max_s=0.6", headers={"Origin": "http://tauri.localhost"})
                    r = sse_conn.getresponse()
                    sse_raw = r.read().decode("utf-8")
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.getheader("Access-Control-Allow-Origin"), "http://tauri.localhost")
                    self.assertIn("event: task.done\n", sse_raw)
                    self.assertIn("ext_wrap_1", sse_raw)
                    sse_conn.close()

                    # 6. Verify POST /api/live/harness persists toggle
                    conn.request(
                        "POST",
                        "/api/live/harness",
                        body=json.dumps({"enabled": False}),
                        headers={"Content-Type": "application/json", "Origin": "http://tauri.localhost"},
                    )
                    r = conn.getresponse()
                    hb = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(r.status, 200)
                    self.assertFalse(hb["enabled"])
                    self.assertFalse(json.loads(settings_path.read_text(encoding="utf-8"))["modules"]["live_sidebar"])

                    # Re-enable
                    conn.request(
                        "POST",
                        "/api/live/harness",
                        body=json.dumps({"enabled": True}),
                        headers={"Content-Type": "application/json", "Origin": "http://tauri.localhost"},
                    )
                    r = conn.getresponse()
                    r.read()
                    self.assertEqual(r.status, 200)
                    conn.close()
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_server_ops_stream_has_real_newlines_and_ui_contracts(self):
        srv_txt = (ATLAS_DIR / "server.py").read_text(encoding="utf-8")
        self.assertNotIn(r'b": heartbeat\\n\\n"', srv_txt)
        self.assertIn('if urlparse(self.path).path == "/api/ops/events/stream":', srv_txt)

        html = (ATLAS_DIR / "index.html").read_text(encoding="utf-8")
        for needle in (
            'id="liveHarnessBtn"',
            "function renderCodeDiffHtml(",
            "atlas:open-live-doc",
            "atlas:live-harness-sync",
            'class="approval-diff"',
        ):
            self.assertIn(needle, html)


if __name__ == "__main__":
    unittest.main()
