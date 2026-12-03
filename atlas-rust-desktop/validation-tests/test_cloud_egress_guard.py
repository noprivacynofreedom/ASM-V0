"""Cloud egress kill switch: with ATLAS_CLOUD_PROXY_REQUIRED=1 no cloud call may bypass the tunnel proxy."""
import no_real_keys  # noqa: F401  (must run before cloud_llm is imported)
"""Tunnel kill-switch (ATLAS_CLOUD_PROXY_REQUIRED) and cloud reasoning extraction. Local stub server only: no real network, no real keys."""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

APP = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(APP))
import cloud_llm  # noqa: E402
import mcp_chat  # noqa: E402

SEEN = []   # request bodies, in order
PLAN = []   # HTTP codes to answer with before the 200
REPLY = {}  # the JSON body of the 200 answer


class Stub(BaseHTTPRequestHandler):
    def do_POST(self):
        SEEN.append(json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)))))
        code = PLAN.pop(0) if PLAN else 200
        raw = json.dumps(REPLY if code == 200 else {"error": {"message": "refused"}}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


def _env(**values):
    """Set environment variables for one test and restore them afterwards."""
    return mock.patch.dict(os.environ, values)


class EgressGuard(unittest.TestCase):
    def test_off_by_default(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="", ATLAS_CLOUD_PROXY=""):
            cloud_llm._egress_guard("https://api.example.com/v1")  # no error: nothing is required

    def test_required_without_proxy_blocks_the_call(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1", ATLAS_CLOUD_PROXY=""):
            with self.assertRaises(cloud_llm.CloudError) as ctx:
                cloud_llm._post("https://api.example.com/v1", {}, {}, 2)
        self.assertTrue(ctx.exception.network)  # a network error: chat falls back to a local model, never a direct call
        self.assertIn("ATLAS_CLOUD_PROXY", str(ctx.exception))

    def test_required_blocks_a_host_that_would_bypass_the_proxy(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1", ATLAS_CLOUD_PROXY="http://127.0.0.1:8888"), \
                mock.patch.object(cloud_llm.urllib.request, "proxy_bypass", return_value=True):
            with self.assertRaises(cloud_llm.CloudError) as ctx:
                cloud_llm._egress_guard("https://api.example.com/v1")
        self.assertIn("bypass", str(ctx.exception))

    def test_required_with_proxy_passes(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1", ATLAS_CLOUD_PROXY="http://127.0.0.1:8888"), \
                mock.patch.object(cloud_llm.urllib.request, "proxy_bypass", return_value=False):
            cloud_llm._egress_guard("https://api.example.com/v1")


if __name__ == "__main__":
    unittest.main()
