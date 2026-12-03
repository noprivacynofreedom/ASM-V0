"""The library 'remove source' click must survive a failed fetch (BACKLOG P3.3)."""
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas" / "index.html").read_text(encoding="utf-8")


class LibraryRemoveGuard(unittest.TestCase):
    def test_remove_source_fetch_is_in_try_catch(self):
        start = HTML.index("$('#knowledgeItems').addEventListener('click'")
        line = HTML[start:HTML.index("\n", start)]
        self.assertIn("/api/library/delete", line)
        self.assertLess(line.index("try{"), line.index("fetch("))
        self.assertIn("catch", line)


if __name__ == "__main__":
    unittest.main()
