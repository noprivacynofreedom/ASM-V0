"""The health probe must report a server error and go on. It must not stop with a traceback."""
import contextlib
import io
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import probe_local_model


class FakeModel(BaseHTTPRequestHandler):
    calls = 0

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        FakeModel.calls += 1
        if FakeModel.calls == 2:
            code, payload = 500, {"error": {"message": "Failed to parse input at pos 7"}}
        else:
            code, payload = 200, {"choices": [{"message": {"content": "408 Tokyo 15"}}]}
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ProbeTests(unittest.TestCase):
    def run_probe(self, url):
        output = io.StringIO()
        output.reconfigure = lambda **kwargs: None
        with patch.object(sys, "argv", ["probe", "--url", url, "--rounds", "1"]), contextlib.redirect_stdout(output):
            code = probe_local_model.main()
        return code, output.getvalue()

    def test_server_error_is_counted_shown_and_the_run_continues(self):
        FakeModel.calls = 0
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            code, text = self.run_probe(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(code, 1)
        self.assertEqual(FakeModel.calls, 9)
        self.assertIn("TOTAL right 8/9", text)
        self.assertIn("server errors 1", text)
        self.assertIn("HTTP 500", text)
        self.assertIn("Failed to parse input at pos 7", text)

    def test_a_stuck_server_stops_the_run_with_a_plain_message(self):
        calls = []
        release = threading.Event()

        class StuckModel(FakeModel):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                calls.append(1)
                release.wait(20)

        server = ThreadingHTTPServer(("127.0.0.1", 0), StuckModel)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch.object(probe_local_model, "TIMEOUT", 1):
                code, text = self.run_probe(f"http://127.0.0.1:{server.server_port}")
        finally:
            release.set()
            server.shutdown()
            server.server_close()
        self.assertEqual(code, 2)
        self.assertEqual(len(calls), 1)  # a stuck server must not cost 300 s for each of the other questions
        self.assertIn("The model server did not reply", text)
        self.assertIn("TOTAL right 0/1", text)

    def test_no_server_gives_a_plain_message(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        port = server.server_port
        server.server_close()
        code, text = self.run_probe(f"http://127.0.0.1:{port}")
        self.assertEqual(code, 2)
        self.assertIn("No model server answers", text)


if __name__ == "__main__":
    unittest.main()
