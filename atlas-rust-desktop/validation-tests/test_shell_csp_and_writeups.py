"""Cards botboard-ages and next-writeup-double (2026-12-03), run in a real headless Chromium.

botboard-ages: the Swarm Board showed "Failed to fetch" because the Tauri CSP did not allow :8091.
next-writeup-double: "Create writeup" was greyed out until a title existed, and nothing said so.

Every request of the page is answered here (context.route): nothing reaches 8080, 8090, 8091 or the internet.
Skips without Playwright, and the writeup test also without node_modules (ATLAS_NODE_MODULES points elsewhere).
"""
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NODE_MODULES = Path(os.environ.get("ATLAS_NODE_MODULES") or ROOT / "node_modules")

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

PAGE_URL = "http://tauri.localhost/"


def _csp():
    return json.loads((ROOT / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))["app"]["security"]["csp"]


def _board_url():
    source = (ROOT / "src" / "features" / "llamaswap" / "SwarmBoardPanel.tsx").read_text(encoding="utf-8")
    return re.search(r"BOT_LOGS_URL = '([^']+)'", source).group(1)


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class InTheBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        try:
            cls.browser = cls.pw.chromium.launch()
        except Exception as exc:
            cls.pw.stop()
            raise unittest.SkipTest(f"no Chromium: {exc}")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def _page(self, body, headers=None):
        context = self.browser.new_context()
        self.addCleanup(context.close)

        def answer(route):
            url = route.request.url
            if url == PAGE_URL:
                return route.fulfill(status=200, content_type="text/html", headers=headers or {}, body=body)
            if "/__atlas/bot-logs.json" in url:
                return route.fulfill(status=200, content_type="application/json", body='{"runs": []}',
                                     headers={"Access-Control-Allow-Origin": "http://tauri.localhost"})
            return route.abort()

        context.route("**/*", answer)
        page = context.new_page()
        page.goto(PAGE_URL)
        return page

    def test_the_shell_csp_lets_the_swarm_board_read_the_bot_logs(self):
        page = self._page("<!doctype html><title>shell</title>", {"Content-Security-Policy": _csp()})
        result = page.evaluate(
            "async url => { try { return (await fetch(url, {cache: 'no-store'})).status; }"
            " catch (e) { return e.message; } }", _board_url())
        self.assertEqual(result, 200)

    def test_create_writeup_is_clickable_and_says_what_is_missing(self):
        node = shutil.which("node")
        if not node or not (NODE_MODULES / "esbuild").is_dir():
            self.skipTest("node_modules is missing (set ATLAS_NODE_MODULES)")
        entry = (
            "import React from 'react'; import { createRoot } from 'react-dom/client';"
            "import { WriteupsView } from './src/features/ctf/components/WriteupsView';"
            "window.saved = [];"
            "createRoot(document.getElementById('root')).render(<WriteupsView uid='u' handle='h' displayName='d'"
            " writeups={[]} challenges={[]} onSave={(w) => { window.saved.push(w.title); }}"
            " onDelete={() => {}} onExportPortfolio={() => {}} />);"
        )
        script = (
            "require(process.env.NODE_PATH + '/esbuild').build({stdin: {contents: process.argv[1], loader: 'tsx',"
            " resolveDir: '.'}, bundle: true, write: false, format: 'iife', jsx: 'automatic',"
            " loader: {'.css': 'empty'}, nodePaths: [process.env.NODE_PATH], logLevel: 'error'})"
            ".then(r => process.stdout.write(r.outputFiles[0].text))"
        )
        bundle = subprocess.run([node, "-e", script, entry], cwd=ROOT, capture_output=True, check=True,
                                encoding="utf-8", env={**os.environ, "NODE_PATH": str(NODE_MODULES)}).stdout
        page = self._page("<!doctype html><meta charset='utf-8'><div id='root'></div>")
        page.add_script_tag(content=bundle)
        page.get_by_role("button", name="New writeup").first.click()
        create = page.get_by_role("button", name="Create writeup")
        self.assertTrue(create.is_enabled(), "greyed out with no word about why")
        create.click()
        self.assertIn("title", page.get_by_role("alert").inner_text().lower())
        self.assertEqual(page.evaluate("document.activeElement.id"), "wu-title")
        self.assertEqual(page.evaluate("window.saved"), [])
        page.fill("#wu-title", "My box")
        self.assertEqual(page.get_by_role("alert").count(), 0)
        create.dblclick()
        page.wait_for_function("window.saved.length > 0")
        self.assertEqual(page.evaluate("window.saved"), ["My box"], "saving twice must make one writeup")


if __name__ == "__main__":
    unittest.main()
