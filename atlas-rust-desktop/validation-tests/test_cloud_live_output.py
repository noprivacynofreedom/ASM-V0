"""A cloud answer reaches its Live task while it streams, and is there exactly once at the end.

Runs the real cloud chat handler. The model call is a fake: no network, no key.
"""
import io
import json
import unittest
from unittest import mock

import test_cloud_anthropic_sampling as base  # noqa: F401  (puts the atlas folder on sys.path)

import live_hub
import mcp_chat
import server


def _completion(text):
    return {"id": "c", "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}


def _page_answer(page):
    """The answer text the page shows: every content delta of the stream, joined."""
    parts = []
    for line in page.splitlines():
        if line.startswith("data: {"):
            for choice in json.loads(line[6:]).get("choices") or []:
                parts.append((choice.get("delta") or {}).get("content") or "")
    return "".join(parts)


class CloudLiveOutput(unittest.TestCase):
    def run_chat(self, hub, cascade, stream=True, tools=False):
        """Run the real handler with a fake model call. Returns (finished Live task, text the page got)."""
        handler = server.Handler.__new__(server.Handler)
        handler.wfile, handler._atlas_ctx = io.BytesIO(), {}
        handler.send_response = handler.send_header = lambda *a, **k: None
        handler.end_headers = lambda: None
        handler._send = lambda *a, **k: None
        handler._cascade_cloud_chat = cascade
        request = {"model": "cloud:openrouter-free", "stream": stream, "atlas_mcp_tools": tools,
                   "messages": [{"role": "user", "content": "hi"}]}
        mcp = mock.Mock()
        mcp.status.return_value = {"configured": int(tools), "online": int(tools)}
        with mock.patch.object(server.live_hub, "HUB", hub), mock.patch.object(server, "_MCP", mcp), \
             mock.patch.object(server, "_learn_begin", return_value=(None, None)), \
             mock.patch.object(server, "_learn_finish"):
            handler._proxy_cloud_chat(request, [], {"live_harness": True})
        return hub.snapshot()["finished"][0], handler.wfile.getvalue().decode("utf-8")

    def chat(self, pieces, final=None, fail=None, stream=True):
        """One cloud chat. The fake model streams `pieces`, then returns `final` or raises `fail`.
        Returns (Live task output seen after each piece, finished task, text the page got)."""
        hub, seen = live_hub.LiveHub(), []

        def cascade(_payload, on_delta=None, on_reasoning=None):
            for piece in pieces:
                if on_delta:
                    on_delta(piece)
                    seen.append(hub.snapshot()["running"][0]["output"])
            if fail:
                raise fail
            return _completion(final), "Cloud (FAKE)"

        task, page = self.run_chat(hub, cascade, stream=stream)
        return seen, task, page

    def tool_chat(self, rounds, outside_final=None):
        """A cloud chat through the tool loop. Each round is (pieces it streams, answer it returns).
        With `outside_final`, the loop ends with an answer that no cloud call made."""
        queue = list(rounds)

        def cascade(_payload, on_delta=None, on_reasoning=None):
            pieces, answer = queue.pop(0)
            for piece in pieces:
                on_delta(piece)
            return _completion(answer), "Cloud (FAKE)"

        def loop(request, *_args, complete_fn=None, **_kwargs):
            done = [complete_fn(request) for _ in rounds]
            return (done[-1] if outside_final is None else _completion(outside_final)), []

        with mock.patch.object(mcp_chat, "run_tool_loop", loop):
            return self.run_chat(live_hub.LiveHub(), cascade, tools=True)

    def test_an_earlier_round_with_the_same_ending_does_not_hide_the_final_answer(self):
        task, page = self.tool_chat([(["The tree is not clean."], "The tree is not clean."), ([], "clean.")])
        self.assertEqual(_page_answer(page), "The tree is not clean.\n\nclean.")
        self.assertEqual(task["output"], "The tree is not clean.\n\nclean.")

    def test_an_answer_made_outside_the_cloud_call_is_sent(self):
        task, page = self.tool_chat([(["The tree is not clean."], "The tree is not clean.")], outside_final="clean.")
        self.assertEqual(_page_answer(page), "The tree is not clean.\n\nclean.")
        self.assertEqual(task["output"], "The tree is not clean.\n\nclean.")

    def test_a_streamed_final_round_is_not_repeated(self):
        task, page = self.tool_chat([(["Checking."], "Checking."), (["Tree is ", "clean."], "Tree is clean.")])
        self.assertEqual(_page_answer(page), "Checking.Tree is clean.")
        self.assertEqual(task["output"], "Checking.Tree is clean.")

    def test_the_task_grows_while_the_answer_streams(self):
        seen, task, _page = self.chat(["Hel", "lo"], final="Hello")
        self.assertEqual(seen, ["Hel", "Hello"])
        self.assertEqual(task["output"], "Hello")

    def test_a_final_answer_that_did_not_stream_is_added_once(self):
        _seen, task, page = self.chat(["Checking."], final="Tree is clean.")
        self.assertEqual(task["output"], "Checking.\n\nTree is clean.")
        self.assertEqual(page.count("Tree is clean."), 1)

    def test_a_failed_stream_keeps_the_part_that_arrived(self):
        _seen, task, _page = self.chat(["Half an ans"], fail=RuntimeError("stream broke"))
        self.assertEqual(task["status"], "error")
        self.assertTrue(task["output"].startswith("Half an ans"), task["output"])

    def test_a_reply_without_streaming_still_lands_in_the_task(self):
        _seen, task, _page = self.chat([], final="Whole.", stream=False)
        self.assertEqual(task["output"], "Whole.")


if __name__ == "__main__":
    unittest.main()
