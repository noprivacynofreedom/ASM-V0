"""How the plain chat proxy (server.Handler._proxy) ends a reply when one side fails mid-stream.

Real server.Handler -> a scripted fake llama-swap on a free local port. Three ends are kept apart:
- the model side resets the connection: an error, the dead upstream is not drained;
- the model side goes silent until the read times out: an error, not drained;
- the page closes its socket after output began: not an error, the reply is drained and saved.
"""
import http.client
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src-tauri", "resources", "atlas"))
_DATA = tempfile.TemporaryDirectory(prefix="atlas-proxy-stream-test-")
os.environ.setdefault("ATLAS_DATA_DIR", _DATA.name)  # never touch real chats, memory or library
os.environ.setdefault("ATLAS_OBSERVABILITY_DB", os.path.join(_DATA.name, "observability.sqlite3"))

import fake_llama_swap  # noqa: E402
import server  # noqa: E402


def sse(text):
    return ("data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": text}}]}) + "\n\n").encode()


class ScriptedUpstream(fake_llama_swap.H):
    """Sends the first piece of a reply, waits for the test, then acts out `mode`."""

    mode = "finish"
    gate = threading.Event()   # set by the test once Atlas forwarded the first piece
    over = threading.Event()   # set at the end of a test: release a stalled reply

    def _reset_connection(self):
        # SO_LINGER with a zero wait makes close() send a TCP reset instead of a normal end.
        linger = struct.pack("hh" if os.name == "nt" else "ii", 1, 0)
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        self.connection.close()
        self.close_connection = True

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return super().do_POST()
        self._body()
        cls = type(self)
        self.send_response(200)
        if cls.mode == "big_json_then_reset":
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"choices":[{"message":{"content":"' + b"a" * 4096)
            self.wfile.flush()
            cls.gate.wait(10)
            return self._reset_connection()
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if cls.mode == "error_in_stream":
            self.wfile.write(b'data: {"error": {"message": "model crashed"}}\n\ndata: [DONE]\n\n')
            return self.wfile.flush()
        self.wfile.write(sse("Hello"))
        self.wfile.flush()
        if cls.mode == "stall":
            cls.over.wait(10)
            return
        cls.gate.wait(10)
        if cls.mode == "reset":
            return self._reset_connection()
        for word in (" brave", " new", " world"):
            self.wfile.write(sse(word))
            self.wfile.flush()
            time.sleep(0.05)
        self.wfile.write(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        self.wfile.flush()


class QuietServer(fake_llama_swap.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass  # a reset on purpose is not a test failure


class ProxyStreamFailureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = QuietServer(("127.0.0.1", 0), ScriptedUpstream)
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()
        cls.fake.server_close()

    def setUp(self):
        ScriptedUpstream.gate.clear()
        ScriptedUpstream.over.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (server.UPSTREAM_PORT, server.DATA_DIR, server.DATA, dict(server.SETTINGS))
        server.UPSTREAM_PORT = self.fake.server_address[1]
        server.DATA_DIR = self.tmp.name
        server.DATA = os.path.join(self.tmp.name, "data.json")
        with open(server.DATA, "w", encoding="utf-8") as f:
            json.dump({"bots": [], "chats": [{"id": "c1", "messages": [{"role": "user", "content": "hi"}]}]}, f)
        server.SETTINGS["embedding_model"] = ""
        server.SETTINGS["mcp_auto_tools"] = False
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        ScriptedUpstream.over.set()
        ScriptedUpstream.gate.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        server.UPSTREAM_PORT, server.DATA_DIR, server.DATA, settings = self.saved
        server.SETTINGS.clear()
        server.SETTINGS.update(settings)
        self.tmp.cleanup()

    def start_chat(self, mode, request_id):
        """Send one chat message through Atlas. Returns the open (connection, response)."""
        ScriptedUpstream.mode = mode
        body = {"model": "assist", "stream": True, "messages": [{"role": "user", "content": "hi"}],
                "_atlas_context": {"conversation_id": "c1", "request_id": request_id, "live_harness": True}}
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(body), headers={"Content-Type": "application/json"})
        return conn, conn.getresponse()

    def read_until(self, resp, marker):
        buf = b""
        while marker not in buf:
            chunk = resp.read1(65536)
            self.assertTrue(chunk, f"stream ended before {marker!r}: {buf[-200:]!r}")
            buf += chunk
        return buf

    def finished_task(self, request_id):
        """The Live task of the reply, once it left the running state."""
        task = None
        for _ in range(100):
            task = server.live_hub.HUB.get_task(f"chat_{request_id}")
            if task and task["status"] not in ("running", "queued"):
                return task
            time.sleep(0.05)
        self.fail(f"Live task did not finish: {task}")

    def failures(self, task):
        return (task.get("next_time") or {}).get("failures") or []

    def test_upstream_reset_is_an_error_and_is_not_drained(self):
        with mock.patch.object(server, "_drain_and_save") as drain:
            conn, resp = self.start_chat("reset", "reset1")
            self.read_until(resp, b"Hello")
            ScriptedUpstream.gate.set()
            resp.read()
            conn.close()
            task = self.finished_task("reset1")
        drain.assert_not_called()
        self.assertEqual(task["status"], "error")
        self.assertTrue(any("ended with an error" in f and "ConnectionResetError" in f for f in self.failures(task)),
                        self.failures(task))

    def test_upstream_timeout_is_an_error_and_is_not_drained(self):
        real = http.client.HTTPConnection

        def short_upstream_timeout(host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, **kw):
            # Only the proxy's own 900 s upstream timeout is cut, so the test does not wait 15 minutes.
            return real(host, port, timeout=1.0 if timeout == 900 else timeout, **kw)

        with mock.patch.object(server, "_drain_and_save") as drain, \
                mock.patch.object(http.client, "HTTPConnection", short_upstream_timeout):
            conn, resp = self.start_chat("stall", "timeout1")
            self.read_until(resp, b"Hello")
            resp.read()
            conn.close()
            task = self.finished_task("timeout1")
        drain.assert_not_called()
        self.assertEqual(task["status"], "error")
        self.assertTrue(any("ended with an error" in f and "TimeoutError" in f for f in self.failures(task)),
                        self.failures(task))

    def test_client_disconnect_after_output_drains_and_saves_the_reply(self):
        with mock.patch.object(server, "_drain_and_save", wraps=server._drain_and_save) as drain:
            conn, resp = self.start_chat("finish", "gone1")
            self.read_until(resp, b"Hello")
            resp.close()                      # the window closes after output began
            conn.close()                      # (the response object holds the socket open until it is closed too)
            ScriptedUpstream.gate.set()       # the model goes on
            task = self.finished_task("gone1")
        drain.assert_called_once()
        self.assertEqual(task["status"], "done")
        self.assertEqual(self.failures(task), [])
        with open(server.DATA, encoding="utf-8") as f:
            messages = json.load(f)["chats"][0]["messages"]
        self.assertEqual(messages[-1]["role"], "assistant")
        # The whole reply: the part sent before the window closed, and the part read after.
        self.assertEqual(messages[-1]["content"], "Hello brave new world")
        self.assertEqual(task["output"], "Hello brave new world")

    def test_error_inside_an_http_200_stream_is_a_failed_reply(self):
        with mock.patch.object(server.OPS, "record_local_event") as record:
            conn, resp = self.start_chat("error_in_stream", "err200")
            resp.read()
            conn.close()
            task = self.finished_task("err200")
            for _ in range(40):  # the operations event is written just after the Live task ends
                kinds = [call.args[2] for call in record.call_args_list]
                if "chat.request.failed" in kinds or "chat.request.completed" in kinds:
                    break
                time.sleep(0.05)
        self.assertEqual(task["status"], "error")
        self.assertTrue(any("model crashed" in f for f in self.failures(task)), self.failures(task))
        self.assertIn("chat.request.failed", kinds)
        self.assertNotIn("chat.request.completed", kinds)

    def test_unread_big_body_plus_read_failure_still_reports_the_error(self):
        # Two conditions at once: the JSON body is over the cap (answer not known) and the read fails.
        with mock.patch.object(server.reply_insights, "_MAX_JSON_BODY", 1024):
            conn, resp = self.start_chat("big_json_then_reset", "big1")
            self.read_until(resp, b"a" * 4096)
            ScriptedUpstream.gate.set()
            resp.read()
            conn.close()
            task = self.finished_task("big1")
        self.assertEqual(task["status"], "error")
        failures = self.failures(task)
        self.assertTrue(any("ended with an error" in f for f in failures), failures)
        self.assertFalse(any("no answer text" in f for f in failures), failures)


class PumpProxyStreamTests(unittest.TestCase):
    def test_clean_end_forwards_every_chunk(self):
        chunks, seen = [b"a", b"b", b""], []
        self.assertEqual(server._pump_proxy_stream(lambda: chunks.pop(0), seen.append), "")
        self.assertEqual(seen, [b"a", b"b"])

    def test_read_failure_is_returned_as_text(self):
        def read():
            raise TimeoutError("timed out")
        self.assertEqual(server._pump_proxy_stream(read, lambda chunk: None), "TimeoutError: timed out")

    def test_page_write_failure_is_not_caught(self):
        def emit(chunk):
            raise BrokenPipeError("page gone")
        with self.assertRaises(BrokenPipeError):
            server._pump_proxy_stream(lambda: b"x", emit)


if __name__ == "__main__":
    unittest.main()
