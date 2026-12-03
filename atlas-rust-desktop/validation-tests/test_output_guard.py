"""Output guard: stop looping replies and surprise Chinese/Korean text, without touching normal output."""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src-tauri", "resources", "atlas"))

import llm  # noqa: E402
import mcp_chat  # noqa: E402
import output_guard  # noqa: E402


def sse(delta=None, finish=None, **extra):
    choice = {"index": 0, "delta": delta or {}, "finish_reason": finish}
    return ("data: " + json.dumps({"choices": [choice], **extra}) + "\n\n").encode("utf-8")


class FakeModel:
    """A local OpenAI-style endpoint that streams the given SSE events."""

    def __init__(self, events):
        self.events, self.requests, self.sent = events, [], 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                outer.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    for event in outer.events:
                        self.wfile.write(event)
                        self.wfile.flush()
                        outer.sent += 1
                    self.wfile.write(b"data: [DONE]\n\n")
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FindLoopTests(unittest.TestCase):
    def assert_loop(self, text):
        self.assertIsNotNone(output_guard.find_loop(text), repr(text[-80:]))

    def assert_clean(self, text):
        self.assertIsNone(output_guard.find_loop(text), repr(text[-80:]))

    def test_loops_seen_in_real_chats(self):
        self.assert_loop("I will run it. " + "down " * 200)
        self.assert_loop("own " * 200)
        self.assert_loop("Plan:\n" + "(set-" * 120)
        self.assert_loop("Let " * 200)
        self.assert_loop("great, " * 100)
        self.assert_loop("Checks: " + "I will confirm. I will show proof. I will explain. " * 20)

    def test_code_fence_loop_from_the_sampling_test(self):
        self.assert_loop("Here is the block.\n" + "```\n\n" * 450)

    def test_cut_keeps_the_good_start(self):
        text = "The answer is 408.\n" + "great, " * 300
        cut = output_guard.find_loop(text)
        self.assertTrue(text[:cut].startswith("The answer is 408."))
        self.assertLess(cut, 120)

    def test_only_the_tail_counts(self):
        self.assert_clean("down " * 200 + "\nThat was the sample the user asked about. It ends here, and the reply goes on.")

    def test_normal_output_is_left_alone(self):
        self.assert_clean("=" * 200)
        self.assert_clean("| --- " * 20 + "|\n" + "".join(f"| row {i} | value {i * 7} |\n" for i in range(60)))
        self.assert_clean("".join(f"        self.option_{i}_enabled = False\n" for i in range(80)))
        self.assert_clean("    0, 0, 0, 0, 0, 0, 0, 0,\n" * 12)
        self.assert_clean('fmt.Println("==========================================")\n' * 3)
        self.assert_clean("no " * 30)
        self.assert_clean("")


class ForeignTextTests(unittest.TestCase):
    CHINESE = "这是一个很长的中文回答，模型突然开始说中文，用户并没有要求这样做。" * 3

    def guard(self, user_text):
        return output_guard.Guard([{"role": "system", "content": "Reply in English."},
                                   {"role": "user", "content": user_text}])

    def test_surprise_chinese_trips(self):
        reason = self.guard("why is my build slow").feed("content", "Sure. " + self.CHINESE)
        self.assertEqual(reason, "foreign")

    def test_surprise_korean_trips(self):
        self.assertEqual(self.guard("hello").feed("reasoning", "안녕하세요 반갑습니다 " * 8), "foreign")

    def test_allowed_when_the_user_asks_or_writes_it(self):
        self.assertIsNone(self.guard("translate this into Chinese").feed("content", self.CHINESE))
        self.assertIsNone(self.guard("这是什么意思").feed("content", self.CHINESE))

    def test_allowed_when_a_tool_result_holds_it(self):
        guard = output_guard.Guard([{"role": "user", "content": "read the file"},
                                    {"role": "tool", "content": "标题: 说明"}])
        self.assertIsNone(guard.feed("content", self.CHINESE))

    def test_an_earlier_drifted_reply_does_not_unlock_it(self):
        guard = output_guard.Guard([{"role": "user", "content": "hello"},
                                    {"role": "assistant", "content": self.CHINESE},
                                    {"role": "user", "content": "english please"}])
        self.assertEqual(guard.feed("content", self.CHINESE), "foreign")

    def test_a_few_characters_are_fine(self):
        self.assertIsNone(self.guard("hello").feed("content", "The word 中文 means Chinese."))

    def test_loop_in_thinking_trips_when_fed_in_pieces(self):
        guard, reason = self.guard("go"), None
        for _ in range(300):
            reason = guard.feed("reasoning", "I will confirm. ")
            if reason:
                break
        self.assertEqual(reason, "loop")


class StreamRelayTests(unittest.TestCase):
    def relay(self, events, user="go", held=b""):
        chunks = iter(events)
        source = output_guard.GuardedStream(lambda size: next(chunks, b""),
                                            output_guard.Guard([{"role": "user", "content": user}]), held=held)
        out = []
        while True:
            data = source.read1(8192)
            if not data:
                return source.reason, b"".join(out).decode("utf-8")
            out.append(data)

    def test_clean_stream_passes_byte_for_byte(self):
        events = [sse({"content": "Hello "}), sse({"content": "there."}, "stop"), b"data: [DONE]\n\n"]
        reason, out = self.relay(events)
        self.assertIsNone(reason)
        self.assertEqual(out.encode(), b"".join(events))

    def test_lines_split_across_chunks_survive(self):
        raw = sse({"content": "abc"}) + b"data: [DONE]\n\n"
        reason, out = self.relay([raw[:9], raw[9:30], raw[30:]])
        self.assertIsNone(reason)
        self.assertEqual(out.encode(), raw)

    def test_loop_stops_early_and_says_why(self):
        reason, out = self.relay([sse({"content": "down "}) for _ in range(2000)])
        self.assertEqual(reason, "loop")
        self.assertLess(out.count("down "), 300)
        self.assertIn("Atlas stopped this reply", out)
        self.assertTrue(out.rstrip().endswith("data: [DONE]"))

    def test_bytes_already_read_are_checked_too(self):
        reason, out = self.relay([], held=sse({"content": "own " * 400}))
        self.assertEqual(reason, "loop")
        self.assertIn("Atlas stopped this reply", out)


class LiveStreamTransportTests(unittest.TestCase):
    """The streamed tool loop the chat window uses (mcp_chat._stream_completion)."""

    def stream(self, events):
        model = FakeModel(events)
        self.addCleanup(model.close)
        shown = []
        result = mcp_chat._stream_completion("127.0.0.1", model.port,
                                             {"model": "coder", "messages": [{"role": "user", "content": "go"}]},
                                             on_delta=shown.append)
        return result, "".join(shown)

    def test_a_normal_reply_is_unchanged(self):
        result, shown = self.stream([sse({"content": "Hi "}), sse({"content": "there"}, "stop")])
        self.assertEqual(result["choices"][0]["message"]["content"], "Hi there")
        self.assertEqual(shown, "Hi there")
        self.assertNotIn("atlas_guard", result)

    def test_loop_is_cut_shown_and_runs_no_tool(self):
        events = [sse({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "x", "arguments": "{}"}}]})]
        result, shown = self.stream(events + [sse({"content": "own "}) for _ in range(3000)])
        message = result["choices"][0]["message"]
        self.assertEqual(result["atlas_guard"], "loop")
        self.assertNotIn("tool_calls", message)
        self.assertLess(len(message["content"]), 600)
        self.assertLess(len(shown), 1500)
        self.assertIn("Atlas stopped this reply", shown)

    def test_a_looping_think_phase_is_cut(self):
        result, _ = self.stream([sse({"reasoning_content": "I will confirm. "}) for _ in range(3000)])
        self.assertEqual(result["atlas_guard"], "loop")
        self.assertIn("Atlas stopped this reply", result["choices"][0]["message"]["content"])


class ToolLoopTransportTests(unittest.TestCase):
    """The MCP tool loop must see a runaway reply while it is generated, not after."""

    def post(self, events, user="go"):
        model = FakeModel(events)
        self.addCleanup(model.close)
        result = mcp_chat._post("127.0.0.1", model.port, {"model": "coder", "stream": False,
                                                            "messages": [{"role": "user", "content": user}]})
        return model, result

    def test_rebuilds_text_usage_and_timings(self):
        model, result = self.post([sse({"reasoning_content": "think"}), sse({"content": "Hi "}),
                                   sse({"content": "there"}, "stop"),
                                   sse(usage={"prompt_tokens": 5, "completion_tokens": 3}, timings={"predicted_n": 3})])
        message = result["choices"][0]["message"]
        self.assertEqual(message["content"], "Hi there")
        self.assertEqual(message["reasoning_content"], "think")
        self.assertEqual(result["choices"][0]["finish_reason"], "stop")
        self.assertEqual(result["usage"]["completion_tokens"], 3)
        self.assertEqual(result["timings"]["predicted_n"], 3)
        self.assertTrue(model.requests[0]["stream"])

    def test_rebuilds_tool_calls(self):
        _, result = self.post([
            sse({"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                                 "function": {"name": "git__status", "arguments": "{\"pa"}}]}),
            sse({"tool_calls": [{"index": 0, "function": {"arguments": "th\": \".\"}"}}]}, "tool_calls")])
        call = result["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual((call["id"], call["function"]["name"]), ("c1", "git__status"))
        self.assertEqual(json.loads(call["function"]["arguments"]), {"path": "."})

    def test_loop_is_cut_and_no_tool_runs(self):
        _, result = self.post([sse({"content": "own "}) for _ in range(3000)])
        message = result["choices"][0]["message"]
        self.assertLess(len(message["content"]), 600)
        self.assertIn("Atlas stopped this reply", message["content"])
        self.assertNotIn("tool_calls", message)
        self.assertEqual(result["choices"][0]["finish_reason"], "stop")


class SwarmClientTests(unittest.TestCase):
    def test_swarm_stream_cuts_the_loop(self):
        model = FakeModel([sse({"content": "enough, "}) for _ in range(3000)])
        self.addCleanup(model.close)
        original = llm._base_url
        llm._base_url = lambda: f"http://127.0.0.1:{model.port}"
        self.addCleanup(setattr, llm, "_base_url", original)
        text = llm.call_llm("plan it", model="coder", local_only=True, on_text=lambda kind, piece: None)
        self.assertLess(len(text), 600)


class LanguageLockTests(unittest.TestCase):
    def test_default_prompt_sets_the_language(self):
        path = os.path.join(HERE, "..", "src-tauri", "resources", "atlas", "prompts", "default-prompt.md")
        with open(path, encoding="utf-8") as handle:
            self.assertIn("Write your replies and your thinking in English", handle.read())


if __name__ == "__main__":
    unittest.main()
