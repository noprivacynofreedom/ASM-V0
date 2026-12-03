"""Start backend must find the hexstrike-ai clone, also from a build folder that is a git worktree."""
import importlib.util
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

SERVE = pathlib.Path(__file__).resolve().parents[1] / "tools" / "hexstrike" / "hexstrike_serve.py"


def load():
    spec = importlib.util.spec_from_file_location("hexstrike_serve_under_test", SERVE)
    mod = importlib.util.module_from_spec(spec)
    # The server imports psutil at the top, but finding the clone never uses it. CI has no psutil.
    try:
        import psutil  # noqa: F401
        stubs = {}
    except ImportError:
        stubs = {"psutil": mock.MagicMock()}
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(mod)
    return mod


class FindCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.serve = load()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name).resolve()
        self.main, self.build = root / "main", root / "build"
        self.script = self.build / "tools" / "hexstrike_serve.py"
        self.script.parent.mkdir(parents=True)
        (self.build / "hexstrike-ai").mkdir()  # the empty submodule placeholder
        (self.main / "hexstrike-ai").mkdir(parents=True)
        (self.main / "hexstrike-ai" / "hexstrike_server.py").write_text("", encoding="utf-8")
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HEXSTRIKE_DIR", None)

    def link_worktree(self):
        gitdir = self.main / ".git" / "worktrees" / "build"
        (self.build / ".git").write_text("gitdir: %s\n" % gitdir.as_posix(), encoding="utf-8")

    def test_a_worktree_build_uses_the_main_folders_clone(self):
        self.link_worktree()
        self.assertEqual(self.serve.find_checkout(self.script), self.main / "hexstrike-ai")

    def test_a_clone_beside_the_build_wins(self):
        self.link_worktree()
        (self.build / "hexstrike-ai" / "hexstrike_server.py").write_text("", encoding="utf-8")
        self.assertEqual(self.serve.find_checkout(self.script), self.build / "hexstrike-ai")

    def test_the_setting_wins(self):
        os.environ["HEXSTRIKE_DIR"] = str(self.main / "elsewhere")
        self.assertEqual(self.serve.find_checkout(self.script), self.main / "elsewhere")

    def test_no_clone_anywhere_gives_none(self):
        self.assertIsNone(self.serve.find_checkout(self.script))


if __name__ == "__main__":
    unittest.main()
