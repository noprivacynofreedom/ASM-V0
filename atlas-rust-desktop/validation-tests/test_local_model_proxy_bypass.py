"""A system-wide proxy (a VPN/SOCKS tool, set outside Atlas) must not break local/LAN model calls.

Windows does not exempt 127.0.0.1 from a configured proxy on its own, and plain urllib honors
HTTP_PROXY/HTTPS_PROXY. Without a bypass, turning the proxy on makes every local call to llama-swap
fail, even though llama-swap itself is fine: the (unreachable) proxy answers for the port instead.
"""
from __future__ import annotations

import http.server
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ATLAS = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(ATLAS))

import compute_peers
import llm
import quality_board


class _Health(http.server.BaseHTTPRequestHandler):
    """Stands in for llama-swap: always answers, so success here proves the proxy was not used."""

    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        streaming = b'"stream": true' in self.rfile.read(length)
        self.send_response(200)
        if streaming:
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(
                b'data: ' + json.dumps({"choices": [{"delta": {"content": "ok"}}]}).encode() + b"\n\n"
                b"data: [DONE]\n\n"
            )
        else:
            body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


class LocalModelIgnoresSystemProxyTests(unittest.TestCase):
    def setUp(self):
        self.server = http.server.HTTPServer(("127.0.0.1", 0), _Health)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        # An unreachable proxy: if anything still asks it, the call fails or hangs instead of succeeding fast.
        self.env = mock.patch.dict(
            "os.environ",
            {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1",
             "HTTPS_PROXY": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:1"},
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.peers = mock.patch.object(compute_peers, "route", lambda *a, **k: (None, None, None))
        self.peers.start()
        self.addCleanup(self.peers.stop)

    def test_llm_request_reaches_the_real_server_despite_the_proxy(self):
        with mock.patch.object(llm, "_base_url", lambda: f"http://127.0.0.1:{self.port}"):
            reply = llm._request("/v1/chat/completions", {"model": "coder", "messages": []}, timeout=5)
        self.assertEqual(reply["choices"][0]["message"]["content"], "ok")

    def test_quality_board_stream_reaches_the_real_server_despite_the_proxy(self):
        with mock.patch.object(quality_board.config, "SETTINGS",
                                {**quality_board.config.SETTINGS, "upstream_host": "127.0.0.1",
                                 "upstream_port": self.port}):
            result = quality_board._timed_local_stream("coder", "hi", timeout=5)
        self.assertEqual(result["text"], "ok")


if __name__ == "__main__":
    unittest.main()
