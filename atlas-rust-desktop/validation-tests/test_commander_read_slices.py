"""read_workspace_file slices: offsets must advance even when a small model wraps each arg as a dict."""
import importlib.util, os, pathlib, tempfile, unittest
from unittest import mock

SRC = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas" / "src" / "mcp_commander.py"


def load():
    spec = importlib.util.spec_from_file_location("cmd_read_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ReadSliceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve()
        # patch.dict puts both variables back (or removes them) after each test, so no later
        # test sees a workspace path that is already deleted.
        env = mock.patch.dict(os.environ, {"ATLAS_WORKSPACE": str(self.root), "ATLAS_COMMANDER_READONLY": ""})
        env.start()
        self.addCleanup(env.stop)
        self.m = load()
        self.size = self.m.READ_SLICE_BYTES * 2 + 500
        (self.root / "big.py").write_bytes(b"".join(b"%07d\n" % i for i in range(self.size // 8 + 1))[:self.size])

    def read(self, **args):
        return self.m.call_tool("read_workspace_file", args)

    def test_first_slice_names_the_next_offset(self):
        out = self.read(path="big.py")
        self.assertEqual((out["start_byte"], out["end_byte"]), (0, self.m.READ_SLICE_BYTES))
        self.assertFalse(out["eof"])
        self.assertEqual(out["next_offset"], self.m.READ_SLICE_BYTES)

    def test_wrapped_args_still_advance(self):
        step = self.m.READ_SLICE_BYTES
        first = self.read(path={"path": "big.py"}, offset={"offset": 0})
        for offset in ({"offset": step}, {"value": step}, str(step), step):
            out = self.read(path={"path": "big.py"}, offset=offset)
            self.assertEqual(out["start_byte"], step, offset)
            self.assertNotEqual(out["content"], first["content"], offset)

    def test_whole_file_is_reachable_and_ends(self):
        offset, seen, rounds, out = 0, b"", 0, {}
        for _ in range(3):  # bounded: a regression that repeats the first slice must fail, not hang
            out = self.read(path={"path": "big.py"}, offset={"offset": offset})
            seen += out["content"].encode()
            rounds += 1
            if out["eof"]:
                break
            self.assertGreater(out["next_offset"], offset)
            offset = out["next_offset"]
        self.assertTrue(out["eof"], "the third read must reach the end of the file")
        self.assertEqual(rounds, 3)
        self.assertEqual(seen, (self.root / "big.py").read_bytes())

    def test_bad_offset_falls_back_to_start(self):
        self.assertEqual(self.read(path="big.py", offset={"offset": "abc"})["start_byte"], 0)


if __name__ == "__main__":
    unittest.main()
