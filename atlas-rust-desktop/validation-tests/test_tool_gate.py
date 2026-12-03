"""Plan A1: a plainly conversational chat must skip the MCP tool loop and its tool schemas.

Unit tests for tool_gate.py in both directions, plus HTTP tests through the real server.Handler
against a fake llama-swap, with a fake MCP monitor that reports one online server.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src-tauri", "resources", "atlas"))
_DATA = tempfile.TemporaryDirectory(prefix="atlas-tool-gate-test-")
os.environ.setdefault("ATLAS_DATA_DIR", _DATA.name)  # never touch real chats, memory or library
os.environ.setdefault("ATLAS_OBSERVABILITY_DB", os.path.join(_DATA.name, "observability.sqlite3"))

import fake_llama_swap  # noqa: E402
import server  # noqa: E402
import tool_gate  # noqa: E402

TOOLS = ("filesystem", "read_file", "write_file", "web_search", "list_directory")
STATUS = {"online": 1, "configured": 1,
          "servers": [{"name": "filesystem", "online": True,
                       "tools": [{"name": "read_file"}, {"name": "write_file"}, {"name": "list_directory"}]},
                      {"name": "web", "online": True, "tools": [{"name": "web_search"}]}]}


def ask(text, tool_names=TOOLS, **extra):
    request = {"model": "assist", "messages": [{"role": "user", "content": text}]}
    request.update(extra)
    return tool_gate.decide(request, tool_names)


class PlainChat(unittest.TestCase):
    """Tools OFF: these turns are plainly conversational."""

    def test_general_questions_skip_tools(self):
        for text in ("hi", "hey there", "thanks, that helps", "how do CPUs and GPUs interface with AI?",
                     "explain recursion to a ten year old", "why is the sky blue?",
                     "What is the difference between TCP and UDP?", "Tell me a story about rain",
                     "and then?", "yes", "please continue", "What does the word 'ablation' mean?"):
            needs, reason = ask(text)
            self.assertFalse(needs, f"{text!r} should not need tools (reason {reason})")
            self.assertEqual(reason, "plain_chat")

    def test_plain_chat_with_system_prompt_and_assistant_turns(self):
        request = {"messages": [{"role": "system", "content": "You are Atlas. You can use tools."},
                                {"role": "user", "content": "who wrote Dune?"},
                                {"role": "assistant", "content": "Frank Herbert."},
                                {"role": "user", "content": "and the sequel?"}]}
        self.assertEqual(tool_gate.decide(request, TOOLS), (False, "plain_chat"))

    def test_text_parts_are_read(self):
        request = {"messages": [{"role": "user", "content": [{"type": "text", "text": "tell me a joke"}]}]}
        self.assertEqual(tool_gate.decide(request, TOOLS), (False, "plain_chat"))


class ToolsNeeded(unittest.TestCase):
    """Tools ON: the gate must keep tools for anything that may act on the machine or the web."""

    def test_each_kind_of_request_keeps_tools(self):
        cases = {
            "read server.py": "file_name",
            "what is in the docs folder?": "action_word",
            "search the web for news": "action_word",
            "run the unit tests": "action_word",
            "fix the bug in mcp_chat": "path_or_identifier",
            "summarise https://example.com for me": "url",
            r"open C:\Users\Example\notes": "path_or_identifier",
            "look at src/server.py": "file_name",
            "Summarise assets/report": "path_or_identifier",   # one separator, no extension
            "docs/plan vs docs/old": "path_or_identifier",
            "what is the weather in Wellington?": "action_word",
            "`print(1)`": "code",
            "/models": "command",
            "use list_directory on my home": "path_or_identifier",
        }
        for text, expected in cases.items():
            needs, reason = ask(text)
            self.assertTrue(needs, f"{text!r} must keep tools")
            self.assertEqual(reason, expected, text)

    def test_explicit_tool_or_server_name_keeps_tools(self):
        # "filesystem" and "web search" are not in the word list: they match a live tool name.
        self.assertEqual(ask("ask filesystem what it can do")[1], "tool_name")
        self.assertEqual(ask("what can qdrant do?", tool_names=("qdrant",))[1], "tool_name")
        self.assertEqual(ask("ask filesystem what it can do", tool_names=())[0], False)

    def test_known_false_positives_of_the_word_list(self):
        # The gate is conservative on purpose: these need no tools, but they keep tools on.
        # A false "on" costs prompt tokens. A false "off" breaks the request.
        for text in ("Write a short poem about rain", "what is the current year?", "how do I start a business?"):
            self.assertTrue(ask(text)[0], text)

    def test_long_message_and_image_keep_tools(self):
        self.assertEqual(ask("why? " * 200)[1], "long_message")
        self.assertEqual(ask("")[1], "empty")
        request = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]}
        self.assertEqual(tool_gate.decide(request, TOOLS), (True, "not_plain_text"))

    def test_a_chat_that_already_used_tools_keeps_them(self):
        # The tool list stays fixed inside a chat, so the llama.cpp prompt cache is not thrown away.
        used = {"messages": [{"role": "user", "content": "read server.py"},
                             {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
                             {"role": "tool", "tool_call_id": "1", "content": "..."},
                             {"role": "assistant", "content": "Done."},
                             {"role": "user", "content": "thanks"}]}
        self.assertEqual(tool_gate.decide(used, TOOLS), (True, "chat_used_tools"))
        earlier = {"messages": [{"role": "user", "content": "read server.py"},
                                {"role": "assistant", "content": "Done."},
                                {"role": "user", "content": "nice, thank you"}]}
        self.assertEqual(tool_gate.decide(earlier, TOOLS), (True, "earlier_turn_used_tools"))

    def test_caller_can_force_tools_on(self):
        self.assertEqual(ask("hi", atlas_mcp_tools=True)[1], "forced_on")
        self.assertEqual(ask("hi", tools=[{"type": "function"}])[1], "request_has_tools")
        self.assertEqual(ask("hi", tool_choice="required")[1], "request_has_tools")
        self.assertEqual(ask("hi", tool_choice="auto"), (False, "plain_chat"))

    def test_bad_input_keeps_tools(self):
        self.assertEqual(tool_gate.decide(None, TOOLS)[1], "bad_request")
        self.assertEqual(tool_gate.decide({}, TOOLS)[1], "no_messages")
        self.assertEqual(tool_gate.decide({"messages": ["x"]}, TOOLS)[1], "bad_message")
        self.assertEqual(tool_gate.decide({"messages": [{"role": "system", "content": "x"}]}, TOOLS)[1],
                         "no_user_message")

    def test_gate_can_be_switched_off(self):
        plain = {"messages": [{"role": "user", "content": "hi"}]}
        self.assertEqual(tool_gate.decide(plain, TOOLS, {"mcp_plain_chat_gate": False})[1], "gate_off")
        self.assertEqual(tool_gate.decide(plain, TOOLS, {"mcp_plain_chat_gate": True}), (False, "plain_chat"))
        os.environ["ATLAS_TOOL_GATE"] = "off"
        try:
            self.assertEqual(tool_gate.decide(plain, TOOLS)[1], "gate_off")
        finally:
            os.environ.pop("ATLAS_TOOL_GATE", None)

    def test_names_from_status(self):
        self.assertEqual(tool_gate.names_from_status(STATUS),
                         ["filesystem", "read_file", "write_file", "list_directory", "web", "web_search"])
        self.assertEqual(tool_gate.names_from_status({}), [])
        self.assertEqual(tool_gate.names_from_status(None), [])


class FakeMonitor:
    """Stands in for server._MCP: one online server with three tools."""

    def status(self):
        return dict(STATUS)

    def ensure_online(self, _timeout=0.0):
        return dict(STATUS)


class Http(unittest.TestCase):
    """Real server.Handler -> fake llama-swap, with MCP reported as online."""

    @classmethod
    def setUpClass(cls):
        cls.fake = fake_llama_swap.serve(0, 8192)
        cls.fake_port = cls.fake.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()
        cls.fake.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (server.UPSTREAM_PORT, server.DATA_DIR, server._MCP, dict(server.SETTINGS),
                      server.Handler._proxy_mcp_tools)
        server.UPSTREAM_PORT = self.fake_port
        server.DATA_DIR = self.tmp.name
        server._MCP = FakeMonitor()
        server.SETTINGS["embedding_model"] = ""
        server.SETTINGS["mcp_auto_tools"] = True     # the tool loop is allowed; only the gate may stop it
        self.loop_calls = []
        test = self

        def record(handler_self, body, sources, atlas_context):
            test.loop_calls.append(json.loads(body))
            return False                             # fall through to the plain upstream chat

        server.Handler._proxy_mcp_tools = record
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        (server.UPSTREAM_PORT, server.DATA_DIR, server._MCP, settings,
         server.Handler._proxy_mcp_tools) = self.saved
        server.SETTINGS.clear()
        server.SETTINGS.update(settings)
        self.tmp.cleanup()

    def chat(self, text):
        body = {"model": "assist", "stream": True, "messages": [{"role": "user", "content": text}],
                "_atlas_context": {"conversation_id": "t1", "bot_id": "b"}}
        data = json.dumps(body).encode()
        req = urllib.request.Request(self.base + "/v1/chat/completions", data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def last_upstream(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.fake_port}/_last", timeout=5) as r:
            return json.loads(r.read())["chat"]

    def test_plain_chat_never_enters_the_tool_loop(self):
        code, raw = self.chat("why is the sky blue?")
        self.assertEqual(code, 200, raw)
        self.assertEqual(self.loop_calls, [])            # tool loop skipped
        self.assertNotIn("tools", self.last_upstream())   # no tool schemas in the prompt

    def test_a_file_request_still_enters_the_tool_loop(self):
        code, raw = self.chat("read server.py and tell me what it does")
        self.assertEqual(code, 200, raw)
        self.assertEqual(len(self.loop_calls), 1)
        self.assertEqual(self.loop_calls[0]["messages"][-1]["role"], "user")

    def test_gate_errors_keep_tools_on(self):
        saved = tool_gate.needs_tools
        tool_gate.needs_tools = lambda *a, **k: 1 / 0
        try:
            self.assertTrue(server._chat_needs_tools({"messages": []}, STATUS))
        finally:
            tool_gate.needs_tools = saved


if __name__ == "__main__":
    unittest.main()
