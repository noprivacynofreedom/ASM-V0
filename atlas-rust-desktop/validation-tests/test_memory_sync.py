"""memory_sync: section dedupe, memory-file audit (dry run vs apply), repo-root lookup. Temp dirs only."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(APP))
import memory_sync  # noqa: E402


class DedupeTests(unittest.TestCase):
    def test_identical_sections_collapse_once(self):
        text = "# T\n\n## A\nx\n\n## B\ny\n\n## A\nx\n"
        out, removed = memory_sync._dedupe_sections(text)
        self.assertEqual(removed, 1)
        self.assertEqual(out.count("## A"), 1)
        self.assertIn("## B", out)

    def test_different_sections_with_same_heading_are_kept(self):
        text = "## A\none\n\n## A\ntwo\n"
        out, removed = memory_sync._dedupe_sections(text)
        self.assertEqual((out, removed), (text, 0))

    def test_whitespace_only_difference_counts_as_duplicate(self):
        out, removed = memory_sync._dedupe_sections("## A\nx  y\n\n## A\nx y\n\n## C\nz\n")
        self.assertEqual(removed, 1)


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.addCleanup(self.tmp.cleanup)

    def _write(self, rel, data: bytes):
        p = Path(self.root, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_dry_run_reports_but_never_writes(self):
        body = b"## A\nx\n\n## A\nx\n\n## B\nold atlas-commander__test_suite_list\n"
        p = self._write("AGENTS.md", body)
        res = memory_sync.audit_and_reconcile_memories(self.root)
        kinds = {f["kind"] for f in res["findings"]}
        self.assertIn("duplicate_section", kinds)
        self.assertIn("stale_tool", kinds)
        self.assertEqual(res["amended"], [])
        self.assertEqual(p.read_bytes(), body)

    def test_apply_fixes_bad_bytes_and_duplicates(self):
        p = self._write("HANDOFF.md", b"## A\nit\x96s\n\n## A\nit\x96s\n")
        res = memory_sync.audit_and_reconcile_memories(self.root, apply_fixes=True)
        self.assertEqual([a["file"] for a in res["amended"]], ["HANDOFF.md"])
        text = p.read_bytes().decode("utf-8")  # must now be valid UTF-8
        self.assertEqual(text.count("## A"), 1)

    def test_null_bytes_are_stripped(self):
        p = self._write("CLAUDE.md", b"## A\nhi\x00\n")
        memory_sync.audit_and_reconcile_memories(self.root, apply_fixes=True)
        self.assertNotIn(b"\x00", p.read_bytes())

    def test_missing_path_reported_existing_path_not(self):
        self._write("REPO_MAP.md", b"see `src/real.py` and `src/gone.py` and `src/glob*.py`\n")
        self._write("src/real.py", b"")
        res = memory_sync.audit_and_reconcile_memories(self.root)
        details = [f["detail"] for f in res["findings"] if f["kind"] == "missing_path"]
        self.assertEqual(len(details), 1)
        self.assertIn("src/gone.py", details[0])

    def test_clean_file_is_untouched_even_with_apply(self):
        body = b"## A\nfine\n"
        p = self._write("GEMINI.md", body)
        res = memory_sync.audit_and_reconcile_memories(self.root, apply_fixes=True)
        self.assertEqual((res["findings"], res["amended"]), ([], []))
        self.assertEqual(p.read_bytes(), body)

    def test_bad_root(self):
        self.assertFalse(memory_sync.audit_and_reconcile_memories("/nonexistent-xyz")["ok"])


class RootTests(unittest.TestCase):
    def test_find_repo_root_walks_up(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".git").mkdir()
            deep = Path(d) / "a" / "b"
            deep.mkdir(parents=True)
            self.assertEqual(memory_sync.find_repo_root(str(deep)), str(Path(d).resolve()))


if __name__ == "__main__":
    unittest.main()
