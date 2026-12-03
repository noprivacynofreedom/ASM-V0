"""End-to-end tests for Phase 1 + Phase 2 launch/close hardening, zero-cache headers,
in-process Runpod controller & idle watchdog, resilient cloud proxy, Docker/VNC Problem -> Solution
diagnostics, and sync-live.ps1 target resolution. No real Runpod or external network calls."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from test_browser_wiring import ATLAS, ROOT

sys.path.insert(0, str(ATLAS))
import cloud_ops  # noqa: E402


class FakeRunpodAndProxy(BaseHTTPRequestHandler):
    calls = []
    proxy_fail_count = 0

    def log_message(self, *a):
        pass

    def _reply(self, code, body):
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", errors="replace")
        body = json.loads(raw) if raw else {}
        FakeRunpodAndProxy.calls.append((self.path, self.headers.get("Authorization"), body))

        if self.path == "/graphql":
            q = body.get("query") or ""
            if "podResume" in q:
                return self._reply(200, {"data": {"podResume": {"id": "pod123", "desiredStatus": "RUNNING", "costPerHr": 0.79}}})
            if "podStop" in q:
                return self._reply(200, {"data": {"podStop": {"id": "pod123", "desiredStatus": "EXITED"}}})
            if "podFindAndDeployOnDemand" in q:
                return self._reply(200, {"data": {"podFindAndDeployOnDemand": {"id": "newpod99", "name": "atlas-vllm", "desiredStatus": "RUNNING", "costPerHr": 0.79}}})
            if "pod(" in q:
                return self._reply(200, {"data": {"pod": {"id": "pod123", "name": "atlas-l40s", "desiredStatus": "RUNNING", "costPerHr": 0.79}}})
            return self._reply(200, {"errors": [{"message": "unknown query"}]})

        if self.path == "/v1/chat/completions":
            if FakeRunpodAndProxy.proxy_fail_count > 0:
                FakeRunpodAndProxy.proxy_fail_count -= 1
                return self._reply(502, {"error": "Bad Gateway"})
            return self._reply(200, {
                "id": "chatcmpl-1",
                "echo_stream": body.get("stream"),
                "had_stream_options": "stream_options" in body,
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            })
        return self._reply(404, {"error": "not found"})


class CloudOpsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeRunpodAndProxy)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        FakeRunpodAndProxy.calls.clear()
        FakeRunpodAndProxy.proxy_fail_count = 0

    def test_problem_solution_format(self):
        err = cloud_ops.problem_solution("Docker is missing.", "Install Docker Desktop.", code="docker_missing")
        self.assertFalse(err["ok"])
        self.assertEqual(err["code"], "docker_missing")
        self.assertIn("Problem: Docker is missing.", err["error"])
        self.assertIn("Solution: Install Docker Desktop.", err["error"])

    def test_runpod_missing_key_gives_problem_solution(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RUNPOD_API_KEY", None)
            os.environ.pop("ATLAS_RUNPOD_API_KEY", None)
            rp = cloud_ops.RunpodController(api_url=f"{self.base}/graphql")
            res = rp.status("pod123")
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "missing_api_key")
            self.assertIn("Problem:", res["error"])
            self.assertIn("Solution:", res["error"])

    def test_runpod_status_start_stop_deploy_and_watchdog_idle_cutoff(self):
        with mock.patch.dict(os.environ, {"RUNPOD_API_KEY": "rp_test_secret_123"}):
            rp = cloud_ops.RunpodController(api_url=f"{self.base}/graphql")
            st = rp.status("pod123")
            self.assertTrue(st["ok"])
            self.assertEqual(st["pod"]["desiredStatus"], "RUNNING")

            started = rp.start_pod("pod123")
            self.assertTrue(started["ok"])
            self.assertEqual(started["action"], "started")

            deployed = rp.deploy_pod(name="atlas-vllm", gpu_type_id="NVIDIA L40S")
            self.assertTrue(deployed["ok"])
            self.assertEqual(deployed["pod"]["id"], "newpod99")
            self.assertIn("newpod99-8000.proxy.runpod.net", deployed["proxy_url"])

            # Verify secret never leaked into returned payload
            self.assertNotIn("rp_test_secret_123", json.dumps([st, started, deployed]))

            # Test in-process idle watchdog stops pod on READY_FOR_REVIEW.md
            with tempfile.TemporaryDirectory() as td:
                Path(td, "READY_FOR_REVIEW.md").write_text("done", encoding="utf-8")
                wd = rp.start_watchdog("pod123", max_idle_minutes=5.0, repo_dir=td, poll_seconds=0.05)
                self.assertTrue(wd["ok"])
                deadline = time.time() + 3.0
                while time.time() < deadline and rp.watchdog_status()["running"]:
                    time.sleep(0.05)
                self.assertEqual(rp.watchdog_status()["last_action"], "stopped_on_ready")
                rp.stop_watchdog()

    def test_in_process_cloud_proxy_strips_stream_options_and_retries_502(self):
        FakeRunpodAndProxy.proxy_fail_count = 2
        res = cloud_ops.proxy_chat_completion(
            upstream_url=f"{self.base}/v1/chat/completions",
            payload={"model": "qwen", "stream": True, "stream_options": {"include_usage": True}, "messages": []},
            force_non_streaming=True,
            max_retries=4,
            backoff_base=0.01,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["attempts"], 3)
        self.assertIs(res["response"]["echo_stream"], False)
        self.assertIs(res["response"]["had_stream_options"], False)

    def test_docker_not_installed_and_daemon_stopped_problem_solution(self):
        ctl = cloud_ops.DockerVncController(vnc_port=59999)
        with mock.patch.object(ctl, "_docker_bin", return_value=None):
            res = ctl.status()
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "docker_not_installed")
            self.assertIn("Install Docker Desktop", res["solution"])

        with mock.patch.object(ctl, "_run_docker", return_value=(False, "", "error during connect: open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified.")):
            res2 = ctl.status()
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["code"], "docker_not_running")
            self.assertIn("Launch Docker Desktop", res2["solution"])

        bad = ctl.control_container("../evil", "start")
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "invalid_container")


class ServerLifecycleAndHardeningTests(unittest.TestCase):
    def test_health_runtime_no_store_headers_and_graceful_shutdown(self):
        import server  # noqa: E402
        import socket
        from unittest import mock
        # /api/health probes the upstream port. Point it at a bound, not listening socket, never the live llama-swap.
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        self.addCleanup(dead.close)
        up = mock.patch.multiple(server, UPSTREAM_HOST="127.0.0.1", UPSTREAM_PORT=dead.getsockname()[1])
        up.start()
        self.addCleanup(up.stop)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.daemon_threads = True
        server._HTTPD_REF[0] = httpd
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        port = httpd.server_address[1]
        try:
            # 1. /api/health returns boot_id, runtime_root, index_sha256, and strict no-store headers
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as resp:
                cc = resp.headers.get("Cache-Control", "")
                self.assertIn("no-store", cc)
                self.assertIn("must-revalidate", cc)
                self.assertEqual(resp.headers.get("Pragma"), "no-cache")
                self.assertEqual(resp.headers.get("X-Atlas-Boot-Id"), server._BOOT_ID)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["boot_id"], server._BOOT_ID)
                self.assertEqual(len(data["index_sha256"]), 16)
                self.assertTrue(os.path.isdir(data["runtime_root"]))

            # 2. /api/system/runtime returns structured diagnostics
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/system/runtime", timeout=5) as resp:
                rt = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(rt["ok"])
                self.assertIn("watchdog", rt)
                self.assertIn("mcp", rt)

            # 3. POST /api/shutdown cleanly shuts down the HTTP server
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/shutdown",
                data=b"{}",
                method="POST",
                headers={"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                out = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(out["ok"])
                self.assertTrue(out["shutting_down"])
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive(), "Server thread should have exited cleanly after /api/shutdown")
        finally:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass

    def test_sync_live_prefers_registry_and_localappdata_over_stale_repo_app(self):
        src = (ROOT / "sync-live.ps1").read_text(encoding="utf-8")
        reg_pos = src.index("HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Atlas Chat")
        local_pos = src.index("if (Test-Path -LiteralPath (Join-Path $localApp \"atlas\") -PathType Container) {\n        return $localApp") if "if (Test-Path -LiteralPath (Join-Path $localApp \"atlas\") -PathType Container) {\n        return $localApp" in src else src.rindex("return $localApp")
        self.assertLess(reg_pos, local_pos, "sync-live.ps1 must check Start Menu install before stale repo app\\ folder")
        self.assertIn("/api/shutdown", src)
        self.assertIn("index_sha256", src)


if __name__ == "__main__":
    unittest.main()
