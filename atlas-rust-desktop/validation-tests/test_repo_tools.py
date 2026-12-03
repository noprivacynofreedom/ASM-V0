"""Repo map, task scope, git-aware search, run_command, web search and MCP restart, through the real data path:
the commander's call_tool, and the real commander child process driven by mcp_monitor and the chat tool loop."""
import importlib.util, json, os, pathlib, shutil, subprocess, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ATLAS = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(ATLAS))
COMMANDER = ATLAS / "src" / "mcp_commander.py"

import mcp_chat  # noqa: E402
import mcp_monitor  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name).resolve()
        self.root, self.data = base / "project", base / "data"
        self.root.mkdir()
        env = mock.patch.dict(os.environ, {
            "ATLAS_WORKSPACE": str(self.root), "ATLAS_DATA_DIR": str(self.data), "ATLAS_COMMANDER_READONLY": "",
            "ATLAS_COMMANDER_OFFLINE": "", "ATLAS_BRAVE_API_KEY": "", "ATLAS_SEARXNG_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        spec = importlib.util.spec_from_file_location("cmd_repo_tools_under_test", COMMANDER)
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)

    def put(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def call(self, tool, **args):
        return self.m.call_tool(tool, args)


class RepoMap(Base):
    def setUp(self):
        super().setUp()
        self.put("src/server.py", "import os\n\ndef login(user):\n    return user\n\nclass Session:\n    pass\n")
        self.put("web/app.ts", "export function render() {}\n")
        self.put("tests/test_server.py", "def test_login():\n    pass\n")
        self.put("docs/guide.md", "# Guide\n")
        self.put("config.toml", "a=1\n")
        self.put("dist/bundle.js", "function junk() {}\n")
        self.put("node_modules/p/i.js", "function junk2() {}\n")
        self.put(".env", "KEY=1\n")

    def test_map_sorts_files_and_gives_symbol_lines_and_is_kept_outside_the_project(self):
        before = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        text = self.call("repo_map")
        self.assertIn("(5 files: code 2, test 1, docs 1, config 1)", text)
        self.assertIn("- src/server.py (7 lines): login:3, Session:6", text)
        self.assertIn("ENTRY POINTS:\n- src/server.py\n- web/app.ts", text)
        self.assertNotIn("junk", text)
        self.assertNotIn(".env", text)
        self.assertEqual(sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*")), before)
        self.assertTrue(list((self.data / "repo-maps").rglob("map-*.json")))

    def test_second_map_reads_only_changed_files_and_shows_notes(self):
        self.call("repo_map")
        self.call("repo_note", path="src", note="login lives in server.py")
        self.assertIn("No file changed since the last map.", self.call("repo_map"))
        self.put("src/server.py", "def logout():\n    pass\n")
        self.put("src/new.py", "def fresh():\n    pass\n")
        (self.root / "docs" / "guide.md").unlink()
        reads, real = [], self.m._read_regular
        with mock.patch.object(self.m, "_read_regular", lambda p, n: reads.append(p.name) or real(p, n)):
            text = self.call("repo_map")
        self.assertEqual(sorted(reads), ["new.py", "server.py"])
        self.assertIn("1 new, 1 changed, 1 removed", text)
        self.assertIn("logout:1", text)
        self.assertIn("login lives in server.py", text)
        section = self.call("repo_map", path="src")
        self.assertIn("MAP of src (2 files", section)
        self.assertIn("login lives in server.py", section)

    def test_map_of_a_big_project_stays_small(self):
        for n in range(300):
            self.put(f"pkg{n % 60}/deep/module_{n}.py", "".join(f"def function_number_{i}():\n    pass\n" for i in range(12)))
        text = self.call("repo_map")
        self.assertLessEqual(len(text), self.m.repo_map.MAP_CHARS)
        self.assertIn("(305 files", text)


class TaskScope(Base):
    def setUp(self):
        super().setUp()
        self.put("app/auth.py", "token = 1\n")
        self.put("app/sub/more.py", "token = 2\n")
        self.put("other/pay.py", "token = 3\n")

    def hits(self, **args):
        return [h["path"] for h in self.call("search_files", query="token", **args)["matches"]]

    def test_search_defaults_to_the_scope_and_writes_outside_are_refused(self):
        self.call("set_task_scope", paths=["app"], goal="fix login")
        self.assertEqual(self.hits(), ["app/auth.py", "app/sub/more.py"])
        self.assertEqual(self.call("find_files", pattern="*.py")["files"], ["app/auth.py", "app/sub/more.py"])
        self.assertIn("other/pay.py", self.hits(path="."))
        self.assertEqual(self.call("search_files", query="token", regex=True)["scope"], ["app"])
        self.call("patch_file", path="app/auth.py", old_text="token = 1", new_text="token = 9")
        for tool, args in (("write_file", {"path": "other/new.py", "content": "x"}),
                           ("write_file", {"path": "app/../other/new.py", "content": "x"}),
                           ("write_project_file", {"path": "other/pay.py", "content": "x"}),
                           ("patch_file", {"path": "other/pay.py", "old_text": "3", "new_text": "4"}),
                           ("replace_in_file", {"path": "other/pay.py",
                                                "diff": "<<<<<<< SEARCH\ntoken = 3\n=======\ntoken = 4\n>>>>>>> REPLACE\n"}),
                           ("book_download", {"id": 1, "format": "TXT"})):
            with self.assertRaisesRegex(ValueError, "outside the task scope", msg=tool):
                self.call(tool, **args)
        self.assertEqual((self.root / "other/pay.py").read_text(), "token = 3\n")
        self.assertFalse((self.root / "other/new.py").exists())

    def test_the_scope_narrows_but_only_clear_widens_it_and_it_survives_a_restart(self):
        self.call("set_task_scope", paths=["app"], goal="g")
        self.call("set_task_scope", paths=["app/sub"], goal="g")
        for wider in (["app"], ["."], ["app/sub", "other"]):
            with self.assertRaisesRegex(ValueError, "clear_task_scope"):
                self.call("set_task_scope", paths=wider, goal="g")
        self.assertEqual(self.m.repo_map.scope(self.root)["paths"], ["app/sub"])
        with self.assertRaisesRegex(ValueError, "outside the task scope"):
            self.call("write_file", path="app/x.py", content="x")
        self.call("clear_task_scope", reason="new goal")
        self.call("write_file", path="other/x.py", content="x")

    def test_a_damaged_scope_file_allows_no_write(self):
        self.call("set_task_scope", paths=["app"], goal="g")
        next((self.data / "repo-maps").rglob("scope.json")).write_text("{broken")
        with self.assertRaisesRegex(ValueError, "damaged"):
            self.call("write_file", path="app/x.py", content="x")

    def test_clearing_a_scope_and_running_commands_always_ask(self):
        with mock.patch.dict(os.environ, {"ATLAS_WRITE_APPROVAL": "auto"}):
            self.assertTrue(mcp_chat.needs_approval("clear_task_scope"))
            self.assertTrue(mcp_chat.needs_approval("run_command"))
            self.assertFalse(mcp_chat.needs_approval("repo_map"))
        for tool in self.m.tool_definitions():
            if not tool["name"].startswith("book_"):  # book tools are untiered on purpose: they always ask
                self.assertIn(tool["name"], mcp_chat.TOOL_TIERS)


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class GitAwareSearch(Base):
    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
                       check=True, capture_output=True)

    def test_ignored_folders_and_worktrees_are_not_searched(self):
        self.put("src/a.py", "needle\n")
        self.put(".gitignore", "build-out/\n.claude/\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "x")
        self.git("worktree", "add", "-q", str(self.root / ".claude" / "worktrees" / "copy"))
        self.git("worktree", "add", "-q", str(self.root / "second-copy"))
        self.put("build-out/gen.py", "needle\n")
        self.put("src/untracked.py", "needle\n")
        out = self.call("search_files", query="needle")
        self.assertEqual([h["path"] for h in out["matches"]], ["src/a.py", "src/untracked.py"])
        # Naming the ignored folder still searches it.
        self.assertEqual([h["path"] for h in self.call("search_files", query="needle", path="build-out")["matches"]],
                         ["build-out/gen.py"])

    def test_a_folder_of_repositories_skips_the_worktree_copies(self):
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "a.py").write_text("needle\n")
        for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "x"), ("worktree", "add", "-q", str(self.root / "wt"))):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
                           check=True, capture_output=True)
        self.assertEqual([h["path"] for h in self.call("search_files", query="needle")["matches"]], ["repo/a.py"])


class RunCommand(Base):
    def test_a_unittest_run_reports_failure_and_success(self):
        self.put("test_x.py", "import os, unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n"
                              "        self.assertNotIn('ATLAS_DATA_DIR', os.environ)\n        self.assertEqual(1, 2)\n")
        out = self.call("run_command", argv=["python", "-m", "unittest", "test_x"])
        self.assertFalse(out["passed"])
        self.assertIn("1 != 2", out["output"])
        self.put("test_y.py", "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n")
        out = self.call("run_command", argv=["python3", "-m", "unittest", "test_y"])
        self.assertEqual((out["passed"], out["exit_code"]), (True, 0))

    def test_anything_off_the_list_is_refused_and_does_not_run(self):
        marker = self.root / "ran.txt"
        refused = (["python", "-c", f"open({str(marker)!r},'w')"], ["bash", "-c", "ls"], ["rm", "-rf", "."],
                   "python -m pytest", ["python", "-m", "http.server"], ["python", "-m", "pip", "uninstall", "x"],
                   ["pip", "install", "https://x.invalid/a.tar.gz"], ["pip", "install", "--index-url=http://x.invalid", "a"],
                   ["pip", "install", "requests"],  # no project .venv: never into the system Python
                   ["python", "-m", "unittest", "discover", "-s", "../.."], ["python", "-m", "venv", "../evil"],
                   ["node", "-e", "1"], ["node", "--test", "--require=x"], ["npm", "run", "x"], ["tsc", "--build"],
                   ["cargo", "run"], ["cargo", "test", "--config", "a=1"], ["python", "-m", "unittest", "x" * 400])
        for argv in refused:
            with self.assertRaisesRegex(ValueError, "Nothing ran", msg=str(argv)):
                self.call("run_command", argv=argv)
        with self.assertRaisesRegex(ValueError, "outside the project root"):
            self.call("run_command", argv=["python", "-m", "pytest"], cwd="..")
        self.assertFalse(marker.exists())

    def test_cwd_stays_in_the_task_scope_a_slow_run_is_stopped_and_readonly_blocks(self):
        self.put("app/test_slow.py", "import time, unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n"
                                     "        time.sleep(60)\n")
        self.put("other/x.py", "")
        self.call("set_task_scope", paths=["app"], goal="g")
        with self.assertRaisesRegex(ValueError, "outside the task scope"):
            self.call("run_command", argv=["python", "-m", "unittest"], cwd="other")
        started = time.monotonic()
        out = self.call("run_command", argv=["python", "-m", "unittest", "test_slow"], cwd="app", timeout=2)
        self.assertLess(time.monotonic() - started, 30)
        self.assertFalse(out["passed"])
        self.assertIn("Stopped after 2 s", out["note"])
        with mock.patch.dict(os.environ, {"ATLAS_COMMANDER_READONLY": "1"}):
            self.assertNotIn("run_command", [t["name"] for t in self.m.tool_definitions()])
            with self.assertRaisesRegex(ValueError, "switched off"):
                self.call("run_command", argv=["python", "-m", "unittest"])


def _call(name, arguments):
    return {"id": "1", "model": "t", "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]},
        "finish_reason": "tool_calls"}]}


DONE = {"id": "2", "model": "t", "choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}


class RealCommanderProcess(Base):
    def monitor(self, **env):
        monitor = mcp_monitor.MCPMonitor([{"name": "atlas-commander", "command": [sys.executable, "-u", str(COMMANDER)],
                                           "cwd": str(self.root), "env": env, "handshake_timeout": 30}])
        self.addCleanup(monitor.stop_all)
        self.assertEqual(monitor.check_all()["online"], 1)
        return monitor

    def loop(self, monitor, text, calls):
        sent = []

        def post(host, port, request):
            sent.append(json.loads(json.dumps(request)))
            return calls.pop(0)

        with mock.patch.object(mcp_chat, "_post_completion", post), \
                mock.patch.object(mcp_chat, "_is_loaded", lambda *a: None):
            mcp_chat.run_tool_loop({"messages": [{"role": "user", "content": text}]}, monitor, lambda e: None,
                                   "127.0.0.1", 9)
        return sent

    def test_run_command_is_offered_waits_for_approval_and_the_result_is_sent_once(self):
        self.put("test_y.py", "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n")
        monitor, seen = self.monitor(), []

        def approve():
            end = time.time() + 30
            while time.time() < end and not seen:
                for row in mcp_chat.pending_approvals():
                    seen.append(row)
                    mcp_chat.decide_approval(row["id"], True)
                time.sleep(0.05)

        clicker = threading.Thread(target=approve, daemon=True)
        clicker.start()
        with mock.patch.dict(os.environ, {"ATLAS_WRITE_APPROVAL": "auto"}):
            sent = self.loop(monitor, "run the tests",
                             [_call("atlas-commander__run_command", {"argv": ["python", "-m", "unittest", "test_y"]}), DONE])
        clicker.join(5)
        self.assertIn("atlas-commander__run_command", [t["function"]["name"] for t in sent[0]["tools"]])
        self.assertEqual((seen[0]["tool"], seen[0]["tier"]), ("run_command", "consequential"))
        self.assertIn("'unittest', 'test_y'", seen[0]["args"])
        result = json.loads(sent[1]["messages"][-1]["content"])   # the plain result, not a wrapper holding it twice
        self.assertTrue(result["passed"])
        self.assertNotIn("structuredContent", result)

    def test_a_dead_server_is_started_again_once_but_not_after_stop_all(self):
        self.put("a.txt", "hello")
        monitor = self.monitor()
        connection = monitor.connections["atlas-commander"]
        connection.proc.kill()
        connection.proc.wait(10)
        out = monitor.call_tool("atlas-commander", "read_workspace_file", {"path": "a.txt"})
        self.assertEqual(out["result"]["structuredContent"]["content"], "hello")
        monitor.stop_all()
        with self.assertRaisesRegex(RuntimeError, "not online"):
            monitor.call_tool("atlas-commander", "read_workspace_file", {"path": "a.txt"})
        self.assertIsNone(connection.proc)

    def test_web_search_goes_through_to_a_search_server_and_explains_a_non_json_answer(self):
        asked = []

        class Fake(BaseHTTPRequestHandler):
            def do_GET(handler):
                asked.append(handler.path)
                body = (b"<html>no json here</html>" if "broken" in handler.path else json.dumps(
                    {"results": [{"title": "T <b>x</b>", "url": "https://x.invalid", "content": "snip"}]}).encode())
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)

            def log_message(handler, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        monitor = self.monitor(ATLAS_SEARXNG_URL=f"http://127.0.0.1:{server.server_address[1]}")
        out = monitor.call_tool("atlas-commander", "web_search", {"query": "a b", "max_results": 3})
        self.assertEqual(out["result"]["structuredContent"]["results"],
                         [{"title": "T x", "url": "https://x.invalid", "snippet": "snip"}])
        self.assertEqual(asked, ["/search?q=a+b&format=json"])
        out = monitor.call_tool("atlas-commander", "web_search", {"query": "broken"})
        self.assertEqual(out["status"], "FAILED")
        self.assertIn("did not answer with JSON", out["result"]["content"][0]["text"])


class NightDevBacklog(unittest.TestCase):
    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_only_real_todo_items_are_seeded(self):
        import headless_dev
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            app = repo / headless_dev.APP_DIR
            app.mkdir(parents=True)
            (repo / "docs").mkdir()
            (app / "mod.py").write_text('"""Scans # TODO comments in the app."""\n'
                                        'HELP = "write # TODO: like this in code"\n'
                                        "x = 1  # TODO: handle the empty list here\n", encoding="utf-8")
            (repo / "docs" / "d.md").write_text("Seeds lines: `- [ ]` and `TODO:` in `docs/*.md` files.\n"
                                                "The TODO lines of the docs are read.\n"
                                                "```\n- [ ] an example inside a code block\n```\n"
                                                "- [ ] add a retry to the upload\n"
                                                "TODO: write the setup page\n", encoding="utf-8")
            built_in = len(headless_dev.STARTERS)
            titles = [i["title"] for i in headless_dev.seed_items(repo)[built_in:]]
        self.assertEqual(titles, ["add a retry to the upload", "write the setup page",
                                  "mod.py: handle the empty list here"])


if __name__ == "__main__":
    unittest.main()
