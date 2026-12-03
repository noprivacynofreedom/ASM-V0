"""Quality board: no scrollbars or jumpy redraws, benchmark Stop, standalone leaderboard (items 7-9, test round 2026-12-02)."""
import pathlib
import shutil
import subprocess
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent


class QualityBoardUiTests(unittest.TestCase):
    def test_board_scroll_stop_and_leaderboard(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        proc = subprocess.run([node, str(TESTS_DIR / "test_quality_board_ui.cjs")], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=120)
        if proc.returncode == 77:
            self.skipTest("no Playwright browser here")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
