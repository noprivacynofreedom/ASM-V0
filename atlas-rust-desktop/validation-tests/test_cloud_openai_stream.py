"""Live reasoning for OpenAI-compatible cloud providers (OpenRouter and friends), and live tool steps.

Every test uses a fake HTTP stream. No real API call, no key.
"""
import unittest
from unittest import mock

import test_cloud_anthropic_sampling as base  # noqa: F401  (puts the atlas folder on sys.path)

import cloud_llm
import live_hub


def _delta(**delta):
    return {"choices": [{"index": 0, "delta": delta}]}


STREAM = [
    _delta(role="assistant", reasoning="Check "),
    _delta(reasoning="the files. "),
    _delta(content="I will "),
    _delta(content="look."),
    _delta(tool_calls=[{"index": 0, "id": "call_1", "type": "function", "function": {"name": "git_", "arguments": ""}}]),
    _delta(tool_calls=[{"index": 0, "function": {"name": "status", "arguments": '{"a":'}}]),
    _delta(tool_calls=[{"index": 0, "function": {"arguments": "1}"}}]),
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
]
MODEL = next(m["id"] for m in cloud_llm.CLOUD_MODELS if m["provider"] == "openrouter")


class OpenAiStyleStream(unittest.TestCase):
    def chat(self, sse, post=None, **extra):
        answer, reasoning, order = [], [], []
        request = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], **extra}
        with mock.patch.object(cloud_llm, "enabled", return_value=True), \
             mock.patch.object(cloud_llm, "_entry_key", return_value="test-key"), \
             mock.patch.object(cloud_llm, "_resolve_keys", return_value=(["test-key"], "test")), \
             mock.patch.object(cloud_llm, "record_success"), mock.patch.object(cloud_llm, "record_failure"), \
             mock.patch.object(cloud_llm, "_post_sse", side_effect=sse), \
             mock.patch.object(cloud_llm, "_post", side_effect=post or AssertionError("one-piece call used")):
            completion, _machine = cloud_llm.chat_completion(
                request, on_delta=lambda p: (answer.append(p), order.append("a")),
                on_reasoning=lambda p: (reasoning.append(p), order.append("r")))
        return completion["choices"][0], answer, reasoning, order

    def test_reasoning_then_answer_arrive_piece_by_piece(self):
        sent = []

        def sse(url, headers, payload, timeout):
            sent.append(payload)
            yield from STREAM

        choice, answer, reasoning, order = self.chat(sse)
        self.assertTrue(sent[0]["stream"])
        self.assertEqual(reasoning, ["Check ", "the files. "])
        self.assertEqual(answer, ["I will ", "look."])
        self.assertEqual(order, ["r", "r", "a", "a"])
        self.assertEqual(choice["message"]["content"], "I will look.")
        self.assertEqual(choice["message"]["reasoning_content"], "Check the files. ")

    def test_tool_call_fragments_are_joined(self):
        choice, *_ = self.chat(lambda *a: iter(STREAM))
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"]["tool_calls"],
                         [{"id": "call_1", "type": "function", "function": {"name": "git_status", "arguments": '{"a":1}'}}])

    def test_reasoning_stays_hidden_when_thinking_is_off(self):
        _choice, answer, reasoning, _order = self.chat(lambda *a: iter(STREAM), chat_template_kwargs={"enable_thinking": False})
        self.assertEqual(reasoning, [])
        self.assertEqual(answer, ["I will ", "look."])

    def test_a_refused_stream_falls_back_to_one_piece_and_still_shows_reasoning(self):
        def sse(*_a):
            raise cloud_llm.CloudError("cloud model returned HTTP 400", 400)
            yield  # pragma: no cover

        reply = {"choices": [{"message": {"content": "Plain.", "reasoning": "Short thought."}}]}
        choice, _answer, reasoning, _order = self.chat(sse, post=lambda *a: reply)
        self.assertEqual(choice["message"]["content"], "Plain.")
        self.assertEqual(reasoning, ["Short thought."])

    def test_a_stream_that_breaks_after_text_is_not_asked_twice(self):
        def sse(*_a):
            yield STREAM[0]
            yield {"error": {"message": "upstream fell over", "code": 502}}

        with self.assertRaises(cloud_llm.CloudError):
            self.chat(sse)

    def test_a_stream_cut_off_before_its_end_is_an_error(self):
        for cut in (STREAM[:3], STREAM[:-1]):  # mid answer, and mid tool call
            with self.assertRaises(cloud_llm.CloudError):
                self.chat(lambda *a, cut=cut: iter(cut))

    def test_a_one_piece_body_on_the_stream_request_is_complete(self):
        body = {"choices": [{"message": {"content": "Whole."}}]}
        choice, answer, *_ = self.chat(lambda *a: iter([body]))
        self.assertEqual((choice["message"]["content"], answer), ("Whole.", ["Whole."]))


class FinalAnswerReachesThePage(unittest.TestCase):
    """The closing chunk carries no text, so a final answer that never streamed must be sent before it."""

    def unsent(self, streamed, content):
        import server
        return server._unsent_answer(streamed, {"choices": [{"message": {"content": content}}]})

    def test_a_later_round_that_did_not_stream_is_sent(self):
        self.assertEqual(self.unsent("Checking.", "Working tree clean."), "Working tree clean.")

    def test_streamed_text_is_never_sent_twice(self):
        self.assertEqual(self.unsent("Checking.Working tree clean.  ", "Working tree clean."), "")

    def test_a_short_answer_that_only_appears_earlier_is_still_sent(self):
        self.assertEqual(self.unsent("Done. Now checking.", "Done."), "Done.")

    def test_no_final_text_sends_nothing(self):
        self.assertEqual(self.unsent("Checking.", ""), "")

    def test_the_cloud_handler_uses_it(self):
        import inspect
        import server
        self.assertIn("_unsent_answer(", inspect.getsource(server.Handler._proxy_cloud_chat))


class Responder(unittest.TestCase):
    def test_the_task_keeps_who_really_answered(self):
        import server
        hub = live_hub.LiveHub()
        hub.start_task("chat_fallback", kind="chat", title="t", model="cloud:openai", route="cloud")
        with mock.patch.object(server.live_hub, "HUB", hub):
            server._finish_live_reply("chat_fallback", status="done", answer="ok", responder="Local Fallback (tasks)")
        self.assertEqual(hub.snapshot()["finished"][0]["responder"], "Local Fallback (tasks)")

    def test_the_cloud_handler_records_it_and_the_tab_shows_it(self):
        import inspect
        import server
        from pathlib import Path
        self.assertIn("responder=machine", inspect.getsource(server.Handler._proxy_cloud_chat))
        tabs = Path(__file__).resolve().parents[1] / "src" / "features" / "live-sidebar" / "LiveReplyTabs.tsx"
        self.assertIn("reply.responder", tabs.read_text(encoding="utf-8"))


class LiveSteps(unittest.TestCase):
    def test_tool_steps_reach_the_task_and_the_sidebar_stream(self):
        hub = live_hub.LiveHub()
        hub.start_task("chat_steps", kind="chat", title="t")
        rows = [{"tool": "git_status", "server": "atlas-commander", "status": "RUNNING", "duration_ms": None,
                 "args_preview": "path=.", "result_preview": "secret output"}]
        self.assertTrue(hub.set_steps("chat_steps", rows))
        snap = hub.finish_task("chat_steps")
        self.assertEqual(snap["steps"], [{"tool": "git_status", "server": "atlas-commander", "status": "RUNNING",
                                          "duration_ms": None, "args": "path=.", "error": ""}])
        events = [e for e in hub._events if e["type"] == "task.steps"]
        self.assertEqual(events[0]["data"]["id"], "chat_steps")
        self.assertNotIn("secret output", str(events))

    def test_both_tool_loops_report_steps(self):
        # Cloud chats have their own tool loop. Without this their Thinking tab shows no steps.
        import inspect
        import server
        for handler in (server.Handler._proxy_cloud_chat, server.Handler._proxy_mcp_tools):
            source = inspect.getsource(handler)
            self.assertIn("set_steps(", source, handler.__name__)
            self.assertIn("on_event=", source, handler.__name__)

    def test_unknown_task_is_ignored(self):
        self.assertFalse(live_hub.LiveHub().set_steps("nope", []))


if __name__ == "__main__":
    unittest.main()
