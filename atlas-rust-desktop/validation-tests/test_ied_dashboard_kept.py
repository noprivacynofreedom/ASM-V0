"""The IED dashboard layout the user asked to keep: do not let a merge drop any part of it.

A source check only. It does not prove the page works; the browser click-through does that.
If a part is removed or renamed on purpose, change this list in the same commit and say why.
"""
import pathlib
import unittest

CTF = pathlib.Path(__file__).resolve().parents[1] / "src" / "features" / "ctf"

INTERACTIVE_TOOLS = (
    "Binary Exploitation Toolkit",
    "Recipe Transformer",
    "Hash Toolkit",
    "Passive OSINT Recon",
    "URL & Parameter Analyzer",
    "CIDR & Scope Builder",
    "Reverse Shell & msfvenom Builder",
    "Payload Polyglot Library",
)


class DashboardKeptTests(unittest.TestCase):
    def test_all_interactive_tools_are_listed(self):
        source = (CTF / "data" / "clientTools.tsx").read_text(encoding="utf-8")
        for name in INTERACTIVE_TOOLS:
            self.assertIn("name: '%s'" % name, source)

    def test_the_header_and_start_controls_are_there(self):
        source = (CTF / "components" / "DashboardView.tsx").read_text(encoding="utf-8")
        for part in ("HexStrike Arsenal", "'Start backend'", "setDockerMode(true)", "setDockerMode(false)",
                     "This PC", "startServer(dockerMode)", "startMsg"):
            self.assertIn(part, source)


if __name__ == "__main__":
    unittest.main()
