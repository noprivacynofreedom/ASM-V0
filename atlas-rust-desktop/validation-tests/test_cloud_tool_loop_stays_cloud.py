"""A cloud tool chat (complete_fn set) must never call the local model server.

Two paths in mcp_chat's tool loop once went around complete_fn: the closing summary at the
tool-round limit, and the text-only retry after an empty answer. Both posted the whole chat,
tool results included, to the local server with a "cloud:" model name.

No network: every local transport is replaced by a fake that only records the call.
"""
import copy
import pathlib
import sys
import unittest
from unittest import mock

ATLAS_DIR = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import mcp_chat

MODEL = "cloud:anthropic"
TOOL_RESULT_MARKER = "secret-tool-result-7731"


def completion(message, tokens=0):
    out = {"id": "test", "model": "fake",
           "choices": [{"index": 0, "message": message,
                        "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}]}
    if tokens:
        out["usage"] = {"prompt_tokens": tokens, "completion_tokens": tokens, "total_tokens": tokens * 2}
    return out


def reasoning_only():
    """No user-facing text, so the loop makes its text-only retry."""
    return {"role": "assistant", "content": "", "reasoning_content": "only private reasoning"}


def tool_call(n):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": f"c{n}", "type": "function",
         "function": {"name": "atlas__write_file", "arguments": '{"path":"file%d.txt"}' % n}}]}


def answer(text):
    return {"role": "assistant", "content": text}


class FakeMonitor:
    def status(self):
        return {"servers": [{"name": "atlas", "state": "online", "process_running": True,
                             "tools": [{"name": "write_file", "description": "write",
                                        "inputSchema": {"type": "object", "properties": {}}}]}]}

    def call_tool(self, server, tool, args, timeout=45):
        return {"server": server, "tool": tool, "status": "EXECUTED_UNVERIFIED",
                "verification": "not_performed", "result": {"note": TOOL_RESULT_MARKER}}


class Script:
    """Hands out the scripted completions in order and keeps every payload it was given."""

    def __init__(self, *completions):
        self.left, self.payloads = list(completions), []

    def __call__(self, payload):
        # Snapshot: the loop mutates the request's messages in place across rounds, so a
        # by-reference record would let a later tool result leak back into an earlier payload.
        self.payloads.append(copy.deepcopy(payload))
        return self.left.pop(0)


class ToolLoopCase(unittest.TestCase):
    def setUp(self):
        # Must live in setUp: a class-decorator patch.dict only wraps test* methods
        # declared on THIS class, so it would never reach the subclasses' tests, and the
        # fake write_file would stall 600 s on the approval gate.
        env = mock.patch.dict("os.environ", {"ATLAS_WRITE_APPROVAL": "auto"})
        env.start()
        self.addCleanup(env.stop)

        self.local_calls, self.timing_rows = [], []

        def local(name):
            def fake(host, port, request, *args, **kwargs):
                self.local_calls.append((name, request.get("model")))
                return completion(answer("answer from the LOCAL server"))
            return fake

        for target, new in (("_post_completion", local("_post_completion")),
                            ("_stream_completion", local("_stream_completion")),
                            ("_is_loaded", lambda host, port, model: None)):
            patcher = mock.patch.object(mcp_chat, target, new=new)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(mcp_chat.chat_timing, "write", new=self.timing_rows.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_loop(self, **kwargs):
        request = {"model": MODEL, "messages": [{"role": "user", "content": "write the files"}]}
        return mcp_chat.run_tool_loop(request, FakeMonitor(), lambda event: None, "127.0.0.1", 9, **kwargs)


class CloudStaysCloudTests(ToolLoopCase):
    def check_round_limit(self, **kwargs):
        cloud = Script(completion(tool_call(1), 10), completion(tool_call(2), 10),
                       completion(answer("Cloud summary: work unfinished."), 10))
        result, events = self.run_loop(max_rounds=2, complete_fn=cloud, **kwargs)

        self.assertEqual(self.local_calls, [])
        self.assertEqual(result["choices"][0]["message"]["content"], "Cloud summary: work unfinished.")
        self.assertEqual(len(events), 2)
        self.assertEqual(len(cloud.payloads), 3)
        closing = cloud.payloads[-1]
        self.assertEqual(closing["model"], MODEL)
        self.assertNotIn("tools", closing)
        self.assertNotIn("tool_choice", closing)
        self.assertIn("round limit", closing["messages"][-1]["content"])
        self.assertIn(TOOL_RESULT_MARKER, str(closing["messages"]))
        self.assertEqual(result["atlas_usage_total"],
                         {"prompt_tokens": 30, "completion_tokens": 30, "total_tokens": 60, "rounds": 3})
        self.assertEqual(len(self.timing_rows), 3)

    def test_round_limit_summary_uses_complete_fn(self):
        self.check_round_limit()

    def test_round_limit_summary_uses_complete_fn_with_on_delta(self):
        self.check_round_limit(on_delta=lambda piece: None)

    def check_empty_answer_retry(self, **kwargs):
        cloud = Script(completion(tool_call(1), 10), completion(reasoning_only(), 10),
                       completion(answer("Cloud final answer."), 10))
        result, _events = self.run_loop(complete_fn=cloud, **kwargs)

        self.assertEqual(self.local_calls, [])
        self.assertEqual(result["choices"][0]["message"]["content"], "Cloud final answer.")
        self.assertEqual(len(cloud.payloads), 3)
        retry = cloud.payloads[-1]
        self.assertEqual(retry["model"], MODEL)
        self.assertNotIn("tools", retry)
        self.assertNotIn("tool_choice", retry)
        self.assertIs(retry["stream"], False)
        self.assertIs(retry["chat_template_kwargs"]["enable_thinking"], False)
        self.assertEqual(retry["max_tokens"], 4096)
        self.assertIn(TOOL_RESULT_MARKER, str(retry["messages"]))
        self.assertEqual(result["atlas_usage_total"],
                         {"prompt_tokens": 30, "completion_tokens": 30, "total_tokens": 60, "rounds": 3})
        self.assertEqual(len(self.timing_rows), 3)

    def test_empty_answer_retry_uses_complete_fn(self):
        self.check_empty_answer_retry()

    def test_empty_answer_retry_uses_complete_fn_with_on_delta(self):
        self.check_empty_answer_retry(on_delta=lambda piece: None)

    def test_stop_before_the_retry_makes_no_further_call(self):
        token = mcp_chat.CancelToken()
        payloads = []

        def cloud(payload):
            payloads.append(payload)
            token.set()  # Stop arrives while this call runs
            return completion(reasoning_only())

        with self.assertRaises(mcp_chat.Cancelled):
            self.run_loop(complete_fn=cloud, cancel=token)
        self.assertEqual(self.local_calls, [])
        self.assertEqual(len(payloads), 1)


class LocalPathUnchangedTests(ToolLoopCase):
    """Without complete_fn the two calls keep their old transport and write no extra timing row."""

    def run_local(self, post=(), stream=(), **kwargs):
        post_script, stream_script = Script(*post), Script(*stream)
        with mock.patch.object(mcp_chat, "_post_completion", new=lambda h, p, req: post_script(req)), \
             mock.patch.object(mcp_chat, "_stream_completion",
                               new=lambda h, p, req, on_delta=None: stream_script(req)):
            result, _events = self.run_loop(**kwargs)
        self.assertEqual((post_script.left, stream_script.left), ([], []))
        # Every local call must keep the model and the conversation history, and the
        # text-only closing/retry call must drop the tool controls (same guarantees the
        # cloud tests assert) — outcome-only checks would miss a lost model or leaked tools.
        all_payloads = post_script.payloads + stream_script.payloads
        self.assertTrue(all_payloads)
        for payload in all_payloads:
            self.assertEqual(payload["model"], MODEL)
            # The original user turn must survive into every call, not just a nonempty list.
            self.assertIn({"role": "user", "content": "write the files"}, payload["messages"])
        text_only = [p for p in all_payloads if "tools" not in p]
        self.assertTrue(text_only, "no text-only closing/retry call was recorded")
        for payload in text_only:
            self.assertNotIn("tool_choice", payload)
        self.local_payloads = all_payloads
        self.local_post_payloads = post_script.payloads
        return result

    def test_round_limit_summary_is_not_streamed(self):
        result = self.run_local(
            stream=[completion(tool_call(1), 10)],
            post=[completion(answer("Local summary."), 10)],
            max_rounds=1, on_delta=lambda piece: None)
        self.assertEqual(result["choices"][0]["message"]["content"], "Local summary.")
        self.assertEqual(result["atlas_usage_total"]["rounds"], 2)
        self.assertEqual(len(self.timing_rows), 1)
        # The POST closing request specifically must carry the tool result forward (as the
        # cloud test asserts on its closing payload) — not merely some earlier recorded payload.
        self.assertIn(TOOL_RESULT_MARKER, str(self.local_post_payloads[-1]["messages"]))

    def test_empty_answer_retry_streams_when_the_chat_streams(self):
        result = self.run_local(
            stream=[completion(reasoning_only(), 10), completion(answer("Local retry."), 10)],
            on_delta=lambda piece: None)
        self.assertEqual(result["choices"][0]["message"]["content"], "Local retry.")
        self.assertEqual(result["atlas_usage_total"]["rounds"], 2)
        self.assertEqual(len(self.timing_rows), 1)

    def test_empty_answer_retry_is_not_streamed_otherwise(self):
        result = self.run_local(
            post=[completion(reasoning_only(), 10), completion(answer("Local retry."), 10)])
        self.assertEqual(result["choices"][0]["message"]["content"], "Local retry.")
        self.assertEqual(result["atlas_usage_total"]["rounds"], 2)
        self.assertEqual(len(self.timing_rows), 1)


if __name__ == "__main__":
    unittest.main()
