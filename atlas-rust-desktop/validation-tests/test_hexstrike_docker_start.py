"""Start backend must not rebuild an up-to-date image, and a failed rebuild must not block the start."""
import contextlib
import io
import pathlib
import tempfile
import unittest
from unittest import mock

from test_hexstrike_find_checkout import load


class Docker:
    """Stands in for subprocess.run. `label` is None for no image, "" for an image with no label."""

    def __init__(self, label=None, build_fails=False):
        self.label, self.build_fails, self.calls = label, build_fails, []

    def __call__(self, command, **_kwargs):
        self.calls.append(command)
        verb, code, out = command[1], 0, ""
        if verb == "image":
            code, out = (1, "") if self.label is None else (0, self.label + "\n")
        elif verb == "build":
            code = int(self.build_fails)
        return mock.Mock(returncode=code, stdout=out)

    def ran(self, verb):
        return [command for command in self.calls if command[1] == verb]


class DockerStartTests(unittest.TestCase):
    def setUp(self):
        self.serve = load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.checkout = pathlib.Path(tmp.name) / "hexstrike-ai"
        self.checkout.mkdir()
        self.server = self.checkout / "hexstrike_server.py"
        self.server.write_text("one", encoding="utf-8")
        (self.checkout / "hexstrike_mcp.py").write_text("two", encoding="utf-8")

    def start(self, docker):
        """Run the launcher. Gives (what sys.exit got, what was printed)."""
        out = io.StringIO()
        with mock.patch.object(self.serve.subprocess, "run", docker), contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as stop:
                self.serve.run_in_docker(self.checkout, 8888)
        return stop.exception.code, out.getvalue()

    def current_label(self):
        docker = Docker()
        self.start(docker)
        build = docker.ran("build")[0]
        return build[build.index("--label") + 1].partition("=")[2]

    def test_no_image_builds_with_a_label_then_runs(self):
        docker = Docker()
        code, _ = self.start(docker)
        self.assertEqual(code, 0)
        self.assertIn("--label", docker.ran("build")[0])
        self.assertEqual(len(docker.ran("run")), 1)

    def test_an_up_to_date_image_runs_without_a_build(self):
        docker = Docker(label=self.current_label())
        code, _ = self.start(docker)
        self.assertEqual(code, 0)
        self.assertEqual(docker.ran("build"), [])
        self.assertEqual(len(docker.ran("run")), 1)

    def test_a_changed_server_file_rebuilds(self):
        label = self.current_label()
        self.server.write_text("changed", encoding="utf-8")
        docker = Docker(label=label)
        self.start(docker)
        self.assertEqual(len(docker.ran("build")), 1)

    def test_a_failed_rebuild_starts_the_old_image_and_says_so(self):
        docker = Docker(label="", build_fails=True)
        code, printed = self.start(docker)
        self.assertEqual(code, 0)
        self.assertEqual(len(docker.ran("run")), 1)
        self.assertIn("WARNING", printed)

    def test_a_failed_first_build_stops_with_the_error(self):
        docker = Docker(build_fails=True)
        code, _ = self.start(docker)
        self.assertIn("build failed", str(code))
        self.assertEqual(docker.ran("run"), [])

    def test_a_moved_file_changes_the_label(self):
        here = self.checkout.parent / "tool"
        (here / "assets-a").mkdir(parents=True)
        (here / "assets-a" / "config.json").write_text("{}", encoding="utf-8")
        before = self.serve.source_hash(here, self.checkout)
        (here / "assets-a").rename(here / "assets-b")
        self.assertNotEqual(self.serve.source_hash(here, self.checkout), before)

    def test_a_name_cannot_pose_as_file_contents(self):
        one, two = self.checkout.parent / "one", self.checkout.parent / "two"
        one.mkdir()
        (one / "a").write_bytes(b"d/x 1 y")
        (two / "a 7 d").mkdir(parents=True)
        (two / "a 7 d" / "x").write_bytes(b"y")
        self.assertNotEqual(self.serve.source_hash(one, self.checkout),
                            self.serve.source_hash(two, self.checkout))

    def test_python_caches_do_not_change_the_label(self):
        here = self.checkout.parent / "tool"
        (here / "__pycache__").mkdir(parents=True)
        (here / "Dockerfile").write_text("FROM x", encoding="utf-8")
        before = self.serve.source_hash(here, self.checkout)
        (here / "__pycache__" / "a.pyc").write_bytes(b"cache")
        self.assertEqual(self.serve.source_hash(here, self.checkout), before)


if __name__ == "__main__":
    unittest.main()
