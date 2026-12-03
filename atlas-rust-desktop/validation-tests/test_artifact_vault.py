"""ARTIFACTS vault store: optimistic-concurrency writes, history, path safety.

Covers the Phase 1 cloud checks from the design doc: a new file, a refused stale
write, an edit with zero or two matches, a path that leaves the vault, the history
cap, two processes in a race, and a hand edit (external change bumps the version).
"""
import importlib.util
import pathlib
import subprocess
import sys
import tempfile
import unittest

ATLAS = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"


def load():
    spec = importlib.util.spec_from_file_location("artifact_vault", ATLAS / "artifact_vault.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


av = load()


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.v = av.Vault(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    # ---- version helper ----
    def test_version_is_twelve_char_sha256_of_bytes(self):
        import hashlib
        ver = av.version_of("hello")
        self.assertEqual(ver, hashlib.sha256(b"hello").hexdigest()[:12])
        self.assertEqual(len(ver), 12)

    # ---- new file + read ----
    def test_write_new_file_then_read(self):
        out = self.v.write("atlas-chat/note.md", "first", if_version="new", author="bot")
        self.assertTrue(out["created"])
        self.assertEqual(out["version"], av.version_of("first"))
        got = self.v.read("atlas-chat/note.md")
        self.assertEqual(got["text"], "first")
        self.assertEqual(got["version"], out["version"])

    def test_write_records_author_in_log(self):
        self.v.write("a.md", "x", if_version="new", author="claude-desktop")
        log = (self.root / ".artifacts" / "log.jsonl").read_text(encoding="utf-8")
        self.assertIn("claude-desktop", log)
        self.assertIn("a.md", log)

    # ---- optimistic concurrency ----
    def test_stale_write_is_refused_and_returns_current(self):
        v1 = self.v.write("a.md", "one", if_version="new")["version"]
        self.v.write("a.md", "two", if_version=v1)  # correct version succeeds
        with self.assertRaises(av.VaultError) as cm:
            self.v.write("a.md", "three", if_version=v1)  # stale
        self.assertEqual(cm.exception.code, "conflict")
        self.assertEqual(cm.exception.current, av.version_of("two"))

    def test_new_write_refused_when_file_exists(self):
        self.v.write("a.md", "one", if_version="new")
        with self.assertRaises(av.VaultError) as cm:
            self.v.write("a.md", "again", if_version="new")
        self.assertEqual(cm.exception.code, "exists")

    def test_correct_version_write_succeeds(self):
        v1 = self.v.write("a.md", "one", if_version="new")["version"]
        out = self.v.write("a.md", "two", if_version=v1)
        self.assertFalse(out["created"])
        self.assertEqual(self.v.read("a.md")["text"], "two")

    # ---- edit ----
    def test_edit_one_match_updates_and_bumps_version(self):
        v1 = self.v.write("a.md", "the quick brown fox", if_version="new")["version"]
        out = self.v.edit("a.md", "quick", "slow", if_version=v1)
        self.assertEqual(self.v.read("a.md")["text"], "the slow brown fox")
        self.assertNotEqual(out["version"], v1)

    def test_edit_zero_matches_refused(self):
        v1 = self.v.write("a.md", "hello world", if_version="new")["version"]
        with self.assertRaises(av.VaultError) as cm:
            self.v.edit("a.md", "absent", "x", if_version=v1)
        self.assertEqual(cm.exception.code, "no_match")

    def test_edit_two_matches_refused(self):
        v1 = self.v.write("a.md", "na na batman", if_version="new")["version"]
        with self.assertRaises(av.VaultError) as cm:
            self.v.edit("a.md", "na", "yo", if_version=v1)
        self.assertEqual(cm.exception.code, "many_matches")

    def test_edit_stale_version_refused(self):
        v1 = self.v.write("a.md", "quick", if_version="new")["version"]
        self.v.write("a.md", "quick again", if_version=v1)
        with self.assertRaises(av.VaultError) as cm:
            self.v.edit("a.md", "quick", "slow", if_version=v1)
        self.assertEqual(cm.exception.code, "conflict")

    # ---- path safety ----
    def test_paths_that_leave_the_vault_are_refused(self):
        for bad in ("../evil.md", "a/../../evil.md", ".artifacts/x.md",
                    ".hidden/x.md", "sub/.secret/x.md"):
            with self.assertRaises(av.VaultError) as cm:
                self.v.write(bad, "x", if_version="new")
            self.assertEqual(cm.exception.code, "bad_path", msg=bad)

    def test_absolute_path_refused(self):
        with self.assertRaises(av.VaultError) as cm:
            self.v.write(str(self.root / "a.md"), "x", if_version="new")
        self.assertEqual(cm.exception.code, "bad_path")

    def test_non_text_extension_refused(self):
        for bad in ("a.png", "a.psd", "a.exe", "noext"):
            with self.assertRaises(av.VaultError) as cm:
                self.v.write(bad, "x", if_version="new")
            self.assertEqual(cm.exception.code, "bad_extension", msg=bad)

    def test_allowed_text_extensions_accepted(self):
        for ok in ("a.md", "a.html", "a.svg", "a.json", "a.csv", "a.txt", "a.css", "a.js"):
            self.v.write(ok, "x", if_version="new")

    # ---- history ----
    def test_history_keeps_previous_versions(self):
        v1 = self.v.write("a.md", "v1", if_version="new")["version"]
        self.v.write("a.md", "v2", if_version=v1)
        hist = self.v.history("a.md")
        versions = {h["version"] for h in hist}
        self.assertIn(v1, versions)
        self.assertEqual(self.v.read("a.md", version=v1)["text"], "v1")

    def test_history_is_capped_at_twenty(self):
        ver = self.v.write("a.md", "n0", if_version="new")["version"]
        for i in range(1, 30):
            ver = self.v.write("a.md", f"n{i}", if_version=ver)["version"]
        self.assertLessEqual(len(self.v.history("a.md")), 20)

    # ---- hand edit in Obsidian = external change bumps the hash ----
    def test_external_hand_edit_refuses_a_stale_bot_write(self):
        v1 = self.v.write("a.md", "bot text", if_version="new")["version"]
        # Simulate a human editing the file in Obsidian, outside the server.
        (self.root / "a.md").write_text("human edit", encoding="utf-8")
        with self.assertRaises(av.VaultError) as cm:
            self.v.write("a.md", "bot overwrite", if_version=v1)
        self.assertEqual(cm.exception.code, "conflict")
        self.assertEqual(cm.exception.current, av.version_of("human edit"))

    # ---- listing ----
    # ---- links planted inside the vault ----
    def _link(self, link, target, is_dir=False):
        try:
            link.symlink_to(target, target_is_directory=is_dir)
        except OSError:
            self.skipTest("this system does not allow symlinks")

    def test_planted_temp_name_link_cannot_redirect_a_write(self):
        with tempfile.TemporaryDirectory() as outside:
            victim = pathlib.Path(outside) / "victim.txt"
            victim.write_bytes(b"keep me")
            self._link(self.root / "note.md.atlas-tmp", victim)
            self.v.write("note.md", "new text", if_version="new")
            self.assertEqual(victim.read_bytes(), b"keep me")
            self.assertEqual(self.v.read("note.md")["text"], "new text")

    def test_meta_folder_link_that_leaves_the_vault_is_refused(self):
        with tempfile.TemporaryDirectory() as outside:
            self._link(self.root / ".artifacts", pathlib.Path(outside), is_dir=True)
            with self.assertRaises(av.VaultError):
                self.v.write("note.md", "x", if_version="new")
            self.assertEqual(list(pathlib.Path(outside).iterdir()), [])

    def test_version_cannot_walk_out_of_history(self):
        self.v.write("note.md", "x", if_version="new")
        (self.root / "secret.md").write_bytes(b"secret")
        for bad in ("../../../secret", "..\\..\\..\\secret", "abc/../x"):
            with self.assertRaises(av.VaultError) as ctx:
                self.v.read("note.md", version=bad)
            self.assertEqual(ctx.exception.code, "not_found")

    def test_no_temp_file_is_left_behind(self):
        out = self.v.write("note.md", "one", if_version="new")
        self.v.write("note.md", "two", if_version=out["version"])
        self.assertEqual([p.name for p in self.root.glob("*.atlas-tmp")], [])

    def test_list_reports_version_and_filters_by_folder(self):
        self.v.write("atlas-chat/a.md", "x", if_version="new")
        self.v.write("alpine-tech/b.md", "y", if_version="new")
        all_paths = {r["path"] for r in self.v.list()}
        self.assertEqual(all_paths, {"atlas-chat/a.md", "alpine-tech/b.md"})
        for r in self.v.list():
            self.assertEqual(len(r["version"]), 12)
        only = {r["path"] for r in self.v.list(folder="atlas-chat")}
        self.assertEqual(only, {"atlas-chat/a.md"})

    def test_list_hides_dot_artifacts_folder(self):
        self.v.write("a.md", "x", if_version="new")  # creates .artifacts/log.jsonl too
        self.assertTrue(all(not r["path"].startswith(".") for r in self.v.list()))

    # ---- two processes racing to create the same new file ----
    def test_two_processes_racing_only_one_wins(self):
        worker = (
            "import sys; sys.path.insert(0, sys.argv[1]);"
            "import artifact_vault as a;"
            "v=a.Vault(sys.argv[2]);"
            "import sys as s;"
            "\ntry:\n"
            " v.write('race.md','hi',if_version='new',author='w'); print('ok')\n"
            "except a.VaultError as e:\n"
            " print(e.code)\n"
        )
        procs = [
            subprocess.Popen([sys.executable, "-c", worker, str(ATLAS), str(self.root)],
                             stdout=subprocess.PIPE, text=True)
            for _ in range(2)
        ]
        outs = [p.communicate()[0].strip() for p in procs]
        self.assertEqual(outs.count("ok"), 1, outs)
        self.assertEqual(outs.count("exists"), 1, outs)


def load_mcp():
    sys.path.insert(0, str(ATLAS))
    spec = importlib.util.spec_from_file_location("artifact_mcp", ATLAS / "artifact_mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.m = load_mcp()
        self.store = self.m.Store(self.root, "tester")

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, name, arguments):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": arguments}}
        return self.m.handle(self.store, msg)["result"]

    def text(self, result):
        return result["content"][0]["text"]

    def test_tools_list_names_the_five_tools(self):
        resp = self.m.handle(self.store, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in resp["result"]["tools"]}
        self.assertEqual(names, {"artifact_list", "artifact_read", "artifact_write",
                                 "artifact_edit", "artifact_history"})

    def test_write_new_then_read_round_trips(self):
        out = self.call("artifact_write", {"path": "a.md", "content": "hi", "if_version": "new"})
        self.assertNotEqual(out.get("isError"), True)
        read = self.call("artifact_read", {"path": "a.md"})
        self.assertIn("hi", self.text(read))

    def test_stale_write_is_an_error_naming_the_current_version(self):
        self.call("artifact_write", {"path": "a.md", "content": "hi", "if_version": "new"})
        out = self.call("artifact_write", {"path": "a.md", "content": "again", "if_version": "new"})
        self.assertTrue(out.get("isError"))
        self.assertIn(av.version_of("hi"), self.text(out))

    def test_write_without_if_version_is_a_clear_error(self):
        out = self.call("artifact_write", {"path": "a.md", "content": "hi"})
        self.assertTrue(out.get("isError"))
        self.assertIn("if_version", self.text(out))

    def test_unknown_tool_is_rejected(self):
        resp = self.m.handle(self.store, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                          "params": {"name": "artifact_delete", "arguments": {}}})
        self.assertIn("error", resp)


if __name__ == "__main__":
    unittest.main()
