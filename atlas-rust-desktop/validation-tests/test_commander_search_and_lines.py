"""The file tools a bot needs to find code fast and edit it without a loop:
search_files, find_files, line-range reads of big files, and edit errors that say where to look."""
import importlib.util, json, os, pathlib, sys, tempfile, unittest
from unittest import mock

ATLAS = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
SRC = ATLAS / "src" / "mcp_commander.py"


def load():
    spec = importlib.util.spec_from_file_location("cmd_search_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve()
        env = mock.patch.dict(os.environ, {"ATLAS_WORKSPACE": str(self.root), "ATLAS_COMMANDER_READONLY": ""})
        env.start()
        self.addCleanup(env.stop)
        self.m = load()

    def put(self, name, text, newline="\n"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.replace("\n", newline).encode("utf-8"))
        return path

    def call(self, tool, **args):
        return self.m.call_tool(tool, args)


class SearchAndFind(Base):
    def setUp(self):
        super().setUp()
        self.put("app/server.py", "import os\n\ndef call_tool(name):\n    return name\n")
        self.put("app/web/index.html", "<p>x</p>\n" * 40 + "<script>function Call_Tool(){}</script>\n")
        self.put("docs/notes.md", "call_tool is in server.py\n")
        self.put("node_modules/pkg/a.js", "call_tool\n")
        self.put(".git/config", "call_tool\n")
        self.put(".env", "KEY=call_tool\n")
        (self.root / "logo.png").write_bytes(b"\x89PNG\x00call_tool")

    def test_search_gives_path_line_and_text_and_skips_what_it_must(self):
        out = self.call("search_files", query="call_tool")
        hits = {(h["path"], h["line"]) for h in out["matches"]}
        self.assertEqual(hits, {("app/server.py", 3), ("app/web/index.html", 41), ("docs/notes.md", 1)})
        self.assertEqual(out["files_searched"], 3)          # not node_modules, .git, .env or the image
        self.assertIn("def call_tool(name):", [h["text"] for h in out["matches"]])
        self.assertIn("start_line", out["next"])

    def test_search_filters_by_folder_file_glob_case_and_regex(self):
        one = lambda **a: [h["path"] for h in self.call("search_files", **a)["matches"]]
        self.assertEqual(one(query="call_tool", glob="*.py"), ["app/server.py"])
        self.assertEqual(one(query="call_tool", path="docs"), ["docs/notes.md"])
        self.assertEqual(one(query="call_tool", path="app/server.py"), ["app/server.py"])
        self.assertEqual(one(query="Call_Tool", case_sensitive=True), ["app/web/index.html"])
        self.assertEqual(one(query=r"def \w+\(", regex=True), ["app/server.py"])
        self.assertEqual(one(query="tool(name)"), ["app/server.py"])   # "(" is plain text unless regex=true

    def test_no_match_and_bad_input_say_what_to_do_next(self):
        out = self.call("search_files", query="nothing_like_this")
        self.assertEqual(out["matches"], [])
        self.assertIn("Do not repeat", out["next"])
        with self.assertRaisesRegex(ValueError, "regex=false"):
            self.call("search_files", query="def (", regex=True)
        with self.assertRaisesRegex(ValueError, "No text to search for"):
            self.call("search_files", query=" ")
        with self.assertRaisesRegex(ValueError, "outside the project root"):
            self.call("search_files", query="x", path="../..")

    def test_search_stops_at_the_match_limit_and_cuts_long_lines(self):
        self.put("many.txt", "needle\n" * 500)
        self.put("long.txt", "a" * 5000 + "needle" + "b" * 5000 + "\n")
        out = self.call("search_files", query="needle", path="many.txt")
        self.assertEqual(len(out["matches"]), self.m.SEARCH_MAX_MATCHES)
        self.assertTrue(out["truncated"])
        hit = self.call("search_files", query="needle", path="long.txt")["matches"][0]
        self.assertIn("needle", hit["text"])
        self.assertLessEqual(len(hit["text"]), self.m.SEARCH_LINE_CHARS)
        self.assertLess(len(json.dumps(out)), 32000)        # below the tool-result cap of the chat loop

    def test_find_files_looks_in_every_folder(self):
        find = lambda p, **a: self.call("find_files", pattern=p, **a)["files"]
        self.assertEqual(find("server.py"), ["app/server.py"])
        self.assertEqual(find("*.html"), ["app/web/index.html"])
        self.assertEqual(find("SERV"), ["app/server.py"])
        self.assertEqual(find("web/*.html"), ["app/web/index.html"])   # a folder in the pattern may be a tail of the path
        self.assertEqual(find("docs/*.html"), [])
        self.assertEqual(find("app/web/*.html"), ["app/web/index.html"])
        self.assertEqual(find("*", path="docs"), ["docs/notes.md"])
        self.assertNotIn(".env", find("*"))
        self.assertFalse(any("node_modules" in f or ".git" in f for f in find("*")))
        self.assertIn("Do not repeat", self.call("find_files", pattern="nope.xyz")["next"])


class SearchSafety(Base):
    """Findings of the first review of the search tools (2026-12-01)."""

    def test_a_file_link_is_never_followed(self):
        outside = pathlib.Path(self.tmp.name).resolve().parent / f"outside-{os.getpid()}.txt"
        outside.write_text("TOPSECRET_outside\n")
        self.addCleanup(outside.unlink)
        self.put("real.txt", "TOPSECRET_inside\n")
        self.put(".env", "TOPSECRET_env\n")
        try:
            (self.root / "notes.txt").symlink_to(outside)        # a link to a file outside the project
            (self.root / "alias.txt").symlink_to(self.root / ".env")  # a link to a protected file inside it
        except OSError:
            self.skipTest("this account cannot make links")
        out = self.call("search_files", query="TOPSECRET")
        self.assertEqual([h["path"] for h in out["matches"]], ["real.txt"])
        self.assertEqual(self.call("find_files", pattern="*.txt")["files"], ["real.txt"])

    def test_config_credentials_are_masked_in_search_and_in_line_reads(self):
        self.put("settings.json", json.dumps({"upstream_api_key": "sk-live-123", "port": 8090}))
        out = self.call("search_files", query="upstream_api_key")
        self.assertEqual(len(out["matches"]), 1)
        self.assertIn("***redacted***", out["matches"][0]["text"])
        self.assertNotIn("sk-live-123", json.dumps(out))
        self.assertEqual(self.call("search_files", query="sk-live-123")["matches"], [])
        for args in ({"start_line": 1}, {"start_line": 1, "max_lines": 5}, {}):
            read = self.call("read_workspace_file", path="settings.json", **args)
            self.assertNotIn("sk-live-123", json.dumps(read), args)
            self.assertIn("8090", read["content"], args)

    def test_a_broken_config_file_is_never_shown_raw(self):
        for name in ("settings.json", "config.json"):
            self.put(name, '{"upstream_api_key": "sk-live-999", "port": 8090,,}')   # not valid JSON
            for args in ({}, {"start_line": 1}, {"offset": 0}):
                with self.assertRaisesRegex(ValueError, "not valid JSON.*not shown") as err:
                    self.call("read_workspace_file", path=name, **args)
                self.assertNotIn("sk-live-999", str(err.exception))
        for query in ("sk-live-999", "upstream_api_key", "port"):
            self.assertEqual(self.call("search_files", query=query)["matches"], [], query)
        self.assertEqual(self.call("search_files", query="port", path="settings.json")["matches"], [])

    def test_a_runaway_regular_expression_is_stopped(self):
        self.put("a.txt", "a" * 40 + "!\n")
        self.m.REGEX_WORKER_SECONDS = 1.5
        import time
        began = time.monotonic()
        with self.assertRaisesRegex(ValueError, "took too long and was stopped"):
            self.call("search_files", query="^(a+)+$", regex=True)
        self.assertLess(time.monotonic() - began, 8)
        # a normal pattern still works through the same child process
        self.put("b.py", "def call_tool(name):\n")
        self.m.REGEX_WORKER_SECONDS = 10.0
        self.assertEqual([h["path"] for h in self.call("search_files", query=r"def \w+\(", regex=True)["matches"]], ["b.py"])

    def test_the_time_limit_holds_when_no_file_name_matches(self):
        for i in range(30):
            self.put(f"d{i}/f{i}.txt", "x\n")
        self.m.SEARCH_SECONDS = -1.0                       # the limit is already over
        found = self.call("find_files", pattern="no-such-name.xyz")
        self.assertTrue(found["truncated"])
        self.assertIn("not complete", found["note"])
        out = self.call("search_files", query="x", glob="*.nomatch")
        self.assertTrue(out["truncated"])
        self.assertIn("Stopped after", out["note"])

    def test_a_failed_second_block_points_at_a_line_of_the_real_file(self):
        self.put("two.py", "first = 1\nsecond_value = 2\n")
        many = "\n".join(f"new{i} = {i}" for i in range(100))
        diff = (f"<<<<<<< SEARCH\nfirst = 1\n=======\n{many}\n>>>>>>> REPLACE\n"
                "<<<<<<< SEARCH\nsecond_valu = 2\n=======\nsecond_value = 3\n>>>>>>> REPLACE")
        with self.assertRaises(ValueError) as err:
            self.call("replace_in_file", path="two.py", diff=diff)
        self.assertIn('closest text is at line 2: "second_value = 2"', str(err.exception))
        self.assertIn("start_line=1", str(err.exception))
        self.assertEqual((self.root / "two.py").read_text(), "first = 1\nsecond_value = 2\n")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "named pipes need a POSIX system")
    def test_a_named_pipe_is_skipped_and_cannot_block_the_search(self):
        import threading
        self.put("real.txt", "needle here\n")
        os.mkfifo(self.root / "pipe.txt")
        got = {}
        worker = threading.Thread(target=lambda: got.update(self.call("search_files", query="needle")), daemon=True)
        worker.start()
        worker.join(10)
        if worker.is_alive():
            fd = os.open(self.root / "pipe.txt", os.O_WRONLY | os.O_NONBLOCK)  # let the stuck reader go
            os.close(fd)
            self.fail("search waited on a named pipe")
        self.assertEqual([h["path"] for h in got["matches"]], ["real.txt"])
        self.assertEqual(got["files_searched"], 1)

    def test_a_file_swapped_for_a_link_after_the_walk_is_not_read(self):
        if not hasattr(os, "O_NOFOLLOW"):
            self.skipTest("this platform cannot open without following a link")
        outside = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        (outside / "secret.txt").write_text("needle outside\n")
        os.symlink(outside / "secret.txt", self.root / "swapped.txt")
        self.assertIsNone(self.m._read_regular(self.root / "swapped.txt", 1000))
        self.put("big.txt", "x" * 50)
        self.assertIsNone(self.m._read_regular(self.root / "big.txt", 10))
        self.assertEqual(self.m._read_regular(self.root / "big.txt", 50), b"x" * 50)

    def test_a_folder_that_leads_out_of_the_search_base_is_not_walked(self):
        outside = pathlib.Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        (outside / "far.txt").write_text("needle outside\n")
        self.put("in/near.txt", "needle inside\n")
        (self.root / "jump").mkdir()
        real_resolve = pathlib.Path.resolve

        def resolve(path, *a, **k):  # stands in for a Windows junction: a plain folder that resolves elsewhere
            return outside if path.name == "jump" else real_resolve(path, *a, **k)
        self.put("jump/far.txt", "needle outside\n")
        with mock.patch.object(pathlib.Path, "resolve", resolve):
            hits = [h["path"] for h in self.m._search_files({"query": "needle"})["matches"]]
            names = self.m._find_files({"pattern": "*.txt"})["files"]
        self.assertEqual(hits, ["in/near.txt"])
        self.assertEqual(names, ["in/near.txt"])

    def test_a_failed_edit_of_a_config_file_shows_no_file_text(self):
        self.put("settings.json", json.dumps({"upstream_api_key": "sk-live-123", "port": 8090}, indent=2))
        with self.assertRaises(ValueError) as patch:
            self.call("patch_file", path="settings.json", old_text='"upstream_api_key": "sk-live-124",', new_text="x")
        block = '<<<<<<< SEARCH\n  "upstream_api_key": "sk-live-124",\n=======\nx\n>>>>>>> REPLACE\n'
        with self.assertRaises(ValueError) as replace:
            self.call("replace_in_file", path="settings.json", diff=block)
        for err in (patch, replace):
            text = str(err.exception)
            self.assertIn("closest text is at line 2.", text)
            self.assertNotIn("sk-live-123", text)


class LineReads(Base):
    def setUp(self):
        super().setUp()
        # 400 KB: above the old 256 KiB file limit that made server.py and index.html unreadable
        self.put("big.py", "".join(f"line {i:06d} " + "x" * 60 + "\n" for i in range(1, 5501)))

    def test_a_big_file_can_be_read_by_line_number(self):
        self.assertGreater((self.root / "big.py").stat().st_size, 262144)
        out = self.call("read_workspace_file", path="big.py", start_line=4000, max_lines=20)
        self.assertEqual((out["start_line"], out["end_line"], out["total_lines"]), (4000, 4019, 5500))
        self.assertTrue(out["content"].startswith("line 004000 "))
        self.assertEqual(out["next_start_line"], 4020)
        self.assertFalse(out["eof"])
        last = self.call("read_workspace_file", path="big.py", start_line=5490)
        self.assertTrue(last["eof"])
        self.assertEqual(last["end_line"], 5500)
        self.assertNotIn("next_start_line", last)

    def test_line_reads_stay_inside_one_window(self):
        out = self.call("read_workspace_file", path="big.py", start_line=1, max_lines=100000)
        self.assertLessEqual(out["end_line"], self.m.MAX_READ_LINES)
        self.assertLessEqual(len(out["content"]), self.m.READ_SLICE_BYTES)
        self.put("min.js", "var a=1;" * 20000 + "\nend\n")
        out = self.call("read_workspace_file", path="min.js", start_line=1)
        self.assertIn("[line cut, 160000 characters]", out["content"])
        self.assertTrue(out["content"].endswith("end"))

    def test_wrapped_and_text_numbers_work_and_a_far_line_is_clamped(self):
        for start in ({"start_line": 7}, "7", 7):
            self.assertEqual(self.call("read_workspace_file", path="big.py", start_line=start, max_lines=1)["start_line"], 7)
        self.assertEqual(self.call("read_workspace_file", path="big.py", start_line=999999)["start_line"], 5500)

    def test_byte_slices_end_on_a_whole_line_and_carry_line_numbers(self):
        first = self.call("read_workspace_file", path="big.py")
        self.assertTrue(first["content"].endswith("\n"))
        self.assertEqual(first["start_line"], 1)
        second = self.call("read_workspace_file", path="big.py", offset=first["next_offset"])
        self.assertEqual(second["start_line"], first["end_line"] + 1)
        self.assertTrue(second["content"].startswith("line "))

    def test_a_search_hit_leads_straight_to_the_code(self):
        hit = self.call("search_files", query="line 003210 ")["matches"][0]
        out = self.call("read_workspace_file", path=hit["path"], start_line=hit["line"], max_lines=1)
        self.assertTrue(out["content"].startswith("line 003210 "))

    def test_only_a_truly_huge_file_is_refused(self):
        (self.root / "huge.log").write_bytes(b"a\n" * (self.m.MAX_READ_FILE_BYTES // 2 + 1))
        with self.assertRaisesRegex(ValueError, "read limit.*search_files"):
            self.call("read_workspace_file", path="huge.log")


class EditFeedback(Base):
    CODE = "def a():\n    return 1\n\ndef b():\n    return 2\n\ndef c():\n    return 2\n"

    def test_patch_miss_names_the_closest_line(self):
        self.put("m.py", self.CODE)
        with self.assertRaises(ValueError) as err:
            self.call("patch_file", path="m.py", old_text="def b(x):\n    return 2", new_text="pass")
        text = str(err.exception)
        self.assertIn("Nothing was written", text)
        self.assertIn('closest text is at line 4: "def b():"', text)
        self.assertIn("start_line=1", text)
        self.assertEqual((self.root / "m.py").read_text(), self.CODE)

    def test_patch_says_which_line_changed_and_when_the_text_is_there_twice(self):
        self.put("m.py", self.CODE)
        out = self.call("patch_file", path="m.py", old_text="    return 2", new_text="    return 22")
        self.assertEqual(out["line"], 5)
        self.assertIn("2 times", out["note"])
        self.assertEqual((self.root / "m.py").read_text().count("return 22"), 1)
        out = self.call("patch_file", path="m.py", old_text="def a():", new_text="def a1():")
        self.assertEqual(out["line"], 1)
        self.assertNotIn("note", out)

    def test_patch_that_changes_nothing_is_refused(self):
        self.put("m.py", self.CODE)
        with self.assertRaisesRegex(ValueError, "changes nothing"):
            self.call("patch_file", path="m.py", old_text="def a():", new_text="def a():")

    def test_windows_line_endings_match_and_are_kept(self):
        for tool, args in (("patch_file", {"old_text": "def b():\n    return 2", "new_text": "def b():\n    return 3"}),
                           ("replace_in_file", {"diff": "<<<<<<< SEARCH\ndef b():\n    return 2\n=======\ndef b():\n    return 3\n>>>>>>> REPLACE"})):
            path = self.put("w.py", self.CODE, newline="\r\n")
            out = self.call(tool, path="w.py", **args)
            raw = path.read_bytes()
            self.assertIn(b"def b():\r\n    return 3\r\n", raw, tool)
            self.assertEqual(raw.count(b"\r\n"), raw.count(b"\n"), tool)   # no bare "\n" was mixed in
            self.assertFalse(out.get("notes"), tool)                       # an exact match, not a loose one

    def test_unix_and_mixed_files_keep_their_bytes_outside_the_edit(self):
        mixed = b"one\r\ntwo\nthree\r\n"
        (self.root / "mix.txt").write_bytes(mixed)
        self.call("patch_file", path="mix.txt", old_text="two", new_text="2")
        self.assertEqual((self.root / "mix.txt").read_bytes(), b"one\r\n2\nthree\r\n")

    def test_replace_block_miss_names_the_closest_line(self):
        self.put("m.py", self.CODE)
        with self.assertRaises(ValueError) as err:
            self.call("replace_in_file", path="m.py", diff="<<<<<<< SEARCH\ndef c(y):\n=======\ndef c2():\n>>>>>>> REPLACE")
        self.assertIn('closest text is at line 7: "def c():"', str(err.exception))
        self.assertEqual((self.root / "m.py").read_text(), self.CODE)


class Wiring(unittest.TestCase):
    def test_new_tools_are_listed_free_to_run_and_always_sent(self):
        sys.path.insert(0, str(ATLAS))
        import mcp_chat
        with mock.patch.dict(os.environ, {"ATLAS_COMMANDER_READONLY": ""}):
            names = [t["name"] for t in load().tool_definitions()]
        for name in ("search_files", "find_files"):
            self.assertIn(name, names)
            self.assertEqual(mcp_chat.tool_tier(name), "read")
        self.assertLess(names.index("search_files"), names.index("read_workspace_file"))
        for name in ("search_files", "find_files", "read_workspace_file", "replace_in_file"):
            self.assertIn(("atlas-commander", name), mcp_chat.CORE_TOOLS)


if __name__ == "__main__":
    unittest.main()
