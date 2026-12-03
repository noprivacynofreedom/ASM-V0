"""Items 13 and 14: the remote session inspector on the Operations page of the desktop shell.

Source checks for CI. The behaviour is proved by e2e_shell_operations_viewer.mjs (headless browser, faked
Tauri backend) and by the Rust tests in src-tauri/src/sandbox.rs (cargo test sandbox::).
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "src" / "App.tsx").read_text(encoding="utf-8")
MAIN = (ROOT / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
SANDBOX = (ROOT / "src-tauri" / "src" / "sandbox.rs").read_text(encoding="utf-8")
OPS = APP[APP.index("function OperationsDashboard"):APP.index("export default function App")]


class StartStop(unittest.TestCase):
    def test_commands_are_registered_in_tauri(self):
        handler = MAIN[MAIN.index("tauri::generate_handler!["):]
        handler = handler[:handler.index("])")]
        for command in ("sandbox_status", "sandbox_start", "sandbox_stop"):
            self.assertIn(command, handler)
            self.assertIn("async fn " + command, MAIN)

    def test_buttons_reuse_the_existing_sandbox_not_a_new_vnc_server(self):
        # One container from docker/atlas-coder-sandbox, started with Compose like the autostart does.
        self.assertIn('"compose", "up", "-d"', SANDBOX)
        self.assertNotIn("x11vnc", OPS)
        self.assertNotIn("websockify", OPS)
        self.assertIn("invoke<SandboxReply>('sandbox_start')", OPS)
        self.assertIn("invoke<SandboxReply>('sandbox_stop')", OPS)

    def test_the_page_says_what_really_starts(self):
        for part in ("docker compose up -d", "docker/atlas-coder-sandbox", "not your Windows desktop", "docker compose stop"):
            self.assertIn(part, OPS)

    def test_stop_button_may_stop_a_sandbox_atlas_did_not_start_but_closing_atlas_may_not(self):
        self.assertIn("pub fn stop_now", SANDBOX)
        self.assertIn("pub fn stop(&self", SANDBOX)
        # `stop` (used at exit) still only stops what Atlas started.
        stop = SANDBOX[SANDBOX.index("pub fn stop(&self"):]
        stop = stop[:stop.index("pub fn owns_container")]
        self.assertIn("self.owned.swap(false", stop)

    def test_state_is_asked_on_open_after_actions_and_on_a_slow_timer(self):
        self.assertIn("invoke<SandboxView>('sandbox_status')", OPS)
        self.assertIn("},10000)", OPS)  # each ask runs one docker command: not on the 3 s telemetry poll


class ButtonsWork(unittest.TestCase):
    def test_open_in_window_uses_the_system_browser(self):
        # A Tauri WebView drops window.open(): the button did nothing.
        self.assertNotIn("window.open(", OPS)
        self.assertIn("openExternal(activeUrl)", OPS)
        opener = (ROOT / "src" / "openExternal.ts").read_text(encoding="utf-8")
        self.assertIn("@tauri-apps/plugin-opener", opener)
        self.assertIn("https?:", opener)

    def test_refresh_frame_reloads_the_frame(self):
        self.assertRegex(OPS, r"<iframe key=\{`\$\{mode\}-\$\{refreshTick\}`\}")

    def test_every_button_answers_next_to_itself(self):
        for action in ("saveViewer", "openViewerWindow", "refreshFrame"):
            body = OPS[OPS.index("const " + action):]
            body = body[:body.index(";\n")] if action != "openViewerWindow" else body[:body.index("\n")]
            self.assertIn("setViewerMsg(", body, action)
        self.assertRegex(OPS, r'<p className="node-notice" role="status">\{viewerMsg\}</p>')


if __name__ == "__main__":
    unittest.main()
