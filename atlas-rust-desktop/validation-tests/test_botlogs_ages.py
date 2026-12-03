"""The llama-swap Swarm Board keeps its "how long ago" times current while the log is unchanged."""
import pathlib
import shutil
import subprocess
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent


class BotLogsAgeTests(unittest.TestCase):
    def test_ages_move_on_a_poll_with_the_same_log(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        proc = subprocess.run([node, str(TESTS_DIR / "test_botlogs_ages.cjs")], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
