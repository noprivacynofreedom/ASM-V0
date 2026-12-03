"""When a save answers with a reply the page never had, the page shows it and keeps it."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path


class PageTakesRestoredReplies(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "needs Node to run the page script")
    def test_the_page_takes_the_reply(self):
        run = subprocess.run([shutil.which("node"), str(Path(__file__).with_name("page_take_restored.cjs"))],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr[-800:])
        for check, passed in json.loads(run.stdout).items():
            self.assertIs(passed, True, check)


if __name__ == "__main__":
    unittest.main()
