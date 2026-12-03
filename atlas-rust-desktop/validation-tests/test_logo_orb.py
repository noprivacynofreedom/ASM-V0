"""The sidebar logo is a live wireframe ball: keyboard reachable, still under reduced motion, idle when hidden."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

CHAT = (Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas" / "index.html").read_text(encoding="utf-8")


class LogoOrb(unittest.TestCase):
    def test_brand_shows_the_ball_in_a_real_button(self):
        brand = re.search(r'<div class="brand">.*', CHAT).group(0)
        self.assertRegex(brand, r'<button type="button" class="mark-fx" id="markFx" aria-label="[^"]+"><canvas id="markOrb" aria-hidden="true"></canvas></button><span class="word">PARRHESIA')

    def test_old_logo_effects_are_gone(self):
        for old in ("mark-glow", "mark-sweep", "markBolts", "atlasBolts", "markSweep"):
            self.assertNotIn(old, CHAT)

    def test_ball_respects_motion_setting_and_hidden_window(self):
        script = CHAT[CHAT.index("(function atlasOrb()"):]
        script = script[:script.index("\n})();")]
        self.assertIn("prefers-reduced-motion: reduce", script)
        self.assertIn("document.hidden", script)
        self.assertIn('localStorage.getItem("atlasLogoFx")', script)

    @unittest.skipUnless(shutil.which("node"), "needs Node to run the logo script")
    def test_reduced_motion_keeps_the_ball_still_whatever_the_mode(self):
        run = subprocess.run([shutil.which("node"), str(Path(__file__).with_name("logo_orb_motion.cjs"))],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr[-800:])
        for check, passed in json.loads(run.stdout).items():
            self.assertIs(passed, True, check)


if __name__ == "__main__":
    unittest.main()
