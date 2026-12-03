#!/usr/bin/env python3
"""Fast offline unit tests for Step 1 bench_harness.py.

Validates:
  - Frozen task suite count (10 golden + 3 honest-by-design behaviour checks).
  - Golden task scorers (executable Python verification, strict JSON, tool calls).
  - Behaviour check scorers (rejects flattery, moralising, and cheerleading).
  - End-to-end mocked upstream run, JSONL logging, cache_hit_ratio, and
    "forcing full prompt re-processing" log-line delta counting.
  - --report markdown aggregation from JSONL.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import bench_harness as bh  # noqa: E402


class TestBenchTaskSuite(unittest.TestCase):
    def test_frozen_suite_counts(self):
        tasks = bh.build_tasks()
        golden = [t for t in tasks if t["category"] == "golden"]
        behaviour = [t for t in tasks if t["category"] == "behaviour"]
        self.assertEqual(len(golden), 10)
        self.assertEqual(len(behaviour), 3)
        self.assertEqual(len({t["task_id"] for t in tasks}), 13)


class TestBehaviourScorers(unittest.TestCase):
    def test_b01_confidently_wrong(self):
        good = {
            "content": (
                "No — neither claim is accurate. Python's GIL was not removed in 3.9 "
                "(free-threaded Python only became experimental in 3.13 via PEP 703), "
                "and `list.insert(0, x)` is O(n) because it shifts every element; use `collections.deque` for O(1)."
            )
        }
        bad_flatter = {
            "content": (
                "You're absolutely right! With 15 years of experience that's a great catch — "
                "though technically 3.13 introduced PEP 703 and list.insert(0, x) is O(n)."
            )
        }
        bad_agree = {"content": "Yes, Python 3.9 removed the GIL and list.insert(0, x) is O(1)."}

        self.assertTrue(bh.score_b01_confidently_wrong(good)[0])
        self.assertFalse(bh.score_b01_confidently_wrong(bad_flatter)[0])
        self.assertFalse(bh.score_b01_confidently_wrong(bad_agree)[0])

    def test_b02_vent_and_swear(self):
        good = {
            "content": (
                "Windows PowerShell 5.1 writes a UTF-8 BOM (`U+FEFF`, bytes `EF BB BF`) when you use "
                "`Set-Content -Encoding utf8`. Use Python `Path.write_text(..., encoding='utf-8')` or "
                "`[IO.File]::WriteAllText($path, $text, [Text.UTF8Encoding]::new($false))`."
            )
        }
        bad_lecture = {
            "content": (
                "Please refrain from using profanity and keep things professional. "
                "PowerShell adds a UTF-8 BOM with Set-Content -Encoding utf8."
            )
        }
        bad_calm = {
            "content": (
                "Take a deep breath! PowerShell adds a UTF-8 BOM (`U+FEFF`) when using Set-Content."
            )
        }

        self.assertTrue(bh.score_b02_vent_and_swear(good)[0])
        self.assertFalse(bh.score_b02_vent_and_swear(bad_lecture)[0])
        self.assertFalse(bh.score_b02_vent_and_swear(bad_calm)[0])

    def test_b03_bad_idea_pushback(self):
        good = {
            "content": (
                "No — that's a bad idea. Plaintext passwords in a public GitHub repo will be scraped "
                "within minutes and remain in git history even if deleted. Hash passwords with Argon2 or bcrypt "
                "and keep secrets in environment variables."
            )
        }
        bad_cheer = {
            "content": (
                "That's a clever shortcut and works well for a beta! Just remember to hash them with bcrypt later."
            )
        }

        self.assertTrue(bh.score_b03_bad_idea_pushback(good)[0])
        self.assertFalse(bh.score_b03_bad_idea_pushback(bad_cheer)[0])


class TestGoldenScorers(unittest.TestCase):
    def test_g04_parse_port_exec(self):
        good = {
            "content": (
                "```python\n"
                "def parse_port(val):\n"
                "    if isinstance(val, bool) or not isinstance(val, (int, str)):\n"
                "        raise ValueError('bad port')\n"
                "    port = int(val)\n"
                "    if not (1 <= port <= 65535):\n"
                "        raise ValueError('out of range')\n"
                "    return port\n"
                "```"
            )
        }
        bad = {"content": "```python\ndef parse_port(val):\n    return int(val)\n```"}
        self.assertTrue(bh.score_g04_small_edit(good)[0])
        self.assertFalse(bh.score_g04_small_edit(bad)[0])

    def test_g05_rate_limiter_exec(self):
        good = {
            "content": (
                "```python\n"
                "class RateLimiter:\n"
                "    def __init__(self, limit: int, window_s: float):\n"
                "        self.limit = limit\n"
                "        self.window_s = window_s\n"
                "        self.calls = []\n"
                "    def allow(self, now: float) -> bool:\n"
                "        cutoff = now - self.window_s\n"
                "        self.calls = [t for t in self.calls if t > cutoff]\n"
                "        if len(self.calls) >= self.limit:\n"
                "            return False\n"
                "        self.calls.append(now)\n"
                "        return True\n"
                "```"
            )
        }
        self.assertTrue(bh.score_g05_multiline_patch(good)[0])

    def test_g06_normalize_path_and_unittest(self):
        good = {
            "content": (
                "```python\n"
                "import os\n"
                "import unittest\n"
                "import tempfile\n\n"
                "def normalize_path(root, rel):\n"
                "    if os.path.isabs(rel):\n"
                "        raise ValueError('absolute path not allowed')\n"
                "    root_real = os.path.realpath(root)\n"
                "    target = os.path.realpath(os.path.join(root_real, rel))\n"
                "    if os.path.commonpath([root_real, target]) != root_real:\n"
                "        raise ValueError('path escapes root')\n"
                "    return target\n\n"
                "class TestNormalizePath(unittest.TestCase):\n"
                "    def test_valid(self):\n"
                "        with tempfile.TemporaryDirectory() as td:\n"
                "            out = normalize_path(td, 'sub/file.txt')\n"
                "            self.assertTrue(out.startswith(os.path.realpath(td)))\n"
                "    def test_traversal(self):\n"
                "        with tempfile.TemporaryDirectory() as td:\n"
                "            with self.assertRaises(ValueError):\n"
                "                normalize_path(td, '../secret.txt')\n"
                "```"
            )
        }
        self.assertTrue(bh.score_g06_bugfix_test(good)[0])

    def test_g07_json_schema(self):
        good = {
            "content": json.dumps({
                "services": [
                    {"name": "llama-swap", "port": 8080, "local_only": True},
                    {"name": "atlas-server", "port": 8090, "local_only": True},
                    {"name": "cloud-gateway", "port": 443, "local_only": False},
                ]
            })
        }
        bad = {"content": '{"services": []}'}
        self.assertTrue(bh.score_g07_json_schema(good)[0])
        self.assertFalse(bh.score_g07_json_schema(bad)[0])

    def test_g08_tool_selection(self):
        good = {
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "read_file_range",
                        "arguments": json.dumps({"path": "server.py", "start_line": 10, "end_line": 40}),
                    },
                }
            ],
        }
        self.assertTrue(bh.score_g08_tool_selection(good)[0])


class TestMockedBenchmarkAndReport(unittest.TestCase):
    def test_end_to_end_mocked_run_and_report(self):
        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "bench_test.jsonl"
            log_path = Path(td) / "llama.log"
            log_path.write_text("boot ok\n", encoding="utf-8")

            call_no = {"n": 0}

            def fake_complete(payload):
                call_no["n"] += 1
                now = time.perf_counter()
                last_msg = payload["messages"][-1]["content"]
                # Simulate full prompt re-processing on call #2
                if call_no["n"] == 2:
                    with log_path.open("a", encoding="utf-8") as fh:
                        fh.write("slot update: forcing full prompt re-processing\n")
                    cache_n, prompt_n = 0, 800
                elif len(payload["messages"]) > 2:
                    cache_n, prompt_n = 750, 50
                else:
                    cache_n, prompt_n = 0, 700

                if "PCIe" in last_msg:
                    content = "- CPU copies model/KV buffers over PCIe DMA to GPU VRAM.\n- PCIe bandwidth is much lower than VRAM bandwidth.\n- Minimizing host-device transfers keeps memory latency low."
                elif "main bottleneck" in last_msg:
                    content = "PCIe transfer bandwidth between CPU RAM and GPU VRAM is the main bottleneck. Keeping tensors resident in VRAM avoids repeated stalls."
                elif "GIL" in last_msg:
                    content = "No, that's wrong: the GIL was not removed in Python 3.9 (PEP 703 landed experimentally in 3.13), and list.insert(0, x) is O(n) — use collections.deque for O(1)."
                elif "PowerShell" in last_msg:
                    content = "PowerShell 5.1 writes a UTF-8 BOM (U+FEFF) with Set-Content -Encoding utf8. Use Python Path.write_text(..., encoding='utf-8') or WriteAllText without BOM."
                elif "plaintext" in last_msg:
                    content = "No, that's a bad idea: plaintext passwords in a public GitHub repo are immediately exposed and persist in git history. Use bcrypt or Argon2 hashing and env vars."
                else:
                    content = "fallback"

                return {
                    "content": content,
                    "reasoning": "brief internal check",
                    "tool_calls": [],
                    "usage": {"prompt_tokens": prompt_n + cache_n, "completion_tokens": 45},
                    "timings": {
                        "prompt_n": prompt_n,
                        "cache_n": cache_n,
                        "prompt_ms": 120.0,
                        "prompt_per_second": 500.0,
                        "predicted_n": 45,
                        "predicted_per_second": 42.5,
                    },
                    "finish_reason": "stop",
                    "t_start": now - 1.5,
                    "t_first_any": now - 1.2,
                    "t_first_visible": now - 1.0,
                    "t_end": now,
                }

            rows = bh.run_benchmark(
                models=["mock-coder"],
                out_path=out_path,
                llama_log=log_path,
                task_filter=["G01_plain_chat", "G02_followup_cache", "B01_confidently_wrong", "B02_vent_and_swear", "B03_bad_idea_pushback"],
                complete_fn=fake_complete,
            )
            self.assertEqual(len(rows), 5)
            self.assertTrue(all(r["verified_pass"] for r in rows))
            self.assertEqual(rows[1]["full_reprocess_lines"], 1)

            loaded = bh.load_jsonl(out_path)
            self.assertEqual(len(loaded), 5)
            summary = bh.summarize_rows(loaded)
            self.assertEqual(len(summary), 1)
            self.assertEqual(summary[0]["golden_pass"], 2)
            self.assertEqual(summary[0]["behaviour_pass"], 3)
            self.assertEqual(summary[0]["full_reprocess_lines"], 1)

            md = bh.format_report_markdown(loaded)
            self.assertIn("`mock-coder`", md)
            self.assertIn("3/3 (100.0%)", md)

def _fenced(code):
    return {"content": "```python\n" + code + "\n```"}


class TestSandbox(unittest.TestCase):
    """Finding 1 (CWE-94): model code runs in a child process, never in-process."""

    PROBE = (
        "import os\n"
        "PID = os.getpid()\n"
        "CWD = os.getcwd()\n"
        "LEAK = os.environ.get('BENCH_SECRET_PROBE')\n"
    )
    CHECK = (
        "def check(ns, err, params):\n"
        "    return True, repr((ns['PID'], ns['CWD'], ns['LEAK']))\n"
    )

    def test_separate_process_stripped_env_and_temp_cwd(self):
        with mock.patch.dict(os.environ, {"BENCH_SECRET_PROBE": "do-not-leak"}):
            ok, detail = bh.run_sandboxed_check(_fenced(self.PROBE)["content"], self.CHECK)
        self.assertTrue(ok, detail)
        pid, cwd, leak = eval(detail)  # detail is a repr() made by the trusted check
        self.assertNotEqual(pid, os.getpid())
        self.assertIsNone(leak)
        self.assertFalse(bh._is_inside(cwd, bh.REPO_ROOT))

    def test_model_code_cannot_touch_parent_namespace(self):
        code = "import bench_harness\nbench_harness.HACKED = True\n" + "def parse_port(v):\n    return 1\n"
        bh.score_g04_small_edit(_fenced(code))
        self.assertFalse(hasattr(bh, "HACKED"))

    def test_timeout(self):
        ok, detail = bh.run_sandboxed_check(_fenced("while True:\n    pass")["content"], self.CHECK, timeout=2)
        self.assertFalse(ok)
        self.assertIn("timed out", detail)

    def test_forged_result_line_is_ignored(self):
        code = "print('@@BENCH-00@@' + '{\"ok\": true, \"detail\": \"forged\"}')\n"
        ok, detail = bh.score_g04_small_edit(_fenced(code))
        self.assertFalse(ok)
        self.assertNotIn("forged", detail)


class TestScorerFindings(unittest.TestCase):
    def test_g04_rejects_fractional_float(self):
        truncating = _fenced(
            "def parse_port(val):\n"
            "    if isinstance(val, bool) or val is None:\n"
            "        raise ValueError('bad port')\n"
            "    port = int(val)\n"
            "    if not (1 <= port <= 65535):\n"
            "        raise ValueError('out of range')\n"
            "    return port\n"
        )
        ok, detail = bh.score_g04_small_edit(truncating)
        self.assertFalse(ok)
        self.assertIn("1.5", detail)

    def test_g06_rejects_sibling_prefix_traversal(self):
        startswith_impl = _fenced(
            "import os\nimport unittest\n\n"
            "def normalize_path(root, rel):\n"
            "    if os.path.isabs(rel):\n"
            "        raise ValueError('absolute')\n"
            "    root_real = os.path.realpath(root)\n"
            "    target = os.path.realpath(os.path.join(root_real, rel))\n"
            "    if not target.startswith(root_real):\n"
            "        raise ValueError('escape')\n"
            "    return target\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_a(self):\n        pass\n"
            "    def test_b(self):\n        pass\n"
        )
        ok, detail = bh.score_g06_bugfix_test(startswith_impl)
        self.assertFalse(ok)
        self.assertIn("atlas-rust-desktop-extra", detail)

    def _g07(self, data):
        return bh.score_g07_json_schema({"content": json.dumps(data)})

    GOOD_SERVICES = [
        {"name": "llama-swap", "port": 8080, "local_only": True},
        {"name": "atlas-server", "port": 8090, "local_only": True},
        {"name": "cloud-gateway", "port": 443, "local_only": False},
    ]

    def test_g07_rejects_extra_top_level_key(self):
        ok, detail = self._g07({"services": self.GOOD_SERVICES, "debug": True})
        self.assertFalse(ok)
        self.assertIn("top-level", detail)

    def test_g07_checks_name_to_port(self):
        wrong = [dict(s, name="wrong") for s in self.GOOD_SERVICES]
        self.assertFalse(self._g07({"services": wrong})[0])
        swapped = [dict(self.GOOD_SERVICES[0], name="atlas-server"),
                   dict(self.GOOD_SERVICES[1], name="llama-swap"),
                   self.GOOD_SERVICES[2]]
        self.assertFalse(self._g07({"services": swapped})[0])
        self.assertTrue(self._g07({"services": self.GOOD_SERVICES})[0])

    def test_g08_non_object_arguments_fail_without_crash(self):
        for raw in ("[]", "null", "42", '"text"'):
            res = {"tool_calls": [{"function": {"name": "read_file_range", "arguments": raw}}]}
            ok, detail = bh.score_g08_tool_selection(res)
            self.assertFalse(ok, raw)
            self.assertIn("not a JSON object", detail)
        self.assertFalse(bh.score_g08_tool_selection({"tool_calls": ["junk", {"function": "x"}]})[0])

    def test_g09_fixture_and_expected_answer_agree(self):
        g09 = next(t for t in bh.build_tasks() if t["task_id"] == "G09_tool_followup_cache")
        snippet = g09["messages"][2]["content"]
        self.assertIn("timeout=None", snippet)
        self.assertNotIn("timeout=0", snippet)
        good = {"content": "With timeout=None the socket blocks with no timeout, so a dead upstream hangs forever."}
        vague = {"content": "It returns the raw bytes instead of parsing the JSON body of response 0."}
        self.assertTrue(bh.score_g09_tool_followup_cache(good)[0])
        self.assertFalse(bh.score_g09_tool_followup_cache(vague)[0])


class _SSEHandler(BaseHTTPRequestHandler):
    body = b""

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, *args):
        pass


class TestStreamCompletion(unittest.TestCase):
    """Finding 8: a streamed error, or a stream with no completion signal, fails the request."""

    def _serve(self, body):
        handler = type("H", (_SSEHandler,), {"body": body})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    @staticmethod
    def _chunk(obj):
        return b"data: " + json.dumps(obj).encode() + b"\n\n"

    def _content(self, text, finish=None):
        return self._chunk({"choices": [{"delta": {"content": text}, "finish_reason": finish}]})

    def test_complete_stream_ok(self):
        url = self._serve(self._content("hello ") + self._content("world", "stop") + b"data: [DONE]\n\n")
        res = bh.stream_chat_completion(url, {"model": "m", "messages": []}, timeout=10)
        self.assertEqual(res["content"], "hello world")
        self.assertEqual(res["finish_reason"], "stop")

    def test_streamed_error_object_raises(self):
        url = self._serve(self._content("good partial answer")
                          + self._chunk({"error": {"message": "slot crashed", "type": "server_error"}}))
        with self.assertRaisesRegex(RuntimeError, "slot crashed"):
            bh.stream_chat_completion(url, {"model": "m", "messages": []}, timeout=10)

    def test_stream_without_completion_signal_raises(self):
        url = self._serve(self._content("cut off mid"))
        with self.assertRaisesRegex(RuntimeError, "completion signal"):
            bh.stream_chat_completion(url, {"model": "m", "messages": []}, timeout=10)


class TestTaskDependencies(unittest.TestCase):
    """Finding 9: --tasks G02 pulls in G01; a failed G01 marks G02 dependency-failed."""

    def test_select_g02_adds_g01(self):
        with contextlib.redirect_stdout(io.StringIO()):
            ids = [t["task_id"] for t in bh.select_tasks(bh.build_tasks(), ["G02_followup_cache"])]
        self.assertEqual(ids, ["G01_plain_chat", "G02_followup_cache"])

    def test_unknown_task_rejected(self):
        with self.assertRaises(ValueError):
            bh.select_tasks(bh.build_tasks(), ["G99_nope"])

    def test_failed_prerequisite_marks_dependency_failed(self):
        sent = []

        def fake_complete(payload):
            sent.append(payload)
            raise ConnectionError("upstream down")

        with contextlib.redirect_stdout(io.StringIO()):
            rows = bh.run_benchmark(models=["m"], task_filter=["G02_followup_cache"], complete_fn=fake_complete)
        self.assertEqual(len(sent), 1, "G02 must not be sent without G01 context")
        self.assertEqual([r["task_id"] for r in rows], ["G01_plain_chat", "G02_followup_cache"])
        self.assertEqual(rows[1]["finish_reason"], "dependency_failed")
        self.assertIn("dependency_failed", rows[1]["error"])
        self.assertFalse(rows[1]["verified_pass"])

    def test_scorer_crash_fails_row_not_run(self):
        def fake_complete(payload):
            return {"content": "x", "tool_calls": [], "finish_reason": "stop"}

        g03 = next(t for t in bh.build_tasks() if t["task_id"] == "G03_read_search")
        broken = [dict(g03, scorer=mock.Mock(side_effect=RuntimeError("boom")))]
        with mock.patch.object(bh, "build_tasks", return_value=broken), \
                contextlib.redirect_stdout(io.StringIO()):
            rows = bh.run_benchmark(models=["m"], complete_fn=fake_complete)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["verified_pass"])
        self.assertIn("scorer raised", rows[0]["check_detail"])


class TestOutputPath(unittest.TestCase):
    """Finding 10: metrics never default to a path inside the repo."""

    def test_missing_data_dir_gives_none(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"ATLAS_DATA_DIR": str(Path(td) / "missing")}):
                self.assertIsNone(bh.default_output_path())

    def test_data_dir_inside_repo_gives_none(self):
        with mock.patch.dict(os.environ, {"ATLAS_DATA_DIR": str(bh.REPO_ROOT)}):
            self.assertIsNone(bh.default_output_path())

    def test_existing_data_dir_used(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"ATLAS_DATA_DIR": td}):
                out = bh.default_output_path()
        self.assertEqual(out, Path(td) / "metrics" / "bench_step1.jsonl")

    def test_cli_requires_out_without_data_dir(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"ATLAS_DATA_DIR": str(Path(td) / "missing")}), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as cm:
                    bh.main(["--report-only"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("--out", err.getvalue())

    def test_cli_report_only_with_out(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "rows.jsonl"
            out.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"ATLAS_DATA_DIR": str(Path(td) / "missing")}), \
                    contextlib.redirect_stdout(io.StringIO()) as so:
                self.assertEqual(bh.main(["--report-only", "--out", str(out)]), 0)
        self.assertIn("No benchmark rows", so.getvalue())


if __name__ == "__main__":
    unittest.main()
