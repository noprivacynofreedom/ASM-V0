"""Test rounds in the Test Suite: a pass carries forward, marks live in the data folder, history stays."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ATLAS = Path(__file__).resolve().parent.parent / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(ATLAS))
import testboard  # noqa: E402


def card(cid, title=None):
    return {"id": cid, "area": "Chat", "title": title or cid, "how": "Do " + cid}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="atlas-testboard-")
        self.addCleanup(self._tmp.cleanup)
        self.data = Path(self._tmp.name, "data")
        self.defs = Path(self._tmp.name, "defs")
        (self.defs / "rounds").mkdir(parents=True)

    def ship(self, number, **round_):
        body = {"id": f"r{number}", "name": f"Update {number}", "build": f"build{number}", "date": "2026-12-02"}
        body.update(round_)
        (self.defs / "rounds" / f"{number:03d}.json").write_text(json.dumps(body), encoding="utf-8")

    def cards(self, round_id):
        view = next(r for r in testboard.board(self.data, self.defs)["rounds"] if r["id"] == round_id)
        return {c["id"]: c for c in view["cards"]}

    def mark(self, round_id, cid, state, note=None):
        testboard.mark(self.data, round_id, cid, state, note, def_dir=self.defs)

    def seed_two(self):
        self.ship(1, cards=[card("a"), card("b"), card("c")], recorded={"works": ["a", "b"]})
        self.ship(2, cards=[card("n")], changed=["b"])


class CarryForward(Base):
    def test_new_round_asks_only_new_not_passed_and_changed(self):
        self.seed_two()
        got = self.cards("r2")
        self.assertEqual({i for i, c in got.items() if c["group"] == "ask"}, {"b", "c", "n"})
        self.assertEqual((got["a"]["group"], got["a"]["state"], got["a"]["passed_build"]), ("passed", "passed", "build1"))
        self.assertEqual((got["b"]["why"], got["c"]["why"], got["n"]["why"]), ("changed", "not_ticked", "new"))

    def test_recorded_round_does_not_call_a_missing_tick_broken(self):
        self.seed_two()
        got = self.cards("r1")
        self.assertEqual([got[i]["state"] for i in "abc"], ["works", "works", "not_ticked"])

    def test_works_broken_untested_stay_apart_and_only_works_carries(self):
        self.seed_two()
        self.mark("r2", "b", "works")
        self.mark("r2", "c", "broken", "no card shows")
        self.assertEqual([self.cards("r2")[i]["state"] for i in "bcn"], ["works", "broken", "untested"])
        self.assertEqual(self.cards("r2")["c"]["note"], "no card shows")
        self.ship(3)
        got = self.cards("r3")
        self.assertEqual((got["b"]["group"], got["b"]["passed_build"]), ("passed", "build2"))
        self.assertEqual((got["a"]["group"], got["a"]["passed_build"]), ("passed", "build1"))
        self.assertEqual((got["c"]["group"], got["c"]["why"], got["n"]["group"]), ("ask", "broken", "ask"))
        # history of the earlier round is unchanged by the new one
        self.assertEqual([self.cards("r2")[i]["state"] for i in "abcn"], ["passed", "works", "broken", "untested"])

    def test_a_change_that_was_not_retested_stays_asked(self):
        self.seed_two()
        self.ship(3)
        self.assertEqual((self.cards("r3")["b"]["group"], self.cards("r3")["b"]["why"]), ("ask", "changed"))

    def test_reopen_a_pass_then_take_it_back(self):
        self.seed_two()
        self.mark("r2", "a", "untested")
        got = self.cards("r2")["a"]
        self.assertEqual((got["group"], got["state"], got["can_clear"]), ("ask", "untested", True))
        self.mark("r2", "a", "clear")
        self.assertEqual(self.cards("r2")["a"]["group"], "passed")
        self.mark("r2", "a", "untested")
        self.ship(3)
        self.assertEqual(self.cards("r3")["a"]["group"], "ask")

    def test_removed_card_leaves_later_rounds_only(self):
        self.seed_two()
        self.ship(3, removed=["c"])
        self.assertNotIn("c", self.cards("r3"))
        self.assertIn("c", self.cards("r2"))


class Marks(Base):
    def test_marks_live_in_the_data_folder_and_survive_a_new_shipment(self):
        self.seed_two()
        self.mark("r2", "n", "works")
        path = self.data / "testboard-marks.json"
        self.assertTrue(path.is_file())
        before = path.read_bytes()
        self.ship(3, cards=[card("z")])  # what an update or reinstall does: only shipped files change
        testboard.board(self.data, self.defs)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.cards("r2")["n"]["state"], "works")
        self.assertEqual(list(self.data.glob("*.tmp")), [])

    def test_damaged_marks_file_is_never_overwritten(self):
        self.seed_two()
        self.data.mkdir()
        path = self.data / "testboard-marks.json"
        path.write_text("{half a file", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.mark("r2", "n", "works")
        with self.assertRaises(ValueError):
            testboard.board(self.data, self.defs)
        self.assertEqual(path.read_text(encoding="utf-8"), "{half a file")

    def test_only_the_open_round_takes_marks(self):
        self.seed_two()
        self.assertEqual(testboard.board(self.data, self.defs)["open_round"], "r2")
        for bad in (("r1", "c", "works"), ("r2", "nope", "works"), ("r2", "n", "maybe")):
            with self.assertRaises(ValueError):
                self.mark(*bad)

    def test_a_note_survives_a_wrong_click(self):
        self.seed_two()
        self.mark("r2", "n", "broken", "blank frame")
        self.mark("r2", "n", "works")
        self.assertEqual(self.cards("r2")["n"]["note"], "")
        self.mark("r2", "n", "broken")
        self.assertEqual(self.cards("r2")["n"]["note"], "blank frame")


class SubmitAndExport(Base):
    def test_latest_submitted_round(self):
        self.seed_two()
        first = testboard.latest(self.data, self.defs)  # nothing submitted here yet: the recorded round
        self.assertEqual((first["round_id"], first["counts"]["works"], first["counts"]["not_ticked"]), ("r1", 2, 1))
        self.mark("r2", "c", "broken", "still broken")
        testboard.submit(self.data, "r2", "slow today", def_dir=self.defs)
        got = testboard.latest(self.data, self.defs)
        self.assertEqual((got["round_id"], got["build"], got["note"]), ("r2", "build2", "slow today"))
        self.assertEqual(got["counts"], {"works": 0, "broken": 1, "untested": 2, "passed": 1,
                                         "covered": 0, "not_ticked": 0})
        row = next(c for c in got["cards"] if c["id"] == "c")
        self.assertEqual((row["state"], row["note"]), ("broken", "still broken"))
        # the log of a submission does not change when the card changes afterwards
        self.mark("r2", "c", "works")
        self.assertEqual(testboard.latest(self.data, self.defs), got)

    def test_export_writes_a_copy_and_never_replaces_one(self):
        self.seed_two()
        self.mark("r2", "n", "works")
        a = Path(testboard.export(self.data, self.defs))
        b = Path(testboard.export(self.data, self.defs))
        self.assertNotEqual(a, b)
        self.assertEqual(a.parent, self.data / "exports")
        body = json.loads(a.read_text(encoding="utf-8"))
        self.assertEqual([r["id"] for r in body["rounds"]], ["r1", "r2"])
        self.assertIn("submissions", body)


class Coverage(Base):
    def put(self, text):
        (self.defs / "coverage.json").write_text(text, encoding="utf-8")

    def test_missing_or_damaged_file_changes_nothing(self):
        self.seed_two()
        self.assertIsNone(self.cards("r2")["n"]["coverage"])
        self.put("[not json")
        self.assertIsNone(self.cards("r2")["n"]["coverage"])

    def test_full_cover_is_not_asked_and_part_cover_is(self):
        self.seed_two()
        self.put(json.dumps({
            "n": {"level": "full", "tests": ["atlas-rust-desktop/validation-tests/test_x.py"], "left_by_hand": ""},
            "c": {"level": "part", "tests": [], "left_by_hand": "the colour"},
            "a": {"level": "full", "tests": []}}))
        got = self.cards("r2")
        self.assertEqual((got["n"]["group"], got["n"]["state"]), ("covered", "covered"))
        self.assertEqual((got["c"]["group"], got["c"]["coverage"]["left_by_hand"]), ("ask", "the colour"))
        self.assertEqual(got["a"]["group"], "passed")  # a real pass wins over cover
        self.mark("r2", "n", "untested")  # "test anyway"
        self.assertEqual(self.cards("r2")["n"]["group"], "ask")
        self.assertTrue(self.cards("r2")["n"]["can_clear"])

    def test_cover_is_not_a_pass(self):
        self.seed_two()
        self.put(json.dumps({"n": {"level": "full"}}))
        self.ship(3)
        (self.defs / "coverage.json").unlink()
        self.assertEqual(self.cards("r3")["n"]["group"], "ask")


if __name__ == "__main__":
    unittest.main()
