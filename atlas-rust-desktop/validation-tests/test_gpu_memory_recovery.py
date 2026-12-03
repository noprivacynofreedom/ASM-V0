"""A graphics memory error must restart the model by itself, on every path a reply can take.

Seen on the PC 2026-11-30: llama-server failed with "vk::Queue::submit: ErrorOutOfDeviceMemory", stayed
alive, and then never started the next request. The fake below copies llama-swap v270: it unloads on
GET /unload and has no POST /unload. Error shapes copy llama-server b10549.
"""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src-tauri", "resources", "atlas"))
_DATA = tempfile.TemporaryDirectory(prefix="atlas-gpu-memory-test-")
os.environ.setdefault("ATLAS_DATA_DIR", _DATA.name)  # never touch real chats, memory or library
os.environ.setdefault("ATLAS_OBSERVABILITY_DB", os.path.join(_DATA.name, "observability.sqlite3"))

import llm  # noqa: E402
import mcp_chat  # noqa: E402
import server  # noqa: E402

OOM = {"error": {"code": 500, "message": "decode() failed: vk::Queue::submit: ErrorOutOfDeviceMemory",
                 "type": "server_error"}}
TOO_LONG = {"error": {"code": 400, "message": "the request exceeds the available context size"}}
OTHER = {"error": {"code": 500, "message": "model crashed"}}
REQUEST = {"model": "coder", "messages": [{"role": "user", "content": "go"}]}


def sse(obj):
    return ("data: " + json.dumps(obj) + "\n\n").encode()


def piece(text, finish=None):
    return sse({"choices": [{"index": 0, "delta": {"content": text} if text else {}, "finish_reason": finish}]})


class FakeSwap:
    """llama-swap v270. `script` has one step per chat request. The last step repeats."""

    def __init__(self, *script):
        self.script, self.chats, self.unloads = list(script), 0, 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, body, ctype="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/unload":
                    outer.unloads += 1
                    return self.reply(200, b"OK")
                return self.reply(200, b'{"data": [{"id": "coder"}], "running": []}')

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path != "/v1/chat/completions":
                    return self.reply(405, b"Method Not Allowed")  # v270 has no POST /unload
                step = outer.script[min(outer.chats, len(outer.script) - 1)]
                outer.chats += 1
                if isinstance(step, dict):  # the request fails before the stream starts
                    return self.reply(step["error"]["code"], json.dumps(step).encode())
                self.reply(200, b"".join(step) + b"data: [DONE]\n\n", "text/event-stream")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


GOOD_REPLY = [piece("Fine "), piece("now."), piece("", "stop")]
FAILS_AT_ONCE = [sse(OOM)]
FAILS_MID_REPLY = [piece("Hello "), sse(OOM)]


class Base(unittest.TestCase):
    def setUp(self):
        mcp_chat._RECOVER_LAST[0] = 0.0
        for patcher in (mock.patch.dict(os.environ, {"ATLAS_NO_REAP": "1"}),):
            patcher.start()
            self.addCleanup(patcher.stop)

    def swap(self, *script):
        fake = FakeSwap(*script)
        self.addCleanup(fake.close)
        return fake


class RecoveryRuleTests(Base):
    def test_it_unloads_with_the_command_llama_swap_has(self):
        fake = self.swap(GOOD_REPLY)
        self.assertTrue(mcp_chat.recover_model_server("127.0.0.1", fake.port, "llama-swap upstream HTTP 502: x"))
        self.assertEqual(fake.unloads, 1)

    def test_each_failed_start_and_the_memory_error_count(self):
        reasons = ["upstream command exited prematurely", "502 upstream", "503 upstream", "504 upstream",
                   "The model server closed the stream with no answer", "llama-swap upstream HTTP 503: busy",
                   "llama-swap upstream error: decode() failed: vk::Queue::submit: ErrorOutOfDeviceMemory"]
        fake = self.swap(GOOD_REPLY)
        for reason in reasons:
            with self.subTest(reason=reason):
                mcp_chat._RECOVER_LAST[0] = 0.0
                self.assertTrue(mcp_chat.recover_model_server("127.0.0.1", fake.port, reason))

    def test_an_ordinary_error_does_not_unload_the_model(self):
        fake = self.swap(GOOD_REPLY)
        for reason in ("llama-swap upstream HTTP 400: the request exceeds the available context size",
                       "llama-swap upstream HTTP 500: Failed to parse input at pos 5020",
                       "llama-swap upstream error: model crashed"):
            with self.subTest(reason=reason):
                self.assertFalse(mcp_chat.recover_model_server("127.0.0.1", fake.port, reason))
        self.assertEqual(fake.unloads, 0)


class ToolChatTests(Base):
    def stream(self, fake, shown):
        return mcp_chat._complete_streaming("127.0.0.1", fake.port, dict(REQUEST), shown.append)

    def test_error_before_any_text_restarts_and_retries(self):
        fake, shown = self.swap(OOM, GOOD_REPLY), []
        result = self.stream(fake, shown)
        self.assertEqual(result["choices"][0]["message"]["content"], "Fine now.")
        self.assertEqual((fake.unloads, fake.chats), (1, 2))

    def test_error_after_text_restarts_but_does_not_repeat_the_text(self):
        fake, shown = self.swap(FAILS_MID_REPLY, GOOD_REPLY), []
        with self.assertRaises(RuntimeError):
            self.stream(fake, shown)
        self.assertEqual("".join(shown), "Hello ")
        self.assertEqual((fake.unloads, fake.chats), (1, 1))

    def test_a_second_memory_error_still_leaves_no_broken_server(self):
        fake, shown = self.swap(OOM), []
        with self.assertRaises(RuntimeError):
            self.stream(fake, shown)
        self.assertEqual((fake.unloads, fake.chats), (2, 2))

    def test_a_reply_without_live_text_restarts_and_retries(self):
        fake = self.swap(FAILS_AT_ONCE, GOOD_REPLY)
        result = mcp_chat._complete("127.0.0.1", fake.port, dict(REQUEST, stream=False))
        self.assertEqual(result["choices"][0]["message"]["content"], "Fine now.")
        self.assertEqual((fake.unloads, fake.chats), (1, 2))


class ErrorTextTests(Base):
    def test_tool_chat_says_what_happened_in_plain_words(self):
        error = RuntimeError("llama-swap upstream error: " + OOM["error"]["message"])
        text = server.friendly_model_error(error)
        self.assertIn("The graphics card ran out of memory", text)
        self.assertIn("ErrorOutOfDeviceMemory", text)  # the detail stays, for a bug report


class SwarmTests(Base):
    def ask(self, fake, **kwargs):
        with mock.patch.object(llm, "_base_url", lambda: f"http://127.0.0.1:{fake.port}"):
            return llm.call_llm("plan it", model="coder", local_only=True, **kwargs)

    def test_a_cut_swarm_reply_is_an_error_and_restarts_the_model(self):
        fake = self.swap(FAILS_MID_REPLY)
        with self.assertRaises(RuntimeError):
            self.ask(fake, on_text=lambda kind, text: None)
        self.assertEqual(fake.unloads, 1)

    def test_a_failed_swarm_call_restarts_the_model(self):
        for kwargs in ({}, {"on_text": lambda kind, text: None}):
            with self.subTest(live=bool(kwargs)):
                mcp_chat._RECOVER_LAST[0] = 0.0
                fake = self.swap(OOM)
                with self.assertRaises(RuntimeError):
                    self.ask(fake, **kwargs)
                self.assertEqual(fake.unloads, 1)


class PlainChatTests(Base):
    """The chat window's normal path: server.Handler passes the model stream to the page."""

    def chat(self, fake):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patcher in (mock.patch.object(server, "UPSTREAM_PORT", fake.port),
                        mock.patch.object(server, "DATA_DIR", folder.name),
                        mock.patch.object(server, "DATA", os.path.join(folder.name, "data.json")),
                        mock.patch.dict(server.SETTINGS, {"embedding_model": "", "mcp_auto_tools": False})):
            patcher.start()
            self.addCleanup(patcher.stop)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=40)
        self.addCleanup(conn.close)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(dict(REQUEST, stream=True)),
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, response.read().decode()

    def page_error(self, body):
        """The error text the chat page would show. The page reads `atlas_error`, not `error`."""
        for line in body.splitlines():
            if line.startswith("data:") and "atlas_error" in line:
                return json.loads(line[5:])["atlas_error"]
        return ""

    def test_error_mid_reply_is_shown_and_restarts_the_model(self):
        fake = self.swap(FAILS_MID_REPLY)
        _, body = self.chat(fake)
        self.assertIn("Hello", body)
        self.assertIn("ran out of memory", self.page_error(body))
        self.assertEqual(fake.unloads, 1)

    def test_error_before_the_reply_restarts_and_retries(self):
        for first in (OOM, FAILS_AT_ONCE):
            with self.subTest(first="HTTP 500" if first is OOM else "stream"):
                mcp_chat._RECOVER_LAST[0] = 0.0
                fake = self.swap(first, GOOD_REPLY)
                status, body = self.chat(fake)
                self.assertEqual(status, 200)
                self.assertIn("Fine ", body)
                self.assertEqual(self.page_error(body), "")
                self.assertEqual((fake.unloads, fake.chats), (1, 2))

    def test_the_error_is_shown_when_it_happens_twice(self):
        fake = self.swap(OOM)
        status, body = self.chat(fake)
        self.assertEqual(status, 500)
        self.assertIn("ErrorOutOfDeviceMemory", body)
        self.assertEqual((fake.unloads, fake.chats), (2, 2))  # one retry, and no broken server left behind

    def test_another_server_error_passes_through_without_a_restart(self):
        for step in (TOO_LONG, OTHER):
            with self.subTest(code=step["error"]["code"]):
                fake = self.swap(step)
                status, body = self.chat(fake)
                self.assertEqual(status, step["error"]["code"])
                self.assertEqual(json.loads(body), step)
                self.assertEqual((fake.unloads, fake.chats), (0, 1))

    def test_another_error_mid_reply_is_shown_without_a_restart(self):
        fake = self.swap([piece("Hello "), sse(OTHER)])
        _, body = self.chat(fake)
        self.assertIn("model crashed", self.page_error(body))
        self.assertEqual(fake.unloads, 0)

    def test_a_reply_that_talks_about_the_error_is_left_alone(self):
        fake = self.swap([piece("ErrorOutOfDeviceMemory means the GPU is full."), piece("", "stop")])
        _, body = self.chat(fake)
        self.assertEqual(self.page_error(body), "")
        self.assertEqual(fake.unloads, 0)


if __name__ == "__main__":
    unittest.main()
