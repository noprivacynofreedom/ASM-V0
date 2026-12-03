"""Contract & functional tests for Quality Kanban Tileboard, Peer Review & Benchmark Engine."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ATLAS = Path(__file__).resolve().parent.parent / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(ATLAS))

import cloud_llm  # noqa: E402
import mcp_chat  # noqa: E402
import quality_board  # noqa: E402
import task_scheduler  # noqa: E402


def _fake_caller(model_id, prompt, **_kwargs):
    if "cloud:" in str(model_id):
        return {
            "ok": True,
            "text": '{"score": 94, "verdict": "approve", "critique": "Clean isolation and zero data.json mutation."}',
            "model": model_id,
            "machine": "Cloud (GEMINI)",
            "ttft_ms": 310.0,
            "latency_ms": 920.0,
            "tokens": 48,
            "tokens_per_sec": 72.5,
            "cost_usd": 0.0,
        }
    if "parse_duration_ms" in prompt or "1% Daily" in prompt or "1% Audit" in prompt:
        tps = 108.4 if model_id == "coder" else 48.2
        code = (
            "```python\n"
            "def parse_duration_ms(text: str) -> int:\n"
            "    if not text or text.startswith('-'):\n"
            "        raise ValueError('bad')\n"
            "    return 250\n"
            "assert parse_duration_ms('250ms') == 250\n"
            "```\n"
        )
        return {
            "ok": True,
            "text": code,
            "model": model_id,
            "machine": "This PC",
            "ttft_ms": 180.0,
            "latency_ms": 650.0,
            "tokens": 64,
            "tokens_per_sec": tps,
            "cost_usd": 0.0,
        }
    return {
        "ok": True,
        "text": '{"score": 90, "verdict": "approve", "critique": "Solid stdlib implementation and syntax passes."}',
        "model": model_id,
        "machine": "This PC",
        "ttft_ms": 240.0,
        "latency_ms": 800.0,
        "tokens": 42,
        "tokens_per_sec": 54.0,
        "cost_usd": 0.0,
    }


class QualityBoardEngineTests(unittest.TestCase):
    def test_mcp_tool_tiers_registered(self):
        names = {t[0] for t in quality_board.TOOLS}
        self.assertEqual(names, {"kanban_list", "kanban_record", "kanban_review", "kanban_benchmark"})
        self.assertEqual(mcp_chat.tool_tier("kanban_list"), "read")
        for w in ("kanban_record", "kanban_review", "kanban_benchmark"):
            self.assertEqual(mcp_chat.tool_tier(w), "write")

    def test_record_dual_review_transition_and_benchmark_never_touch_data_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            sentinel = data_dir / "data.json"
            sentinel.write_text('{"chats": ["untouched"]}', encoding="utf-8")

            card = quality_board.upsert_card(
                data_dir,
                {
                    "title": "Fix MCP tool mismatch",
                    "author_model": "coder",
                    "tokens_per_sec": 108.7,
                    "ttft_ms": 420.0,
                    "files_changed": ["atlas-rust-desktop/src-tauri/resources/atlas/mcp_chat.py"],
                    "git_diff": "@@ -1,2 +1,3 @@\n+kanban_list: read\n api_key = 'sk-secret-value-123456'",
                    "verification_status": {"overall": "pass", "checks": {"py_compile": "pass", "cargo_check": "skipped"}, "details": "py_compile: PASS"},
                },
            )
            self.assertEqual(card["column"], "peer_review")
            self.assertIn("[REDACTED]", card["git_diff"])
            self.assertNotIn("sk-secret-value-123456", card["git_diff"])

            reviewed = quality_board.review_card(
                data_dir,
                card["id"],
                local_model="mentor",
                cloud_model="cloud:gemini",
                llm_caller=_fake_caller,
            )
            self.assertEqual(reviewed["column"], "verified")
            self.assertEqual(reviewed["peer_review"]["local"]["score"], 90)
            self.assertEqual(reviewed["peer_review"]["cloud"]["score"], 94)
            self.assertEqual(reviewed["peer_review"]["combined_score"], 92.0)

            requeued = quality_board.transition_card(data_dir, card["id"], "requeue")
            self.assertEqual(requeued["column"], "queued")
            approved = quality_board.transition_card(data_dir, card["id"], "approve")
            self.assertEqual(approved["column"], "verified")

            bench = quality_board.benchmark_models(data_dir, ["mentor", "coder"], llm_caller=_fake_caller)
            self.assertTrue(bench["ok"])
            self.assertEqual(bench["benchmark"]["winner"], "coder")
            lb_models = [r["model"] for r in bench["leaderboard"]]
            self.assertIn("coder", lb_models)
            self.assertIn("mentor", lb_models)

            overview = quality_board.board_overview(data_dir, auto_seed=False)
            self.assertEqual(overview["counts"]["verified"], 1)
            self.assertTrue((data_dir / ".atlas" / "kanban_board.json").is_file())
            self.assertTrue((data_dir / ".atlas" / "model_benchmarks.json").is_file())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), '{"chats": ["untouched"]}')

    def test_coderabbit_and_offline_fallback_plus_daily_1pct_scheduler(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            fake_repo = data_dir / "repo"
            fake_repo.mkdir()
            (fake_repo / "CODERABBIT_FEEDBACK.md").write_text(
                "Commit abc1234 review: minor nit in naming, otherwise clean.", encoding="utf-8"
            )
            (fake_repo / "IDEA_STREAM.md").write_text(
                "# Ideas\n- [IDEA] Add stricter timeout guard on peer health probes\n", encoding="utf-8"
            )

            card = quality_board.upsert_card(
                data_dir,
                {
                    "title": "Harden peer probe",
                    "commit_sha": "abc123456789",
                    "verification_status": {"overall": "pass", "checks": {"py_compile": "pass"}, "details": "PASS"},
                },
            )
            # Offline on purpose: with llm_caller=None the real path would reach a live
            # llama-swap on port 8080 when Atlas runs on the same PC, and a real model's score.
            offline = ConnectionError("llama-swap offline (test)")
            with patch.object(cloud_llm, "enabled", return_value=False), \
                    patch.object(quality_board, "timed_model_call", side_effect=offline) as model_call:
                reviewed = quality_board.review_card(
                    data_dir,
                    card["id"],
                    repo_root=fake_repo,
                    llm_caller=None,
                )
            self.assertTrue(model_call.called)
            self.assertEqual(reviewed["peer_review"]["local"]["source"], "static_fallback")
            self.assertEqual(reviewed["peer_review"]["cloud"]["source"], "coderabbit_file")
            self.assertGreaterEqual(reviewed["peer_review"]["combined_score"], 85)

            # Daily 1% Audit via task_scheduler
            created = task_scheduler.upsert_task(
                str(data_dir),
                {"name": "Daily 1% Improvement", "kind": "daily_1pct_audit", "model": "coder,mentor", "interval_minutes": 1440},
            )
            tid = created["task"]["id"]
            with patch.object(quality_board, "timed_model_call", side_effect=_fake_caller):
                run_entry = task_scheduler.run_task_now(str(data_dir), tid)
            self.assertEqual(run_entry["status"], "ok")
            self.assertIn("Daily 1% Audit posted tile", run_entry["output"])


class QualityBoardMcpAndHttpTests(unittest.TestCase):
    def test_stdio_mcp_protocol(self):
        with tempfile.TemporaryDirectory() as tmp:
            reqs = "\n".join(
                json.dumps(m)
                for m in (
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "kanban_record", "arguments": {"title": "MCP tile", "author_model": "tasks"}}},
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "kanban_list", "arguments": {}}},
                )
            ) + "\n"
            proc = subprocess.run(
                [sys.executable, str(ATLAS / "quality_board.py")],
                input=reqs,
                capture_output=True,
                text=True,
                env={**os.environ, "ATLAS_DATA_DIR": tmp},
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            replies = {json.loads(ln)["id"]: json.loads(ln) for ln in proc.stdout.strip().splitlines()}
            self.assertEqual(len(replies[2]["result"]["tools"]), 4)
            listed = json.loads(replies[4]["result"]["content"][0]["text"])
            self.assertTrue(any(c["title"] == "MCP tile" for c in listed["cards"]))

    def test_http_routes_and_ui_wiring(self):
        html = (ATLAS / "index.html").read_text(encoding="utf-8")
        for marker in (
            'id="qualityPanel"',
            'id="qbColumns"',
            'id="qbDrawerBackdrop"',
            "function loadQualityBoard()",
            "atlas:open-quality-board",
            "VERIFIED (85+)",
            "NEEDS REWORK",
        ):
            self.assertIn(marker, html)

    def test_quality_board_button_lives_in_test_suite(self):
        # 2026-11-30: the button moved out of the chat header into the Test Suite menu.
        html = (ATLAS / "index.html").read_text(encoding="utf-8")
        suite = (ATLAS / "test_suite.html").read_text(encoding="utf-8")
        app = (ATLAS.parents[2] / "src" / "App.tsx").read_text(encoding="utf-8")
        self.assertNotIn('id="qualityBoardBtn"', html)
        self.assertIn('id="qualityBoardBtn"', suite)
        self.assertIn('type: "atlas:open-quality-board"', suite)
        # The desktop app must close the overlay and relay the message to the chat frame.
        self.assertIn("data.type==='atlas:open-quality-board'", app)
        self.assertIn("type:'atlas:open-quality-board'", app)
        # Standalone Test Suite falls back to the chat page with #quality, which the chat page handles.
        self.assertIn('location.hash === "#quality"', html)

    def test_test_suite_has_only_atlas_web_theme(self):
        suite = (ATLAS / "test_suite.html").read_text(encoding="utf-8")
        self.assertNotIn('id="themeBtn"', suite)
        self.assertNotIn('data-theme="dedsec"', suite)
        self.assertIn('setAttribute("data-theme", "atlasweb")', suite)

        with tempfile.TemporaryDirectory() as tmp:
            import server  # noqa: E402

            def call(method, path, body=None):
                h = server.Handler.__new__(server.Handler)
                h.path = path
                h.client_address = ("127.0.0.1", 55100)
                raw = json.dumps(body).encode("utf-8") if body is not None else b""
                h.headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))} if body is not None else {}
                h.rfile = io.BytesIO(raw)
                sent = {}
                h._send = lambda code, payload, ctype="application/json": sent.update(code=code, body=payload, ctype=ctype)
                if method == "GET":
                    h.do_GET()
                else:
                    h.do_POST()
                return sent

            # Pin the cloud judge: otherwise the result depends on live API keys and an untracked CODERABBIT_FEEDBACK.md.
            with patch.object(server, "DATA_DIR", tmp), patch.object(quality_board, "timed_model_call", side_effect=_fake_caller), \
                    patch.object(quality_board, "_pick_cloud_judge", return_value="cloud:gemini"):
                r_rec = call("POST", "/api/kanban/review", {"action": "record", "title": "HTTP route tile", "author_model": "coder", "run_checks": False})
                self.assertEqual(r_rec["code"], 200)
                cid = json.loads(r_rec["body"])["card"]["id"]

                r_rev = call("POST", "/api/kanban/review", {"action": "review", "card_id": cid})
                self.assertEqual(r_rev["code"], 200)
                self.assertEqual(json.loads(r_rev["body"])["card"]["column"], "verified")

                r_bench = call("POST", "/api/kanban/benchmark", {"models": ["coder", "mentor"]})
                self.assertEqual(r_bench["code"], 200)
                self.assertTrue(json.loads(r_bench["body"])["ok"])

                r_get = call("GET", "/api/kanban?seed=0")
                self.assertEqual(r_get["code"], 200)
                data = json.loads(r_get["body"])
                self.assertEqual(data["counts"]["verified"], 1)


if __name__ == "__main__":
    unittest.main()
