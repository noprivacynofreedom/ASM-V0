"""Chat WORK block: raw reasoning reaches the page for display only, tool rows get a plain title.

No live service: the upstream model is a fake HTTP connection, the MCP server is a fake monitor.
"""
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
ATLAS_DIR = TESTS_DIR.parent / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import mcp_chat


def _sse(*frames):
    return ("".join("data: " + json.dumps(f) + "\n\n" for f in frames) + "data: [DONE]\n\n").encode("utf-8")


class _FakeResp:
    def __init__(self, data):
        self._data, self._pos, self.status = data, 0, 200

    def getheader(self, name, default=None):
        return "text/event-stream; charset=utf-8" if str(name).lower() == "content-type" else default

    def read1(self, n):
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def read(self, n=-1):
        chunk = self._data[self._pos:]
        self._pos = len(self._data)
        return chunk


def _conn_factory(bodies, sent):
    """One fake upstream connection per model round: records the request, replays the next SSE body."""
    class FakeConn:
        def __init__(self, host, port, timeout=None):
            pass

        def request(self, method, path, body=None, headers=None):
            sent.append(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body))

        def getresponse(self):
            return _FakeResp(bodies.pop(0))

        def close(self):
            pass
    return FakeConn


class _Monitor:
    def status(self):
        return {"servers": [{
            "name": "docs", "state": "online",
            "tools": [{
                "name": "list_docs",
                "description": "List llama-swap documentation. Returns every doc id with its title.",
                "inputSchema": {"type": "object", "properties": {}},
            }],
        }]}

    def call_tool(self, server, tool, arguments, timeout=60):
        return {"status": "COMPLETED", "duration_ms": 4.0, "result": {"content": [{"type": "text", "text": "configuration.md"}]}}


def _delta(**delta):
    return {"choices": [{"index": 0, "delta": delta}]}


class ReasoningForwardTests(unittest.TestCase):
    def test_tool_loop_forwards_reasoning_in_order_and_keeps_it_out_of_the_reply(self):
        round1 = _sse(
            _delta(reasoning_content="Plan: "),
            _delta(reasoning_content="list the docs."),
            _delta(tool_calls=[{"index": 0, "id": "call_docs_1", "type": "function",
                                "function": {"name": "docs__list_docs", "arguments": "{}"}}]),
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        )
        round2 = _sse(
            _delta(reasoning="Now answer."),  # some servers name the field "reasoning"
            _delta(content="Done"),
            _delta(content="!"),
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11}},
        )
        reasoning, content, snapshots, sent = [], [], [], []
        with mock.patch.object(mcp_chat.http.client, "HTTPConnection", _conn_factory([round1, round2], sent)), \
                mock.patch.object(mcp_chat, "_is_loaded", return_value=True), \
                mock.patch.dict(mcp_chat.TOOL_TIERS, {"list_docs": "read"}):
            completion, events = mcp_chat.run_tool_loop(
                request={"model": "assist", "messages": [{"role": "user", "content": "what can it do"}]},
                monitor=_Monitor(), record=lambda ev: ev, host="127.0.0.1", port=1, max_rounds=3,
                on_event=lambda summary: snapshots.append([dict(ev) for ev in summary]),
                on_delta=content.append, on_reasoning=reasoning.append,
            )

        self.assertEqual(reasoning, ["Plan: ", "list the docs.", "Now answer."])
        self.assertEqual("".join(content), "Done!")
        self.assertEqual(completion["choices"][0]["message"]["content"], "Done!")
        self.assertNotIn("Plan:", json.dumps(completion), "reasoning must not be part of the completion")
        self.assertEqual(len(sent), 2, "two model rounds expected")
        self.assertNotIn("Plan:", sent[1], "reasoning must not be sent back to the model")
        self.assertEqual(len(events), 1)
        # The row title comes from the tool description, live and in the final list.
        self.assertTrue(snapshots, "no live tool update was sent")
        self.assertEqual(snapshots[0][0]["title"], "List llama-swap documentation")
        self.assertEqual(completion["atlas_tool_events"][0]["title"], "List llama-swap documentation")
        self.assertEqual(completion["atlas_tool_events"][0]["tool"], "list_docs")
        # Nothing of this request stays on the thread.
        self.assertIsNone(getattr(mcp_chat._ACTIVE, "on_reasoning", None))
        self.assertIsNone(getattr(mcp_chat._ACTIVE, "titles", None))

    def test_a_failing_reasoning_callback_never_breaks_the_reply(self):
        def boom(_piece):
            raise RuntimeError("display side broke")

        body = _sse(_delta(reasoning_content="think"), _delta(content="ok"),
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        mcp_chat._ACTIVE.on_reasoning = boom
        try:
            with mock.patch.object(mcp_chat.http.client, "HTTPConnection", _conn_factory([body], [])):
                completion = mcp_chat._stream_completion("h", 1, {"model": "m", "messages": []}, on_delta=lambda _p: None)
        finally:
            mcp_chat._ACTIVE.on_reasoning = None
        self.assertEqual(completion["choices"][0]["message"]["content"], "ok")

    def test_no_callback_means_no_forwarding(self):
        mcp_chat._ACTIVE.on_reasoning = None
        mcp_chat._forward_reasoning({"reasoning_content": "x"})  # must not raise


class ToolTitleTests(unittest.TestCase):
    def test_title_sources_in_order(self):
        self.assertEqual(mcp_chat._tool_title({"title": "  List   docs ", "description": "Other."}), "List docs")
        self.assertEqual(mcp_chat._tool_title({"annotations": {"title": "Get config"}}), "Get config")
        self.assertEqual(mcp_chat._tool_title({"description": "Search the docs. Returns matches."}), "Search the docs")
        self.assertEqual(mcp_chat._tool_title({"description": "Run a probe command"}), "Run a probe command")

    def test_long_or_missing_description_gives_no_title(self):
        self.assertEqual(mcp_chat._tool_title({"description": "word " * 40}), "")
        self.assertEqual(mcp_chat._tool_title({}), "")

    def test_summary_rows_without_a_title_map_stay_as_before(self):
        mcp_chat._ACTIVE.titles = None
        row = mcp_chat.summarize_tool_events([{"server": "docs", "tool": "list_docs", "status": "COMPLETED"}])[0]
        self.assertNotIn("title", row)
        titled = mcp_chat.summarize_tool_events(
            [{"server": "docs", "tool": "list_docs", "status": "COMPLETED"}], {("docs", "list_docs"): "List docs"})[0]
        self.assertEqual(titled["title"], "List docs")

    def test_has_live_tools_leaves_no_titles_on_the_thread(self):
        self.assertTrue(mcp_chat.has_live_tools(_Monitor()))
        self.assertIsNone(getattr(mcp_chat._ACTIVE, "titles", None))


class WorkBlockPageTests(unittest.TestCase):
    def test_server_sends_reasoning_to_the_page_as_display_only_chunks(self):
        src = (ATLAS_DIR / "server.py").read_text(encoding="utf-8")
        self.assertIn("on_reasoning=on_reasoning_delta", src)
        self.assertIn('{"delta": {"reasoning_content": data}', src.replace('"index": 0, ', ""))

    def test_index_html_has_the_work_block(self):
        html = (ATLAS_DIR / "index.html").read_text(encoding="utf-8")
        for needle in (
            "function workTracker(",
            "function ahWorkRowsHtml(",
            "function ahReasoningRowHtml(",
            "function ahSetCardHtml(",
            "work.reason(rd)",
            "work.tools(toolEvents)",
            ".ah-indent.reason{",
            ".ah-card,.ah-card *{border-radius:0!important}",
            '<span class="ah-title">WORK</span>',
        ):
            self.assertIn(needle, html, f"missing work block piece in index.html: {needle}")
        # Requests are built from role + content only, so saved reasoning never goes back to a model.
        self.assertNotIn("workSteps: m.workSteps", html)

    def test_work_block_js_contract(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        proc = subprocess.run([node, str(TESTS_DIR / "test_work_block.js")], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"test_work_block.js failed:\n{proc.stdout}\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
