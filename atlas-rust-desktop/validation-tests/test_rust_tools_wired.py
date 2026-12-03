"""The rust-tools/ demo placeholders are wired into the dashboard and nothing else.

A source check only, same as test_ied_dashboard_kept.py. It does not build or run the binaries:
that needs `cargo build --release` in rust-tools/, done by hand (see its README).
"""
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
CTF = ROOT / "atlas-rust-desktop" / "src" / "features" / "ctf"
MAIN_RS = ROOT / "atlas-rust-desktop" / "src-tauri" / "src" / "main.rs"
RUST_TOOLS = ROOT / "rust-tools"

NAMES = (
    "rust-scan", "rust-msf", "rust-nuclei", "rust-exploit",
    "rust-c2", "rust-ghost", "rust-stealth", "rust-shell",
)


class RustToolsWiredTests(unittest.TestCase):
    @unittest.skip("needs a file that is not part of the public build")
    def test_every_demo_crate_has_a_real_main(self):
        for name in NAMES:
            src = (RUST_TOOLS / name / "src" / "main.rs").read_text(encoding="utf-8")
            self.assertRegex(src, r"\bfn main\(\)", name)

    @unittest.skip("needs a file that is not part of the public build")
    def test_the_workspace_lists_every_demo_crate(self):
        workspace = (RUST_TOOLS / "Cargo.toml").read_text(encoding="utf-8")
        for name in NAMES:
            self.assertIn('"%s"' % name, workspace)

    def test_rust_side_only_runs_the_fixed_allow_list(self):
        src = MAIN_RS.read_text(encoding="utf-8")
        self.assertIn("fn rust_tool_run(", src)
        self.assertIn("rust_tool_run,", src)  # registered in generate_handler!
        allow_list_block = src[src.index("RUST_TOOL_NAMES"):src.index("RUST_TOOL_NAMES") + 400]
        for name in NAMES:
            self.assertIn('"%s"' % name, allow_list_block)

    def test_every_demo_crate_has_a_dashboard_card(self):
        src = (CTF / "data" / "clientTools.tsx").read_text(encoding="utf-8")
        for name in NAMES:
            self.assertRegex(src, r"tool=['\"]%s['\"]" % re.escape(name))
        self.assertIn("category: 'Rust Tools'", src)


if __name__ == "__main__":
    unittest.main()
