"""Item 15: the top LLAMA-SWAP tab of the desktop shell has a Swarm Board tab.

The tab is a React page (llamaswap/SwarmBoardPanel.tsx) that reads the bot logs from hw_proxy (:8091). The shell
is another origin, so hw_proxy must answer it with a CORS header, and only pages of this PC.
The page itself is proved by e2e_shell_swarm_board.mjs (headless browser, faked Atlas).
"""
import importlib.util
import json
import pathlib
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
ATLAS = ROOT / "src-tauri" / "resources" / "atlas"
LS = ROOT / "src" / "features" / "llamaswap"


def load_proxy():
    spec = importlib.util.spec_from_file_location("hw_proxy_swarm_board_test", ATLAS / "hw_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class HwProxyCors(unittest.TestCase):
    def setUp(self):
        self.hw = load_proxy()
        body = json.dumps({"runs": []}).encode()
        patcher = mock.patch.object(self.hw, "atlas_route", return_value=(200, "application/json", body))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.hw._handler("127.0.0.1", 1))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, origin=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.server.server_address[1]}/__atlas/bot-logs.json")
        if origin:
            req.add_header("Origin", origin)
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.headers.get("Access-Control-Allow-Origin"), json.loads(res.read())

    def test_the_desktop_shell_and_local_pages_may_read_the_logs(self):
        for origin in ("http://tauri.localhost", "http://127.0.0.1:8090", "http://localhost:1420"):
            self.assertEqual(self.get(origin)[0], origin, origin)

    def test_another_site_gets_no_header(self):
        self.assertIsNone(self.get("https://evil.example")[0])
        self.assertIsNone(self.get("http://127.0.0.1.evil.example")[0])

    def test_a_request_without_origin_gets_no_header_and_the_data(self):
        allow, data = self.get()
        self.assertIsNone(allow)
        self.assertEqual(data, {"runs": []})


class SwarmBoardTab(unittest.TestCase):
    app = (LS / "App.tsx").read_text(encoding="utf-8")
    panel = (LS / "SwarmBoardPanel.tsx").read_text(encoding="utf-8")
    shell = (ROOT / "src" / "App.tsx").read_text(encoding="utf-8")

    def test_the_tab_is_in_the_llama_swap_page(self):
        self.assertIn("{ id: 'swarm', label: 'Swarm Board'", self.app)
        self.assertIn("tab === 'swarm' && <SwarmBoardPanel", self.app)

    def test_the_board_reads_the_same_data_as_the_chat_page_board(self):
        self.assertIn("http://127.0.0.1:8091/__atlas/bot-logs.json", self.panel)
        for part in ("Show all logs", "Open Chat", "Live and open", "Problems", "Archive", "ago(ts: number"):
            self.assertIn(part, self.panel)

    def test_open_chat_reaches_the_chat_page_with_the_run(self):
        self.assertIn("LlamaSwapApp onOpenChat={openChatById}", self.shell)
        self.assertIn("run_id: runId || ''", self.shell)


if __name__ == "__main__":
    unittest.main()
