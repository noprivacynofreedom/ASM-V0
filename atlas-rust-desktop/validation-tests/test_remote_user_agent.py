"""Every model request must carry a normal User-Agent.

A hosted endpoint behind a proxy (a Runpod pod proxy, Cloudflare) answers HTTP 403 to
"Python-urllib/3.x" and to a request with no User-Agent at all, which is what http.client sends.
These tests send real requests to a recording HTTP server and read the header it saw.
"""
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src-tauri", "resources", "atlas"))
_DATA = tempfile.TemporaryDirectory(prefix="atlas-ua-test-")
os.environ.setdefault("ATLAS_DATA_DIR", _DATA.name)

import cloud_llm  # noqa: E402
import compute_peers  # noqa: E402

SEEN = []


class Recorder(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self):
        SEEN.append({"path": self.path, "agent": self.headers.get("User-Agent"),
                     "auth": self.headers.get("Authorization")})
        raw = json.dumps({"data": [{"id": "coder"}], "choices": [{"message": {"content": "ok"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = _answer

    def log_message(self, *_args):
        pass


class UserAgent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        SEEN.clear()
        self.saved_ua = os.environ.pop("ATLAS_USER_AGENT", None)

    def tearDown(self):
        os.environ.pop("ATLAS_USER_AGENT", None)
        if self.saved_ua is not None:
            os.environ["ATLAS_USER_AGENT"] = self.saved_ua

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_default_is_a_product_name_not_python_urllib(self):
        agent = compute_peers.user_agent()
        self.assertEqual(agent, "atlas-chat/1.0")
        self.assertEqual(cloud_llm.user_agent(), agent)
        self.assertNotIn("urllib", agent.lower())
        self.assertNotIn("python", agent.lower())

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_user_agent_can_be_overridden(self):
        os.environ["ATLAS_USER_AGENT"] = "my-agent/9"
        self.assertEqual(compute_peers.user_agent(), "my-agent/9")
        self.assertEqual(cloud_llm.user_agent(), "my-agent/9")

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_headers_for_adds_the_user_agent(self):
        headers = compute_peers.headers_for("127.0.0.1", self.port, {"Content-Type": "application/json"})
        self.assertEqual(headers["User-Agent"], "atlas-chat/1.0")
        self.assertEqual(headers["Content-Type"], "application/json")
        # A caller that sets its own User-Agent keeps it.
        kept = compute_peers.headers_for("127.0.0.1", self.port, {"User-Agent": "caller/1"})
        self.assertEqual(kept["User-Agent"], "caller/1")

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_a_lower_case_caller_agent_is_not_duplicated(self):
        # Header names are case-insensitive. Two dict keys would send the field twice.
        peer = {"name": "Pod", "host": "127.0.0.1", "port": self.port, "api_key": "k1",
                "models": ["pod-coder"], "share": False, "speed": 0.5}
        saved = compute_peers.load_peers
        compute_peers.load_peers = lambda: ([peer], [])
        try:
            on_peer = compute_peers.headers_for("127.0.0.1", self.port, {"user-agent": "caller/1"})
        finally:
            compute_peers.load_peers = saved
        plain = compute_peers.headers_for("127.0.0.1", self.port, {"USER-AGENT": "caller/2"})
        for headers, value in ((on_peer, "caller/1"), (plain, "caller/2")):
            names = [k for k in headers if str(k).lower() == "user-agent"]
            self.assertEqual(len(names), 1, headers)
            self.assertEqual(headers[names[0]], value)

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_headers_for_a_configured_peer_keeps_the_key_and_adds_the_agent(self):
        peer = {"name": "Pod", "host": "127.0.0.1", "port": self.port, "api_key": "k1",
                "models": ["pod-coder"], "share": False, "speed": 0.5}
        saved = compute_peers.load_peers
        compute_peers.load_peers = lambda: ([peer], [])
        try:
            headers = compute_peers.headers_for("127.0.0.1", self.port, {"Accept": "application/json"})
        finally:
            compute_peers.load_peers = saved
        self.assertEqual(headers["Authorization"], "Bearer k1")
        self.assertEqual(headers["User-Agent"], "atlas-chat/1.0")

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_probe_sends_the_user_agent(self):
        result = compute_peers.probe("127.0.0.1", self.port, api_key="k2", timeout=5.0)
        self.assertTrue(result["online"], result)
        self.assertEqual(result["models"], ["coder"])
        self.assertEqual(SEEN[-1]["agent"], "atlas-chat/1.0")
        self.assertEqual(SEEN[-1]["auth"], "Bearer k2")

    def test_cloud_post_sends_the_user_agent(self):
        url = f"http://127.0.0.1:{self.port}/v1/chat/completions"
        data = cloud_llm._post(url, {"Authorization": "Bearer k3"}, {"model": "x", "messages": []}, 10)
        self.assertEqual(data["choices"][0]["message"]["content"], "ok")
        self.assertEqual(SEEN[-1]["agent"], "atlas-chat/1.0")
        self.assertEqual(SEEN[-1]["auth"], "Bearer k3")

    def test_cloud_post_respects_an_explicit_user_agent(self):
        url = f"http://127.0.0.1:{self.port}/v1/chat/completions"
        cloud_llm._post(url, {"User-Agent": "special/2"}, {"model": "x", "messages": []}, 10)
        self.assertEqual(SEEN[-1]["agent"], "special/2")


if __name__ == "__main__":
    unittest.main()
