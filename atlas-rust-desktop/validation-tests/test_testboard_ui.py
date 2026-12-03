"""Runs the browser check of the Test Suite rounds (test_testboard_ui.cjs). Skips without node or Playwright."""
import os
import shutil
import subprocess
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


class TestBoardInBrowser(unittest.TestCase):
    def test_rounds_in_a_real_browser(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        probe = subprocess.run([node, "-e", "require('playwright').chromium.executablePath()"], cwd=HERE,
                               capture_output=True, text=True, timeout=60)
        if probe.returncode != 0:
            self.skipTest("Playwright is not installed here")
        proc = subprocess.run([node, str(HERE / "test_testboard_ui.cjs")], cwd=HERE, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=240, env={**os.environ})
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-1500:])


if __name__ == "__main__":
    unittest.main()
