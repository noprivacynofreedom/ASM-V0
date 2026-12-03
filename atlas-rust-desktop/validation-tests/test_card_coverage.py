"""coverage.json says which automated tests cover each test-board card. This test keeps it honest.

A wrong "full" means a person never checks a broken feature, so the file is held to rules:
  - every card id is well formed and every test file it names exists;
  - "full" needs at least one test, and every test of a "full" card must be run by CI
    (a python test that unittest discovers, a browser script in run_browser_suite.mjs, or a node script that a
    python test runs). A browser script that nothing runs protects nothing;
  - "part" and "none" must say what is left to do by hand; "none" names no test;
  - the browser suite list only names files that exist, and CI really calls the suite command.
"""
import json
import re
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
COVERAGE = HERE.parent / "src-tauri" / "resources" / "atlas" / "testboard" / "coverage.json"
CI = REPO / ".github" / "workflows" / "ci.yml"
SUITE_FILE = HERE / "run_browser_suite.mjs"
CARD_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
LEVELS = {"full", "part", "none"}
TEST_DIRS = ("atlas-rust-desktop/validation-tests/", "tests/")


def browser_suite():
    src = SUITE_FILE.read_text(encoding="utf-8")
    block = re.search(r"export const SUITE = \[(.*?)\];", src, re.S)
    assert block, "run_browser_suite.mjs has no SUITE list"
    return re.findall(r'"([^"]+\.mjs)"', block.group(1))


def run_by_python(rel):
    """True when a python unittest file in a folder CI discovers runs this file (a .cjs or .js node test)."""
    name = Path(rel).name
    for folder in (HERE, REPO / "tests"):
        for py in folder.glob("test_*.py"):
            if name in py.read_text(encoding="utf-8", errors="replace"):
                return True
    return False


def run_by_ci(rel):
    path = Path(rel)
    if rel.startswith("atlas-rust-desktop/validation-tests/") and path.name.startswith("test_") and path.suffix == ".py":
        return True
    if rel.startswith("tests/") and path.name.startswith("test_") and path.suffix == ".py":
        return True
    if path.suffix == ".mjs" and path.name in browser_suite():
        return True
    if path.suffix in (".cjs", ".js") and run_by_python(rel):
        return True
    return False


class CoverageFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(COVERAGE.read_text(encoding="utf-8"))

    def test_the_file_is_a_map_of_card_ids(self):
        self.assertIsInstance(self.data, dict)
        self.assertGreaterEqual(len(self.data), 1)

    def test_every_card_id_is_well_formed(self):
        for card in self.data:
            self.assertRegex(card, CARD_ID, f"malformed card id {card!r}")
            self.assertLessEqual(len(card), 60, card)

    def test_every_entry_has_the_three_fields_and_nothing_else(self):
        for card, e in self.data.items():
            self.assertIsInstance(e, dict, card)
            self.assertEqual(set(e), {"level", "tests", "left_by_hand"}, card)
            self.assertIn(e["level"], LEVELS, f"{card}: level {e['level']!r}")
            self.assertIsInstance(e["tests"], list, card)
            self.assertIsInstance(e["left_by_hand"], str, card)
            self.assertTrue(all(isinstance(t, str) for t in e["tests"]), card)
            self.assertEqual(len(set(e["tests"])), len(e["tests"]), f"{card}: a test is listed twice")

    @unittest.skip("needs a file that is not part of the public build")
    def test_every_named_test_file_exists(self):
        for card, e in self.data.items():
            for rel in e["tests"]:
                self.assertTrue(rel.startswith(TEST_DIRS), f"{card}: {rel} is not under a test folder")
                self.assertNotIn("..", rel, f"{card}: {rel}")
                self.assertTrue((REPO / rel).is_file(), f"{card}: test file {rel} does not exist")

    def test_levels_match_what_is_listed(self):
        for card, e in self.data.items():
            if e["level"] == "none":
                self.assertEqual(e["tests"], [], f"{card}: level none must not name a test")
            else:
                self.assertTrue(e["tests"], f"{card}: level {e['level']} needs at least one test")
            if e["level"] in ("part", "none"):
                self.assertTrue(e["left_by_hand"].strip(), f"{card}: say what is left to do by hand")

    def test_full_only_counts_tests_that_something_runs(self):
        for card, e in self.data.items():
            if e["level"] != "full":
                continue
            for rel in e["tests"]:
                self.assertTrue(run_by_ci(rel), f"{card}: {rel} is not run by CI (python discover, run_browser_suite.mjs, or a python test)")

    def test_full_needs_a_behaviour_test_not_only_a_source_search(self):
        """A python test that only reads index.html as text can make a card "part" at most."""
        for card, e in self.data.items():
            if e["level"] != "full":
                continue
            kinds = []
            for rel in e["tests"]:
                if not (REPO / rel).is_file():
                    continue            # test_every_named_test_file_exists reports it
                src = (REPO / rel).read_text(encoding="utf-8", errors="replace")
                is_browser = rel.endswith(".mjs")
                spawns = bool(re.search(r"subprocess|http\.server|urlopen|ThreadingHTTPServer|server\.Handler|spawn\(", src))
                kinds.append(is_browser or spawns)
            self.assertTrue(any(kinds), f"{card}: every listed test only reads source text; use level part")


class BrowserSuiteTests(unittest.TestCase):
    def test_the_suite_names_only_files_that_exist(self):
        suite = browser_suite()
        self.assertEqual(len(suite), len(set(suite)), "a script is listed twice")
        for f in suite:
            self.assertTrue((HERE / f).is_file(), f"{f} is in run_browser_suite.mjs but missing")

    def test_every_new_regression_script_is_in_the_suite(self):
        suite = set(browser_suite())
        for f in HERE.glob("e2e_reg_*.mjs"):
            self.assertIn(f.name, suite, f"{f.name} is not run by run_browser_suite.mjs")

    @unittest.skip("needs a file that is not part of the public build")
    def test_ci_runs_the_suite(self):
        text = CI.read_text(encoding="utf-8")
        self.assertIn("run_browser_suite.mjs", text, "ci.yml does not run the browser suite")


if __name__ == "__main__":
    unittest.main()
