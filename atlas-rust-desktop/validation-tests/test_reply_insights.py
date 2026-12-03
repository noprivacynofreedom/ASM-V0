"""Live sidebar tabs Thinking / Why / Next time: backend facts, and the rule that raw reasoning is display only.

No real model and no real llama-swap: the streamed model call goes to a fake server on a free local port.
"""
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import live_hub
import mcp_chat
import reply_insights

SECRET = "SECRET-THOUGHT-7731"

FULL = """The answer is 4.

[[ATLAS_REASONING_SUMMARY]]
- Goal: add two numbers
- Approach: plain arithmetic
- Decisions: no tool needed
- Checks / evidence: 2 + 2 = 4
[[/ATLAS_REASONING_SUMMARY]]"""


class SummaryBlockTests(unittest.TestCase):
    def test_full_block(self):
        self.assertEqual(reply_insights.parse_summary_block(FULL), {
            "goal": "add two numbers", "approach": "plain arithmetic",
            "decisions": "no tool needed", "checks": "2 + 2 = 4",
        })

    def test_no_block(self):
        self.assertIsNone(reply_insights.parse_summary_block("Just an answer."))
        self.assertIsNone(reply_insights.parse_summary_block(None))

    def test_block_without_closing_tag(self):
        got = reply_insights.parse_summary_block("Answer\n[[ATLAS_REASONING_SUMMARY]]\n- Goal: find the file\n- Approach: se")
        self.assertEqual(got, {"goal": "find the file", "approach": "se"})

    def test_template_placeholders_are_not_facts(self):
        text = "x\n[[ATLAS_REASONING_SUMMARY]]\n- Goal: ...\n- Approach: ...\n[[/ATLAS_REASONING_SUMMARY]]"
        self.assertIsNone(reply_insights.parse_summary_block(text))

    def test_markdown_labels_and_wrapped_lines(self):
        text = ("[[ATLAS_REASONING_SUMMARY]]\n* **Goal:** fix the test\n- **Decisions**: keep the API\n"
                "  and add a guard\n[[/ATLAS_REASONING_SUMMARY]]")
        self.assertEqual(reply_insights.parse_summary_block(text),
                         {"goal": "fix the test", "decisions": "keep the API\nand add a guard"})

    def test_long_field_is_cut(self):
        text = "[[ATLAS_REASONING_SUMMARY]]\n- Goal: " + "g" * 5000 + "\n[[/ATLAS_REASONING_SUMMARY]]"
        self.assertEqual(len(reply_insights.parse_summary_block(text)["goal"]), reply_insights.MAX_FIELD_CHARS)

    def test_visible_answer_drops_the_block(self):
        self.assertEqual(reply_insights.visible_answer(FULL), "The answer is 4.")
        self.assertEqual(reply_insights.visible_answer("[[ATLAS_REASONING_SUMMARY]]\n- Goal: x"), "")


class BuildTests(unittest.TestCase):
    def test_clean_reply(self):
        why, next_time = reply_insights.build(FULL)
        self.assertEqual(why, {"goal": "add two numbers", "approach": "plain arithmetic", "decisions": "no tool needed"})
        self.assertEqual(next_time, {"checks": "2 + 2 = 4"})

    def test_plain_reply_has_nothing_to_show(self):
        self.assertEqual(reply_insights.build("Hello."), (None, None))

    def test_failures_are_listed_once(self):
        events = [
            {"status": "COMPLETED", "server": "fs", "tool": "read"},
            {"status": "FAILED", "server": "fs", "tool": "write", "error": "disk full"},
            {"status": "FAILED", "server": "fs", "tool": "write", "error": "disk full"},
            {"status": "DENIED", "server": "web", "tool": "search", "error": "denied"},
            {"status": "FAILED", "server": "fs", "tool": "read", "duplicate_suppressed": True, "error": "Duplicate"},
        ]
        _why, next_time = reply_insights.build("Done.", events=events)
        self.assertEqual(next_time["failures"], [
            "fs/write failed: disk full",
            "web/search was not approved, so it did not run.",
            "Repeated the same call to fs/read. Atlas stopped the repeat.",
        ])

    def test_stop_error_empty_and_cut(self):
        self.assertEqual(reply_insights.build("partial", stopped=True)[1]["failures"],
                         ["The reply was stopped before it ended."])
        self.assertIn("RuntimeError: boom", reply_insights.build("", error="RuntimeError: boom")[1]["failures"][0])
        self.assertEqual(reply_insights.build("")[1]["failures"], ["The model gave no answer text."])
        self.assertEqual(reply_insights.build("Half an ans", finish_reason="length")[1]["failures"],
                         ["The answer was cut at the token limit."])

    def test_failure_list_is_bounded(self):
        events = [{"status": "FAILED", "tool": f"t{i}", "error": "x" * 5000} for i in range(40)]
        failures = reply_insights.build("ok", events=events)[1]["failures"]
        self.assertEqual(len(failures), reply_insights.MAX_FAILURES)
        self.assertLessEqual(max(len(f) for f in failures), reply_insights.MAX_FAILURE_CHARS)

    def test_unknown_answer_skips_answer_facts_but_keeps_known_ones(self):
        # answer_known False: the answer text could not be read (JSON body over the cap).
        # The false "no answer text" fact is skipped, and no Why is derived.
        self.assertEqual(reply_insights.build("", answer_known=False), (None, None))
        # A read failure after the overflow is a known fact: it must still reach Next time.
        why, next_time = reply_insights.build("", error="TimeoutError: read timed out", answer_known=False)
        self.assertIsNone(why)
        self.assertEqual(len(next_time["failures"]), 1)
        self.assertIn("TimeoutError: read timed out", next_time["failures"][0])
        # An explicit Stop after the overflow is also a known fact.
        stop_failures = reply_insights.build("", stopped=True, answer_known=False)[1]["failures"]
        self.assertEqual(stop_failures, ["The reply was stopped before it ended."])


def _sse(obj):
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


class SseDeltaReaderTests(unittest.TestCase):
    def test_reads_both_reasoning_field_names(self):
        self.assertEqual(reply_insights.reasoning_piece({"reasoning_content": "a"}), "a")
        self.assertEqual(reply_insights.reasoning_piece({"reasoning": "b"}), "b")
        self.assertEqual(reply_insights.reasoning_piece({"content": "c"}), "")
        self.assertEqual(reply_insights.reasoning_piece(None), "")

    def test_line_split_across_chunks(self):
        raw = (_sse({"choices": [{"delta": {"reasoning_content": "think "}}]})
               + _sse({"choices": [{"delta": {"content": "Hel"}}]})
               + _sse({"choices": [{"delta": {"content": "lo"}, "finish_reason": "stop"}]})
               + b"data: [DONE]\n\n")
        for cut in range(1, len(raw)):
            reader = reply_insights.SseDeltaReader()
            a1, r1 = reader.feed(raw[:cut])
            a2, r2 = reader.feed(raw[cut:])
            self.assertEqual((a1 + a2, r1 + r2), ("Hello", "think "), cut)
            self.assertEqual((reader.answer_tail, reader.finish_reason), ("Hello", "stop"), cut)

    def test_bad_lines_are_skipped(self):
        reader = reply_insights.SseDeltaReader()
        self.assertEqual(reader.feed(b": keepalive\n\ndata: {broken\n\ndata: [1,2]\n\n"), ("", ""))

    def test_error_frame_inside_a_200_stream(self):
        reader = reply_insights.SseDeltaReader()
        reader.feed(_sse({"choices": [{"delta": {"content": "Half"}}]}))
        reader.feed(_sse({"error": {"message": "generation   failed"}}))
        self.assertEqual(reader.finish(), ("Half", "", "generation failed"))
        other = reply_insights.SseDeltaReader()
        other.feed(_sse({"atlas_error": "model server is not running"}))
        self.assertEqual(other.finish()[2], "model server is not running")

    def test_json_completion_of_a_non_stream_request(self):
        body = json.dumps({"choices": [{"message": {"role": "assistant", "content": FULL}, "finish_reason": "stop"}]}).encode()
        reader = reply_insights.SseDeltaReader()
        self.assertEqual(reader.feed(body[:40]), ("", ""))
        self.assertEqual(reader.feed(body[40:]), ("", ""))
        answer, finish, error = reader.finish()
        self.assertEqual((answer, finish, error), (FULL, "stop", ""))
        self.assertEqual(reply_insights.build(answer)[0]["goal"], "add two numbers")

    def test_large_json_completion_split_across_feeds(self):
        answer = "x" * (2 * 1024 * 1024) + " the end"
        body = json.dumps({"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}).encode()
        reader = reply_insights.SseDeltaReader()
        for start in range(0, len(body), 8192):
            reader.feed(body[start:start + 8192])
        text, finish, error = reader.finish()
        self.assertTrue(text.endswith(" the end"))
        self.assertEqual((finish, error, reader.unread), ("stop", "", False))

    def test_json_body_over_the_cap_is_unread_not_empty(self):
        reader = reply_insights.SseDeltaReader()
        with mock.patch.object(reply_insights, "_MAX_JSON_BODY", 100):
            reader.feed(b'{"choices":[{"message":{"content":"' + b"y" * 200)
            reader.feed(b'"}}]}')
        self.assertEqual(reader.finish()[0], "")
        self.assertTrue(reader.unread)

    def test_json_error_body(self):
        reader = reply_insights.SseDeltaReader()
        reader.feed(b'{"error": {"message": "bad request"}}')
        self.assertEqual(reader.finish(), ("", "", "bad request"))


class HubTests(unittest.TestCase):
    def setUp(self):
        self.hub = live_hub.LiveHub()
        self.hub.start_task("chat_a", kind="chat", title="t", conversation_id="c1")

    def test_reasoning_is_a_separate_event_and_field(self):
        self.assertTrue(self.hub.append_reasoning("chat_a", "first "))
        self.assertTrue(self.hub.append_reasoning("chat_a", "second"))
        task = self.hub.get_task("chat_a")
        self.assertEqual((task["reasoning"], task["output"]), ("first second", ""))
        types = [ev["type"] for ev in self.hub._events]
        self.assertEqual(types.count("task.reasoning"), 2)
        self.assertNotIn("task.chunk", types)

    def test_unknown_task_and_empty_text(self):
        self.assertFalse(self.hub.append_reasoning("chat_missing", "x"))
        self.assertFalse(self.hub.append_reasoning("chat_a", ""))

    def test_reasoning_is_bounded(self):
        self.hub.append_reasoning("chat_a", "x" * (live_hub.MAX_REASONING_CHARS * 2))
        self.assertLessEqual(len(self.hub.get_task("chat_a")["reasoning"]), live_hub.MAX_REASONING_CHARS)

    def test_finish_attaches_facts_and_clear_wipes_reasoning(self):
        self.hub.append_reasoning("chat_a", SECRET)
        self.hub.finish_task("chat_a", status="done", why={"goal": "g", "junk": "no", "approach": 5},
                             next_time={"checks": "c", "failures": ["f1", "", 7, "f2"]})
        task = self.hub.get_task("chat_a")
        self.assertEqual(task["why"], {"goal": "g"})
        self.assertEqual(task["next_time"], {"checks": "c", "failures": ["f1", "f2"]})
        self.assertEqual(task["reasoning"], SECRET)
        self.hub.clear_finished()
        self.assertEqual(self.hub.get_task("chat_a")["reasoning"], "")

    def test_a_long_piece_is_sent_whole_in_slices(self):
        text = "".join(chr(65 + i % 26) for i in range(40000))
        self.hub.append_reasoning("chat_a", text)
        chunks = [ev["data"]["chunk"] for ev in self.hub._events if ev["type"] == "task.reasoning"]
        self.assertEqual(len(chunks), 3)
        self.assertEqual("".join(chunks), text)

    def test_clear_removes_reasoning_from_the_replay_log(self):
        self.hub.start_task("chat_b", kind="chat", title="still running")
        self.hub.append_reasoning("chat_a", SECRET)
        self.hub.append_reasoning("chat_b", "KEEP-THIS")
        self.hub.finish_task("chat_a", status="done")
        self.assertIn(SECRET, json.dumps(list(self.hub._events)))
        self.hub.clear_finished()
        replay = json.dumps(list(self.hub._events))
        self.assertNotIn(SECRET, replay)
        self.assertIn("KEEP-THIS", replay)  # a running reply keeps its reasoning
        self.assertIn("tasks.cleared", replay)
        stream = self.hub.subscribe(after=0)
        seen = []
        for ev in stream:
            seen.append(ev)
            if ev["type"] == "tasks.cleared":
                break
        stream.close()
        self.assertNotIn(SECRET, json.dumps(seen))

    def test_finish_without_facts_keeps_none(self):
        self.hub.finish_task("chat_a", status="done", why={}, next_time=None)
        task = self.hub.get_task("chat_a")
        self.assertIsNone(task["why"])
        self.assertIsNone(task["next_time"])


class _FakeModel(BaseHTTPRequestHandler):
    """Round 1: reasoning + a tool call. Round 2: reasoning + the answer. Records every request body."""
    bodies: list = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
        type(self).bodies.append(body)
        if len(type(self).bodies) == 1:
            frames = [
                {"choices": [{"delta": {"reasoning_content": SECRET + " round one. "}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                        "function": {"name": "demo-srv__run_probe",
                                                                     "arguments": "{\"cmd\":\"ls\"}"}}]}}]},
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            ]
        else:
            frames = [
                {"choices": [{"delta": {"reasoning": SECRET + " round two."}}]},
                {"choices": [{"delta": {"content": "All "}}]},
                {"choices": [{"delta": {"content": "done."}, "finish_reason": "stop"}]},
            ]
        payload = b"".join(_sse(f) for f in frames) + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class _Monitor:
    def status(self):
        return {"servers": [{"name": "demo-srv", "state": "online", "tools": [{
            "name": "run_probe", "description": "Run a probe",
            "inputSchema": {"type": "object", "properties": {"cmd": {"type": "string"}}},
        }]}]}

    def call_tool(self, server, tool, arguments, timeout=60):
        return {"status": "COMPLETED", "duration_ms": 1.0, "result": {"stdout": "ok"}}


class ReasoningNeverLeavesTheHubTests(unittest.TestCase):
    def setUp(self):
        _FakeModel.bodies = []
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeModel)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def test_reasoning_reaches_the_callback_but_not_the_next_request_or_the_reply(self):
        seen, answer = [], []
        with mock.patch.dict(mcp_chat.TOOL_TIERS, {"run_probe": "read"}), \
                mock.patch.object(mcp_chat, "_is_loaded", return_value=True):
            completion, events = mcp_chat.run_tool_loop(
                request={"model": "m", "messages": [{"role": "user", "content": "check"}]},
                monitor=_Monitor(), record=lambda ev: ev,
                host="127.0.0.1", port=self.srv.server_address[1], max_rounds=3,
                on_delta=answer.append, on_reasoning=seen.append,
            )
        self.assertEqual("".join(seen), SECRET + " round one. " + SECRET + " round two.")
        self.assertEqual("".join(answer), "All done.")
        self.assertEqual(len(_FakeModel.bodies), 2)
        self.assertNotIn(SECRET, _FakeModel.bodies[1])           # the next request holds no reasoning
        self.assertNotIn("reasoning", _FakeModel.bodies[1])
        self.assertNotIn(SECRET, json.dumps(completion))          # nor does what the page saves
        self.assertNotIn(SECRET, json.dumps(events, default=str))
        self.assertIsNone(getattr(mcp_chat._ACTIVE, "on_reasoning", None))  # no leak into the next reply

    def test_a_failing_callback_does_not_break_the_reply(self):
        def boom(_piece):
            raise ValueError("sidebar gone")

        with mock.patch.dict(mcp_chat.TOOL_TIERS, {"run_probe": "read"}), \
                mock.patch.object(mcp_chat, "_is_loaded", return_value=True):
            completion, _events = mcp_chat.run_tool_loop(
                request={"model": "m", "messages": [{"role": "user", "content": "check"}]},
                monitor=_Monitor(), record=lambda ev: ev,
                host="127.0.0.1", port=self.srv.server_address[1], max_rounds=3,
                on_delta=lambda _p: None, on_reasoning=boom,
            )
        self.assertEqual(completion["choices"][0]["message"]["content"], "All done.")


class SidebarContractTests(unittest.TestCase):
    """The React sidebar is not run here. These lines keep its wiring to the backend from drifting."""
    SIDEBAR = Path(__file__).resolve().parents[1] / "src" / "features" / "live-sidebar"

    def test_sidebar_has_the_three_tabs_and_the_reasoning_event(self):
        rail = (self.SIDEBAR / "LiveSidebar.tsx").read_text(encoding="utf-8")
        for needle in ("'task.reasoning'", "label: 'Thinking'", "label: 'Why'", "label: 'Next time'",
                       "tasks={visibleTasks}"):
            self.assertIn(needle, rail)
        types = (self.SIDEBAR / "types.ts").read_text(encoding="utf-8")
        for field in ("reasoning?:", "why?:", "next_time?:"):
            self.assertIn(field, types)

    def test_reply_panel_scrolls_inside_itself(self):
        css = (self.SIDEBAR / "live-sidebar.css").read_text(encoding="utf-8")
        block = css.split(".ls-reply {", 1)[1].split("}", 1)[0]
        self.assertIn("min-height: 0", block)
        self.assertIn("overflow: hidden", block)


if __name__ == "__main__":
    unittest.main()
