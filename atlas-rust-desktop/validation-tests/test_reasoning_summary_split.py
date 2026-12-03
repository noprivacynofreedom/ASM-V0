"""Regression tests for [[ATLAS_REASONING_SUMMARY]] parsing and live DOM sync in index.html."""

import pathlib
import shutil
import subprocess
import unittest


ATLAS_DIR = pathlib.Path(__file__).resolve().parent.parent / "src-tauri" / "resources" / "atlas"
TESTS_DIR = pathlib.Path(__file__).resolve().parent


class TestReasoningSummarySplit(unittest.TestCase):
    def test_js_reasoning_summary_parser_regression(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        proc = subprocess.run(
            [node, str(TESTS_DIR / "test_reasoning_summary_split.js")],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"test_reasoning_summary_split.js failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_index_html_uses_shared_splitter_and_resyncs_body(self):
        html = (ATLAS_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn("function splitReasoningSummary(", html)
        self.assertNotIn("a = a.slice(0, start).trimEnd();", html)
        self.assertIn("morphHtml(body, finalContent.trim() ? md(finalContent) : \"\");", html)

    def test_default_prompt_has_no_legacy_summary_tags(self):
        # Commit 0c6df0c7 removed the legacy summary prompt on purpose. The default prompt must not ask for the tags again.
        prompt = (ATLAS_DIR / "prompts" / "default-prompt.md").read_text(encoding="utf-8")
        self.assertNotIn("ATLAS_REASONING_SUMMARY", prompt)

    def test_default_prompt_stays_trimmed(self):
        prompt = (ATLAS_DIR / "prompts" / "default-prompt.md").read_text(encoding="utf-8")
        self.assertLess(len(prompt), 3200)

    @unittest.skip("needs a file that is not part of the public build")
    def test_harness_plan_records_less_reliance_person_curve_and_behavior_checks(self):
        repo_root = TESTS_DIR.parent.parent
        plan = (repo_root / "docs" / "HARNESS_ARCHITECTURE_PLAN.md").read_text(encoding="utf-8")
        self.assertIn("Atlas makes you need it less over time", plan)
        self.assertIn("Person graduation curve", plan)
        self.assertIn("honest by design", plan)
        self.assertIn("never therapy or mental-health help", plan)


if __name__ == "__main__":
    unittest.main()
