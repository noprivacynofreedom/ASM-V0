"""Contracts for Swarm-only bot classification, roster modal, and Worker Inspector drawer."""
import re
import unittest
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas" / "index.html").read_text(encoding="utf-8")


@unittest.skip("Worker Inspector UI was intentionally dropped in the index.html redesign (confirmed 2026-11-30); kept as the contract if it is ever rebuilt")
class WorkerInspectorTests(unittest.TestCase):
    def test_swarm_only_classification_and_editor_checkbox(self):
        self.assertIn('id="fSwarmOnly"', HTML)
        self.assertIn("Swarm-only worker (hide from chat sidebar)", HTML)
        self.assertIn("const isDefaultSwarmBot =", HTML)
        self.assertRegex(HTML, r'name:"Agent planner"[^}]*swarmOnly:true')
        self.assertRegex(HTML, r'name:"10x: SDE"[^}]*swarmOnly:true')
        self.assertRegex(HTML, r'name:"10x: QA Engineer"[^}]*swarmOnly:true')
        self.assertIn("const shown = S.bots.filter(b => !b.swarmOnly);", HTML)

    def test_swarm_roster_button_and_modal(self):
        self.assertIn('id="swarmRosterBtn"', HTML)
        self.assertIn('id="swarmRosterDlg"', HTML)
        self.assertIn("SWARM WORKERS (", HTML)
        self.assertIn("function renderSwarmRoster(", HTML)
        self.assertIn("function openEditor(target)", HTML)

    def test_worker_inspector_drawer_and_toggle(self):
        self.assertIn('id="workerInspectorBtn"', HTML)
        self.assertIn("WORKERS // LIVE", HTML)
        self.assertIn('id="workerInspector"', HTML)
        self.assertIn('id="workerInspectorPills"', HTML)
        self.assertIn('id="workerInspectorBody"', HTML)
        self.assertIn("function openWorkerInspector(", HTML)
        self.assertIn("function closeWorkerInspector(", HTML)
        # Page-never-scrolls: drawer must be flex column with min-height:0 and internal overflow
        self.assertRegex(HTML, r"#workerInspector\{[^}]*flex:0 0 340px[^}]*min-height:0[^}]*overflow:hidden")
        self.assertRegex(HTML, r"\.wi-body\{[^}]*flex:1[^}]*min-height:0[^}]*overflow:auto")

    def test_compact_collapsed_chips_in_main_log(self):
        self.assertIn("msg-inspect-chip", HTML)
        self.assertIn("openWorkerInspector(", HTML)
        self.assertIn("swarm-tl-collapse", HTML)


if __name__ == "__main__":
    unittest.main()
