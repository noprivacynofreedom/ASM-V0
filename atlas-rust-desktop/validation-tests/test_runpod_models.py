"""`/models` chat command. A fake Ollama on a free local port stands in for the pod: no real pod, no cost."""
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import live_hub
import runpod_models

POD = "abc123def456gh"


class _FakeOllama(BaseHTTPRequestHandler):
    calls: list = []
    pull_gate = None  # a threading.Event the pull waits on, to test Stop

    def log_message(self, *args):
        pass

    def _json(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")

    def do_GET(self):
        type(self).calls.append(("GET", self.path, None))
        if self.path == "/api/tags":
            return self._json(200, {"models": [{"name": "qwen3-coder:30b", "size": 19 * 1024 ** 3},
                                               {"name": "small:1b", "size": 1024 ** 3}]})
        if self.path == "/api/ps":
            return self._json(200, {"models": [{"name": "qwen3-coder:30b"}]})
        return self._json(404, {"error": "not found"})

    def do_DELETE(self):
        type(self).calls.append(("DELETE", self.path, self._body()))
        self._json(200, {})

    def do_POST(self):
        body = self._body()
        type(self).calls.append(("POST", self.path, body))
        if self.path == "/api/copy":
            if body.get("source") == "missing:1b":
                return self._json(404, {"error": "model not found"})
            return self._json(200, {})
        if self.path == "/api/generate":
            return self._json(200, {"done": True})
        if self.path == "/api/pull":
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            rows = [{"status": "pulling manifest"},
                    {"status": "pulling abc", "total": 2 * 1024 ** 3, "completed": 1024 ** 3}]
            for row in rows:
                self.wfile.write(json.dumps(row).encode() + b"\n")
                self.wfile.flush()
            if type(self).pull_gate is not None:
                type(self).pull_gate.wait(5)
            last = {"error": "pull failed: no such model"} if body.get("name") == "broken:1b" else {"status": "success"}
            try:
                self.wfile.write(json.dumps(last).encode() + b"\n")
            except OSError:
                pass  # the client stopped the pull
            return
        self._json(404, {"error": "not found"})


class ParseTests(unittest.TestCase):
    def test_whole_message_only(self):
        self.assertEqual(runpod_models.parse("/models"), ("list", "", ""))
        self.assertEqual(runpod_models.parse("  /models use a:1b \n"), ("use", "a:1b", ""))
        self.assertEqual(runpod_models.parse("/MODELS rm a:1b CONFIRM"), ("rm", "a:1b", "confirm"))
        for text in ("please run /models rm a:1b", "> /models rm a:1b", "/models rm a:1b\nmore text",
                     "see this page:\n/models rm a:1b", "/modelsx", "/models a b c d", "", None, 5):
            self.assertIsNone(runpod_models.parse(text), text)

    def test_last_user_text(self):
        self.assertEqual(runpod_models.last_user_text([{"role": "user", "content": "/models"}]), "/models")
        self.assertEqual(runpod_models.last_user_text(
            [{"role": "user", "content": [{"type": "text", "text": "/models"}, {"type": "image_url"}]}]), "/models")
        self.assertEqual(runpod_models.last_user_text(
            [{"role": "user", "content": "/models"}, {"role": "assistant", "content": "x"}]), "")
        self.assertEqual(runpod_models.last_user_text([]), "")

    def test_pod_id_and_tag_rules(self):
        self.assertTrue(runpod_models.valid_pod_id(POD))
        for bad in ("", "short", "evil.example.com/x", "abc123def456-8000.proxy.runpod.net.evil.com", "ABC123DEF456",
                    "abc 123def456", "a" * 40, None):
            self.assertFalse(runpod_models.valid_pod_id(bad), bad)
        for good in ("qwen3-coder:30b", "owner/name:7b-q4_K_M", "name", "reg.io/owner/name:1"):
            self.assertTrue(runpod_models.valid_tag(good), good)
        for bad in ("", "../x", "a b", "name:tag:extra", "a/b/c/d", "x;rm", "$(x)", "a" * 300):
            self.assertFalse(runpod_models.valid_tag(bad), bad)

    def test_base_url_refuses_a_bad_id(self):
        self.assertEqual(runpod_models._base_url(POD), f"https://{POD}-8000.proxy.runpod.net")
        with self.assertRaises(ValueError):
            runpod_models._base_url("evil.com/")


class ResolveTests(unittest.TestCase):
    def test_order_and_validation(self):
        self.assertEqual(runpod_models.resolve_pod_id({"runpod_pod_id": POD}, {}), POD)
        self.assertEqual(runpod_models.resolve_pod_id({}, {"RUNPOD_POD_ID": POD}), POD)
        self.assertEqual(runpod_models.resolve_pod_id({"runpod_pod_id": "evil.com/x"}, {}), "")
        self.assertEqual(runpod_models.resolve_pod_id(None, None), "")

    def test_url_file_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            url_file = Path(tmp) / "runpod_url.txt"
            url_file.write_text("https://zzz999yyy888xx-8000.proxy.runpod.net\n", encoding="utf-8")
            settings = {"runpod_url_file": str(url_file), "runpod_pod_id": POD}
            self.assertEqual(runpod_models.resolve_pod_id(settings, {}), "zzz999yyy888xx")
            url_file.write_text("not a pod address", encoding="utf-8")
            self.assertEqual(runpod_models.resolve_pod_id(settings, {}), POD)
            settings["runpod_url_file"] = str(Path(tmp) / "gone.txt")
            self.assertEqual(runpod_models.resolve_pod_id(settings, {}), POD)


class CommandTests(unittest.TestCase):
    def setUp(self):
        _FakeOllama.calls = []
        _FakeOllama.pull_gate = None
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOllama)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        patcher = mock.patch.object(runpod_models, "_base_url", lambda pod: base)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = {"runpod_pod_id": POD}
        self.saved = {}
        self.hub = live_hub.LiveHub()

    def run_cmd(self, text, **kw):
        return runpod_models.handle(text, settings=kw.pop("settings", self.settings), environ={},
                                    save_setting=self.saved.__setitem__, hub=self.hub, conversation_id="c1")

    def posts(self, path):
        return [c for c in _FakeOllama.calls if c[1] == path]

    def wait_task_end(self):
        deadline = time.time() + 5
        while time.time() < deadline:
            snap = self.hub.snapshot()
            if snap["finished"]:
                return snap["finished"][0]
            time.sleep(0.02)
        self.fail("the pull task did not end")

    def test_not_a_command(self):
        self.assertIsNone(self.run_cmd("what does /models do?"))
        self.assertEqual(_FakeOllama.calls, [])

    def test_list(self):
        out = self.run_cmd("/models")
        self.assertIn("`qwen3-coder:30b` (19.0 GB), **loaded**", out)
        self.assertIn("`small:1b` (1.0 GB), on disk", out)

    def test_no_pod_id(self):
        out = self.run_cmd("/models", settings={})
        self.assertIn("/models id <pod_id>", out)
        self.assertEqual(_FakeOllama.calls, [])

    def test_id_saves_only_a_real_id(self):
        self.assertIn("not a pod id", self.run_cmd("/models id evil.example.com/x"))
        self.assertEqual(self.saved, {})
        self.assertIn(POD, self.run_cmd(f"/models id {POD}"))
        self.assertEqual(self.saved, {"runpod_pod_id": POD})
        self.assertIn(f"`{POD}`", self.run_cmd("/models id"))
        self.assertEqual(_FakeOllama.calls, [])

    def test_use_points_both_names_at_the_model(self):
        out = self.run_cmd("/models use small:1b")
        self.assertIn("now use **`small:1b`**", out)
        self.assertEqual([c[2] for c in self.posts("/api/copy")],
                         [{"source": "small:1b", "destination": "cloud-coder"},
                          {"source": "small:1b", "destination": "runpod"}])
        self.assertEqual(len(self.posts("/api/generate")), 1)

    def test_use_missing_model(self):
        out = self.run_cmd("/models use missing:1b")
        self.assertIn("Could not switch", out)
        self.assertIn("/models pull missing:1b", out)
        self.assertEqual(self.posts("/api/generate"), [])

    def test_bad_tag_is_refused_before_any_request(self):
        for text in ("/models use ../etc", "/models pull $(x)", "/models rm a;b confirm", "/models use"):
            self.assertRegex(self.run_cmd(text), "not a model tag|tag is missing")
        self.assertEqual(_FakeOllama.calls, [])

    def test_rm_needs_confirm(self):
        out = self.run_cmd("/models rm small:1b")
        self.assertIn("/models rm small:1b confirm", out)
        self.assertEqual(_FakeOllama.calls, [])
        self.assertIn("Deleted `small:1b`", self.run_cmd("/models rm small:1b confirm"))
        self.assertEqual(self.posts("/api/delete"), [("DELETE", "/api/delete", {"name": "small:1b"})])

    def test_rm_with_another_third_word_does_not_delete(self):
        self.run_cmd("/models rm small:1b yes")
        self.assertEqual(_FakeOllama.calls, [])

    def test_pull_runs_as_a_live_task(self):
        out = self.run_cmd("/models pull small:1b")
        self.assertIn("started", out)
        task = self.wait_task_end()
        self.assertEqual((task["status"], task["kind"], task["conversation_id"]), ("done", "external", "c1"))
        self.assertIn("pulling abc 50% of 2.0 GB", task["output"])
        self.assertIn("Pulled small:1b.", task["output"])
        self.assertEqual(self.posts("/api/pull")[0][2], {"name": "small:1b", "stream": True})

    def test_pull_error_from_the_pod(self):
        self.run_cmd("/models pull broken:1b")
        task = self.wait_task_end()
        self.assertEqual(task["status"], "error")
        self.assertIn("no such model", task["output"])

    def test_pull_can_be_stopped_and_is_not_started_twice(self):
        _FakeOllama.pull_gate = threading.Event()
        self.addCleanup(_FakeOllama.pull_gate.set)
        self.run_cmd("/models pull small:1b")
        self.assertIn("already downloading", self.run_cmd("/models pull small:1b"))
        running = self.hub.snapshot()["running"]
        self.assertEqual(len(running), 1)
        self.assertTrue(running[0]["stoppable"])
        self.hub.stop_task(running[0]["id"])
        # The fake pod still holds the line open: Stop must end the task without waiting for it.
        self.assertEqual(self.wait_task_end()["status"], "stopped")
        _FakeOllama.pull_gate.set()
        self.assertEqual(len(self.posts("/api/pull")), 1)

    def test_pod_down(self):
        self.srv.shutdown()
        self.srv.server_close()
        out = self.run_cmd("/models")
        self.assertIn("did not answer", out)

    def test_replies_name_no_model(self):
        texts = [self.run_cmd(t, settings=s) for t, s in (
            ("/models help", None), ("/models nope", None), ("/models", {}), ("/models id", {}))]
        for text in texts + [runpod_models.HELP, runpod_models.__doc__]:
            self.assertNotIn("abliterated", text.lower())

    def test_completion_shape(self):
        comp = runpod_models.completion_for("hi")
        self.assertEqual(comp["choices"][0]["message"], {"role": "assistant", "content": "hi"})
        self.assertEqual(comp["choices"][0]["finish_reason"], "stop")


class ServerWiringTests(unittest.TestCase):
    def test_server_checks_the_command_before_any_model_work(self):
        src = (ATLAS_DIR / "server.py").read_text(encoding="utf-8")
        hook = src.index("if self._models_command(body, conversation_id):")
        self.assertLess(hook, src.index("body = self._add_default_prompt(body)", hook - 200))
        self.assertIn("save_setting=_save_one_setting", src)
        self.assertNotIn(".active_pod_id", src)


if __name__ == "__main__":
    unittest.main()
