"""Items 18, 19 and 20: the IED tab bar of the desktop shell.

Source checks for CI. The colours and names as the browser shows them are checked by e2e_shell_ied_colours.mjs.
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CTF = ROOT / "src" / "features" / "ctf"
APP = (CTF / "App.tsx").read_text(encoding="utf-8")
NAV = (CTF / "components" / "IedNav.tsx").read_text(encoding="utf-8")
ARCHIVE = (CTF / "components" / "ArchiveExplorerView.tsx").read_text(encoding="utf-8")
LEARNING = (CTF / "components" / "CurriculumView.tsx").read_text(encoding="utf-8")
THEME = (ROOT / "src" / "atlas-web-theme.css").read_text(encoding="utf-8")


class ImportButton(unittest.TestCase):
    def test_the_top_bar_has_no_import_button_on_every_page(self):
        self.assertNotIn("Import Nightmare.zip", APP)
        self.assertNotIn("fileInputRef", APP)
        self.assertNotIn('accept=".zip"', APP)

    def test_the_knowledge_page_has_it_under_a_name_that_says_what_it_does(self):
        self.assertIn("Import to archive", ARCHIVE)
        self.assertNotIn("Upload .zip", ARCHIVE)
        self.assertIn("onImportZipFile(f)", ARCHIVE)  # still wired


class TabNames(unittest.TestCase):
    def test_tabs_read_learning_and_knowledge_but_keep_their_ids(self):
        self.assertIn("{ id: 'curriculum', label: 'Learning' }", NAV)
        self.assertIn("{ id: 'archive', label: 'Knowledge' }", NAV)
        self.assertNotIn("label: 'Curriculum'", NAV)
        self.assertNotIn("label: 'Archive'", NAV)

    def test_the_page_uses_the_shared_tab_bar(self):
        self.assertIn("<IedNav items={navItems} active={activeView} onSelect={setActiveView} />", APP)
        self.assertIn("buildIedNavItems(", APP)

    def test_text_that_points_at_a_tab_uses_the_new_name(self):
        swarm = (CTF / "components" / "SwarmView.tsx").read_text(encoding="utf-8")
        self.assertNotIn("from Curriculum", swarm)
        self.assertNotIn("Open Archive Explorer", swarm)


class Purple(unittest.TestCase):
    def test_selected_tab_is_purple(self):
        selected = re.search(r"\?\s*'(text-violet[^']*)'", NAV).group(1)
        self.assertIn("border-violet-500", selected)
        self.assertIn("dark:text-violet-300", selected)
        self.assertNotIn("amber", NAV)

    def test_learning_and_knowledge_use_the_app_accent_not_amber(self):
        for name, source in (("CurriculumView", LEARNING), ("ArchiveExplorerView", ARCHIVE)):
            self.assertNotIn("amber", source, name)
        slider = (CTF / "components" / "StackFrameVisualizer.tsx").read_text(encoding="utf-8")
        self.assertIn("accent-violet-500", slider)

    def test_violet_follows_the_atlas_web_accent(self):
        block = THEME[THEME.index('html[data-theme="atlasweb"] .feature-pane {\n  --color-violet-50'):]
        block = block[:block.index("}")]
        self.assertIn("--color-violet-500: var(--aw-accent)", block)
        self.assertIn("--color-violet-600: var(--aw-accent-strong)", block)


if __name__ == "__main__":
    unittest.main()
