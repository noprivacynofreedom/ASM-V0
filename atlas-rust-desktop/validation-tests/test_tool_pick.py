"""Tool pick: a chat request sends a small core tool list and adds a tool group when the chat needs it.

The fixture holds the real tool lists of the built-in MCP servers (62 tools, captured 2026-11-29).
The size test prints the tool list size before and after for the same request.
"""
import json
import os
import unittest
from unittest.mock import patch

import mcp_chat

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "chat_tool_list.json")
CORE = {"atlas-commander__" + name for name in (
    "list_workspace_files", "read_workspace_file", "write_file", "patch_file", "web_search", "git_status", "git_diff")}


class FixtureMonitor:
    """The 7 built-in MCP servers with their real tool lists. call_tool records and returns a fixed result."""

    def __init__(self):
        with open(FIXTURE, encoding="utf-8") as handle:
            self.servers = json.load(handle)["servers"]
        self.calls = []

    def status(self):
        return {"servers": self.servers}

    def call_tool(self, server, tool, args, timeout=30):
        self.calls.append((server, tool))
        return {"server": server, "tool": tool, "status": "EXECUTED_UNVERIFIED", "verification": "not_performed",
                "result": {"content": [{"type": "text", "text": "ok"}]}}


def names(tools):
    return [item["function"]["name"] for item in tools]


def user(text):
    return [{"role": "system", "content": "You are a helpful bot."}, {"role": "user", "content": text}]


def tool_call(name, arguments="{}", call_id="call-1"):
    return {"id": "1", "model": "test", "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}]},
        "finish_reason": "tool_calls"}]}


def answer(text="Done."):
    return {"id": "2", "model": "test", "choices": [{"message": {"role": "assistant", "content": text},
                                                    "finish_reason": "stop"}]}


class PickToolsTests(unittest.TestCase):
    def setUp(self):
        self.full, self.lookup = mcp_chat._tool_definitions(FixtureMonitor())

    def pick(self, text, modes=None, used=None):
        return mcp_chat.pick_tools(list(self.full), dict(self.lookup), user(text), modes, used)

    def test_size_before_and_after_for_the_same_request(self):
        before = mcp_chat.tools_chars(self.full)
        sent, deferred, _ = self.pick("hello")
        after_list = sent + [mcp_chat._load_tool_definition(deferred)]
        after = mcp_chat.tools_chars(after_list)
        sent_gh, deferred_gh, _ = self.pick("list the open pull requests on github")
        after_gh = mcp_chat.tools_chars(sent_gh + [mcp_chat._load_tool_definition(deferred_gh)])
        print(f"\n[tool pick] before: {len(self.full)} tools, {before} chars, about {before // 4} tokens"
              f"\n[tool pick] after, plain message: {len(after_list)} tools, {after} chars, about {after // 4} tokens"
              f" ({100 * (before - after) // before} % less)"
              f"\n[tool pick] after, github message: {len(sent_gh) + 1} tools, {after_gh} chars,"
              f" about {after_gh // 4} tokens ({100 * (before - after_gh) // before} % less)")
        self.assertEqual(len(self.full), 62)
        self.assertGreater(before, 28000)
        self.assertEqual(set(names(sent)), CORE)
        self.assertLess(after, 6500)
        self.assertLess(after_gh, 11000)

    def test_sent_tools_are_unchanged_definitions(self):
        sent, _, _ = self.pick("open the pull request on github and take a screenshot of the web page")
        by_name = {item["function"]["name"]: item for item in self.full}
        self.assertGreater(len(sent), len(CORE))
        for item in sent:
            self.assertEqual(item, by_name[item["function"]["name"]])
        order = names(self.full)
        self.assertEqual(names(sent), [name for name in order if name in set(names(sent))])

    def test_message_words_switch_a_group_on(self):
        cases = {
            "what PRs are open on github?": "github__github_list_prs",
            "open https://example.com and click the login button": "browser__browser_open",
            "search my notes in the vault": "brain__brain_search_knowledge",
            "show the kanban board tiles": "quality_board__kanban_list",
            "add a bug tile to the test suite": "test_suite__test_suite_add",
            "what files did the swarm save?": "swarm_workspace__swarm_files",
            "find a book about whales": "atlas-commander__book_search",
            "list my old conversations": "atlas-commander__atlas_list_conversations",
        }
        for text, expected in cases.items():
            sent, _, _ = self.pick(text)
            self.assertIn(expected, names(sent), text)
        sent, deferred, _ = self.pick("what PRs are open on github?")
        self.assertNotIn("brain__brain_write_note", names(sent))
        self.assertIn("brain", deferred)

    def test_a_short_follow_up_keeps_the_group_of_the_question(self):
        messages = [{"role": "user", "content": "can you check my github repos?"},
                    {"role": "assistant", "content": "Which one?"},
                    {"role": "user", "content": "ok do it"}]
        sent, _, _ = mcp_chat.pick_tools(list(self.full), dict(self.lookup), messages)
        self.assertIn("github__github_list_repos", names(sent))

    def test_a_tool_name_in_the_bot_prompt_switches_its_group_on(self):
        messages = [{"role": "system", "content": "After each task call brain_log_devlog."},
                    {"role": "user", "content": "hello"}]
        sent, _, _ = mcp_chat.pick_tools(list(self.full), dict(self.lookup), messages)
        self.assertIn("brain__brain_log_devlog", names(sent))

    def test_a_group_the_chat_used_before_stays_on(self):
        sent, _, _ = self.pick("and now?", used=[{"server": "browser", "tool": "browser_open"}])
        self.assertIn("browser__browser_click", names(sent))
        self.assertNotIn("github__github_list_prs", names(sent))

    def test_switch_on_sends_the_whole_server(self):
        sent, deferred, _ = self.pick("hello", modes={"brain": "on", "atlas-commander": "on"})
        self.assertEqual(sum(name.startswith("brain__") for name in names(sent)), 9)
        self.assertEqual(sum(name.startswith("atlas-commander__") for name in names(sent)), 20)
        self.assertNotIn("brain", deferred)

    def test_switched_off_tool_is_not_sent_and_cannot_be_loaded(self):
        sent, deferred, lookup = self.pick("what PRs are open on github?", modes={"github": "off"})
        self.assertFalse([name for name in names(sent) if name.startswith("github__")])
        self.assertNotIn("github", deferred)
        self.assertNotIn("github__github_list_prs", lookup)
        self.assertIn("atlas-commander__read_workspace_file", lookup)

    def test_alias_tools_are_never_offered_but_stay_callable(self):
        sent, deferred, lookup = self.pick("show the atlas project status")
        self.assertIn("atlas-commander__atlas_project_status", names(sent))
        self.assertNotIn("atlas-commander__atlas_read_file", names(sent))
        self.assertIn("atlas-commander__atlas_read_file", lookup)
        self.assertNotIn("aliases", mcp_chat._load_tool_definition(deferred)["function"]["parameters"]
                         ["properties"]["group"]["enum"])

    def test_every_tool_has_a_known_group_and_the_load_tool_has_a_tier(self):
        self.assertEqual(mcp_chat.tool_tier(mcp_chat.LOAD_TOOL), "read")
        self.assertEqual(mcp_chat.tool_tier("write_file"), "write")  # the approval tiers did not change
        self.assertEqual(mcp_chat.tool_tier("github_create_pr"), "consequential")
        for name, (server, tool) in self.lookup.items():
            group = mcp_chat.tool_group(server, tool)
            self.assertTrue(group is None or group == "aliases" or group in mcp_chat.TOOL_GROUPS, name)

    def test_a_server_without_a_group_is_sent_in_full(self):
        class Own:
            def status(self):
                return {"servers": [{"name": "my-server", "state": "online", "tools": [
                    {"name": "do_it", "description": "x", "inputSchema": {"type": "object", "properties": {}}}]}]}
        full, lookup = mcp_chat._tool_definitions(Own())
        sent, deferred, _ = mcp_chat.pick_tools(full, lookup, user("hello"))
        self.assertEqual(names(sent), ["my-server__do_it"])
        self.assertEqual(deferred, {})


# Never ask the live llama-swap which models are loaded (Atlas may be open on this PC).
@patch("mcp_chat._is_loaded", new=lambda host, port, model: None)
class ToolLoopPickTests(unittest.TestCase):
    def run_loop(self, post, request, monitor=None):
        monitor = monitor or FixtureMonitor()
        events = []
        result, audit = mcp_chat.run_tool_loop(request, monitor, events.append, "127.0.0.1", 9)
        payloads = [call.args[2] for call in post.call_args_list]
        return result, audit, payloads, monitor

    @patch("mcp_chat._post_completion")
    def test_plain_message_request_carries_core_tools_and_no_atlas_fields(self, post):
        post.side_effect = [answer("Hi.")]
        request = {"messages": user("hello"), "atlas_tool_modes": {"github": "off"},
                   "atlas_used_tools": [], "atlas_tool_pick": True}
        _, _, payloads, _ = self.run_loop(post, request)
        sent = names(payloads[0]["tools"])
        self.assertEqual(set(sent), CORE | {mcp_chat.LOAD_TOOL})
        self.assertFalse([key for key in payloads[0] if key.startswith("atlas_")])
        self.assertNotIn("github", payloads[0]["tools"][-1]["function"]["parameters"]["properties"]["group"]["enum"])
        self.assertLess(mcp_chat.tools_chars(payloads[0]["tools"]), 6500)

    @patch("mcp_chat._post_completion")
    def test_switched_off_tool_call_is_refused(self, post):
        post.side_effect = [tool_call("github__github_list_repos"), answer()]
        request = {"messages": user("list my github repos"), "atlas_tool_modes": {"github": "off"}}
        _, audit, payloads, monitor = self.run_loop(post, request)
        self.assertFalse([name for name in names(payloads[0]["tools"]) if name.startswith("github__")])
        self.assertEqual(monitor.calls, [])
        self.assertEqual(audit[0]["status"], "FAILED")
        self.assertIn("Unknown", audit[0]["error"])

    @patch("mcp_chat._post_completion")
    def test_model_loads_a_group_then_uses_it(self, post):
        post.side_effect = [tool_call(mcp_chat.LOAD_TOOL, '{"group": "github"}'),
                            tool_call("github__github_list_repos", call_id="call-2"), answer()]
        _, audit, payloads, monitor = self.run_loop(post, {"messages": user("hello")})
        self.assertNotIn("github__github_list_repos", names(payloads[0]["tools"]))
        self.assertIn("github__github_list_repos", names(payloads[1]["tools"]))
        self.assertIn("github__github_list_repos", payloads[1]["messages"][-1]["content"])  # the load result
        self.assertNotIn("github", payloads[1]["tools"][-1]["function"]["parameters"]["properties"]["group"]["enum"])
        self.assertEqual(monitor.calls, [("github", "github_list_repos")])
        self.assertEqual([(event["tool"], event["status"]) for event in audit],
                         [(mcp_chat.LOAD_TOOL, "VERIFIED"), ("github_list_repos", "EXECUTED_UNVERIFIED")])

    @patch("mcp_chat._post_completion")
    def test_loading_an_unknown_group_fails_and_runs_nothing(self, post):
        post.side_effect = [tool_call(mcp_chat.LOAD_TOOL, '{"group": "nope"}'), answer()]
        _, audit, _, monitor = self.run_loop(post, {"messages": user("hello")})
        self.assertEqual(audit[0]["status"], "FAILED")
        self.assertEqual(monitor.calls, [])

    @patch("mcp_chat._post_completion")
    def test_deferred_tool_called_by_name_runs_and_joins_the_list(self, post):
        post.side_effect = [tool_call("atlas-commander__atlas_read_file", '{"path": "README.md"}'), answer()]
        _, audit, payloads, monitor = self.run_loop(post, {"messages": user("hello")})
        self.assertNotIn("atlas-commander__atlas_read_file", names(payloads[0]["tools"]))
        self.assertEqual(monitor.calls, [("atlas-commander", "atlas_read_file")])
        self.assertIn("atlas-commander__atlas_read_file", names(payloads[1]["tools"]))
        self.assertEqual(audit[0]["status"], "EXECUTED_UNVERIFIED")

    @patch("mcp_chat._post_completion")
    def test_auto_pick_off_sends_the_full_list_but_keeps_off_switches(self, post):
        post.side_effect = [answer(), answer()]
        _, _, payloads, _ = self.run_loop(post, {"messages": user("hello"), "atlas_tool_pick": False})
        self.assertEqual(len(payloads[0]["tools"]), 62)
        _, _, payloads, _ = self.run_loop(post, {"messages": user("hello"), "atlas_tool_pick": False,
                                                 "atlas_tool_modes": {"github": "off"}})
        self.assertEqual(len(payloads[1]["tools"]), 50)

    def test_chat_with_every_server_off_has_no_live_tools(self):
        monitor = FixtureMonitor()
        every_off = {server["name"]: "off" for server in monitor.servers}
        self.assertTrue(mcp_chat.has_live_tools(monitor, {"messages": user("hello")}))
        self.assertFalse(mcp_chat.has_live_tools(monitor, {"atlas_tool_modes": every_off}))
        with self.assertRaises(mcp_chat.NoLiveTools):
            mcp_chat.run_tool_loop({"messages": user("hello"), "atlas_tool_modes": every_off},
                                   monitor, lambda event: event, "127.0.0.1", 9)


if __name__ == "__main__":
    unittest.main()
