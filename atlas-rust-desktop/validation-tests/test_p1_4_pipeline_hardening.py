"""P1.4 regression tests: JSONC tsconfig, subshelled run scripts, tested==shipped file set, atomic staging."""
import unittest
raise unittest.SkipTest("needs a closed-source module that the public build replaces with a stand-in")
import sys, tempfile, unittest
from pathlib import Path
from unittest import mock

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(ATLAS_DIR))
import swarm_pipeline as PIPE
import swarm_run


class P14(unittest.TestCase):
    def test_tsconfig_with_comments_is_not_flagged(self):
        body = '{\n // c\n "compilerOptions": {"target": "es2020", /* x */ "url": "http://a//b",},\n}'
        self.assertEqual(PIPE.static_check({"tsconfig.json": body}), "")
        self.assertIn("not valid JSON", PIPE.static_check({"data.json": body}))

    def test_scripts_isolate_cd(self):
        info = PIPE._detect_project_stacks({"rs/Cargo.toml": "", "rs/src/main.rs": "", "web/package.json": "{}", "web/a.js": ""})
        self.assertTrue(all(l.startswith("(cd ") for l in info["run_sh"]), info["run_sh"])
        self.assertTrue(all("pushd" in l and l.endswith("popd") for l in info["run_bat"]), info["run_bat"])

    def test_tested_set_equals_shipped_set(self):
        ans = [("coder", "FILE: extra.py\n```python\nx=1\n```")]
        combined = "FILE: main.py\n```python\ny=2\n```"
        merged = swarm_run._merged_run_files(combined, ans)
        self.assertEqual(set(merged), {"extra.py", "main.py"})
        with tempfile.TemporaryDirectory() as td:
            r = PIPE.run_tests(combined, "r", base_dir=td, files=merged)
            self.assertIn("extra.py", r["text"])  # the extra bot file is part of what was checked

    def test_run_tests_uses_supplied_files(self):
        with tempfile.TemporaryDirectory() as td:
            r = PIPE.run_tests("no code here", "r1", base_dir=td, files={"notes.txt": "hi"})
        self.assertNotEqual(r["status"], "no_code")

    def test_assemble_is_atomic_swap(self):
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "run" / "project"; proj.mkdir(parents=True); (proj / "stale.txt").write_text("old")
            PIPE.assemble_project({"a.py": "x=1"}, str(proj))
            self.assertTrue((proj / "a.py").exists()); self.assertFalse((proj / "stale.txt").exists())
            self.assertEqual([p.name for p in proj.parent.iterdir()], ["project"])
            with mock.patch.object(PIPE, "_detect_project_stacks", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    PIPE.assemble_project({"b.py": "x=2"}, str(proj))
            self.assertTrue((proj / "a.py").exists())  # failed staging leaves the old project intact

    def test_jsonc_rejects_unterminated_block_comment(self):
        self.assertIn("not valid JSON", PIPE.static_check({"tsconfig.json": '{"compilerOptions": {}} /* unfinished'}))

    def test_jsonc_trailing_comma_only_outside_strings(self):
        self.assertEqual(PIPE._strip_jsonc('{"a": [1, 2,  /* c */ ], "b": ",]",}'), '{"a": [1, 2   ], "b": ",]"}')
        # a comma + newline + ] inside a string must reach json.loads unchanged, which rejects the raw newline
        self.assertIn("not valid JSON", PIPE.static_check({"tsconfig.json": '{"include":["src,\n]"]}'}))

    def test_assemble_rolls_back_after_destination_moved(self):
        real_replace = PIPE.os.replace
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "run" / "project"; proj.mkdir(parents=True); (proj / "keep.txt").write_text("orig")
            calls = []

            def flaky(src, dst):
                calls.append((Path(src).name, Path(dst).name))
                if len(calls) == 2:  # 1: project -> backup succeeds; 2: staging -> project fails; 3: restore
                    raise OSError("swap failed")
                return real_replace(src, dst)

            with mock.patch.object(PIPE.os, "replace", side_effect=flaky):
                with self.assertRaises(OSError):
                    PIPE.assemble_project({"new.py": "x=3"}, str(proj))
            self.assertEqual(len(calls), 3, calls)
            self.assertEqual((proj / "keep.txt").read_text(), "orig")
            self.assertFalse((proj / "new.py").exists())
            self.assertEqual([p.name for p in proj.parent.iterdir()], ["project"])  # no backup/staging left behind


if __name__ == "__main__":
    unittest.main()
