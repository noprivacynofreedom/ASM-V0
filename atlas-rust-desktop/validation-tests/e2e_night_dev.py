"""Night dev in a real browser, from Start to the user's repository.

One real night runs through the real server and the real panel, with a scripted model server in place of
llama-swap: ready check -> Start -> gates -> package -> Approve (two presses) -> Build update (tests run again)
-> the shown get_update.py line is run -> the change is in the user's branch.
Also: a missing model name blocks Start and the panel says what to do; the page never scrolls and the dialog fits
at desktop and phone width at display scale 1, 1.25 and 1.5; keyboard focus shows; reduced motion is respected.

Skips when Playwright or git is missing. Run: python atlas-rust-desktop/validation-tests/e2e_night_dev.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ATLAS = HERE.parent / "src-tauri" / "resources" / "atlas"
ROOT = HERE.parent.parent
APP_DIR = "atlas-rust-desktop/src-tauri/resources/atlas"
TESTS_DIR = "atlas-rust-desktop/validation-tests"
APP_PORT, MODEL_PORT = 18441, 18442
BASE = f"http://127.0.0.1:{APP_PORT}"

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

PLAN = f"FILES: {APP_DIR}/calc.py {TESTS_DIR}/test_calc_sub.py\nPLAN: add a subtract function and a test for it\nRISK: none"
PATCH = (f"FILE: {APP_DIR}/calc.py\n<<<<<<< SEARCH\n    return a + b\n=======\n    return a + b\n\n\n"
         "def sub(a, b):\n    return a - b\n>>>>>>> REPLACE\n"
         f"FILE: {TESTS_DIR}/test_calc_sub.py\n<<<<<<< SEARCH\n=======\nimport os\nimport sys\nimport unittest\n\n"
         "sys.path.insert(0, os.getcwd())\nimport calc\n\n\nclass T(unittest.TestCase):\n    def test_sub(self):\n"
         "        self.assertEqual(calc.sub(5, 3), 2)\n>>>>>>> REPLACE\n")
REVIEW = "It does the task, it is small and it has a test.\nVERDICT: KEEP"


class ScriptedModels(BaseHTTPRequestHandler):
    """Stands in for llama-swap: three model names, and one fixed answer per night dev phase."""

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/models":
            return self._json(200, {"data": [{"id": "tasks"}, {"id": "coder"}, {"id": "mentor"}]})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        text = " ".join(str(m.get("content", "")) for m in req.get("messages") or [])
        answer = PLAN if "You improve the Atlas Chat app" in text else PATCH if "You write ONE small patch" in text else REVIEW
        if not req.get("stream"):
            return self._json(200, {"choices": [{"message": {"role": "assistant", "content": answer}}]})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for piece in (answer[:40], answer[40:]):
            self.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"content": piece}}]}).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


def git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
                          cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def api(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, headers={"Content-Type": "application/json"} if data else {},
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


@unittest.skipIf(sync_playwright is None, "playwright not installed")
@unittest.skipIf(shutil.which("git") is None, "git is not installed")
class NightDevPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="atlas-nd-e2e-")
        cls.data, cls.repo = Path(cls.tmp, "data"), Path(cls.tmp, "user_repo")
        # The user's repository: a tiny desktop app with one module, one test and the bundle check.
        (cls.repo / APP_DIR).mkdir(parents=True)
        (cls.repo / TESTS_DIR).mkdir(parents=True)
        (cls.repo / "atlas-rust-desktop/src-tauri/tauri.conf.json").write_text("{}\n")
        (cls.repo / APP_DIR / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (cls.repo / TESTS_DIR / "test_calc.py").write_text(
            "import os\nimport sys\nimport unittest\n\nsys.path.insert(0, os.getcwd())\nimport calc\n\n\n"
            "class T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 2), 4)\n")
        (cls.repo / "check-bundle.py").write_text("print('Bundle check passed')\n")
        git("init", "-q", "-b", "my-app-branch", cwd=cls.repo)
        git("add", "-A", cwd=cls.repo)
        git("commit", "-q", "-m", "base", cwd=cls.repo)
        hd = cls.data / "headless-dev"
        hd.mkdir(parents=True)
        (cls.data / "settings.json").write_text(json.dumps(
            {"server_port": APP_PORT, "upstream_port": MODEL_PORT, "embedding_model": "", "mcp_auto_tools": False}))
        (hd / "settings.json").write_text(json.dumps({"repo": str(cls.repo), "idle_minutes": 0, "max_cycles": 1}))
        (hd / "backlog.json").write_text(json.dumps([{"id": "sub1", "title": "Add a subtract function to calc.py",
                                                      "detail": "", "source": "added by the user", "status": "open", "attempts": 0}]))
        cls.models = ThreadingHTTPServer(("127.0.0.1", MODEL_PORT), ScriptedModels)
        threading.Thread(target=cls.models.serve_forever, daemon=True).start()
        env = dict(os.environ, ATLAS_DATA_DIR=str(cls.data), ATLAS_OBSERVABILITY_DB=str(cls.data / "o.sqlite3"))
        env.pop("ATLAS_DEV_REPO", None)
        cls.proc = subprocess.Popen([sys.executable, "server.py"], cwd=ATLAS, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(150):
            try:
                urllib.request.urlopen(BASE + "/", timeout=1)
                break
            except OSError:
                time.sleep(0.2)
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.proc.terminate()
        cls.proc.wait(10)
        cls.models.shutdown()
        cls.models.server_close()
        shutil.rmtree(cls.tmp, onexc=lambda fn, p, _e: (os.chmod(p, 0o700), fn(p)))

    def open_panel(self, width=1400, height=900, scale=1.0, **ctx):
        page = self.browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=scale, **ctx)
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.goto(BASE + "/")
        page.wait_for_function("/NIGHT DEV \\/\\/ /.test(document.querySelector('#nightBtn')?.textContent || '')")
        page.focus("#nightBtn")
        page.keyboard.press("Enter")
        page.wait_for_function("document.querySelector('#nightDlg').open && document.querySelectorAll('#ndChecks li .badge').length >= 6")
        return page

    def shot(self, page, name):
        """SHOT=<folder> saves screenshots for a look by eye."""
        if os.environ.get("SHOT"):
            page.screenshot(path=os.path.join(os.environ["SHOT"], name + ".png"))

    def test_1_one_night_from_start_to_the_users_branch(self):
        page = self.open_panel()
        self.shot(page, "night-ready-check")
        # Ready check: every line is OK, so Start is enabled and holds the focus.
        marks = page.eval_on_selector_all("#ndChecks li .badge", "els => els.map(e => e.textContent)")
        self.assertEqual(marks, ["OK"] * 6, page.inner_text("#ndChecks"))
        page.wait_for_function("document.activeElement?.id === 'ndStart'")
        self.assertFalse(page.is_disabled("#ndStart"))
        self.assertTrue(page.is_disabled("#ndBuild"))
        # Start by keyboard. The night copies the repo, runs the tests, then one cycle with five gates.
        page.keyboard.press("Enter")
        page.wait_for_function("document.querySelector('#ndState').textContent !== 'OFF'", timeout=20000)
        page.wait_for_function("document.querySelector('#ndState').textContent === 'OFF' && "
                               "document.querySelectorAll('#ndResults li').length === 1", timeout=180000)
        self.assertIn("PACKAGE", page.inner_text("#ndResults"))
        self.assertIn("1 package(s) passed every gate", page.inner_text("#ndNightSum"))
        self.assertEqual(page.inner_text("#ndNightH"), "LAST NIGHT")
        chips = page.eval_on_selector_all("#ndPkgs li:first-child .badge.ok", "els => els.map(e => e.textContent)")
        self.assertEqual([c for c in chips if c.startswith("PASS")],
                         ["PASS Edit rules", "PASS Syntax", "PASS New test", "PASS All tests", "PASS Review"])
        self.assertIn("1 TO REVIEW", page.inner_text("#nightBtn"))
        page.click("#ndPkgs button[data-do=patch]")
        page.wait_for_function("/def sub/.test(document.querySelector('#ndReport').textContent)")
        # Approve takes two presses. After the first one nothing is decided yet.
        pid = api("/api/headless/status")["packages"][0]["id"]
        page.click("#ndPkgs button[data-do=approve]")
        page.wait_for_function("document.querySelector('#ndPkgs button[data-do=approve]')?.textContent === 'Confirm approve'")
        self.assertEqual(page.evaluate("document.activeElement?.dataset.do"), "approve")  # focus stays on the button
        self.assertEqual(api("/api/headless/status")["packages"][0]["status"], "ready")
        page.keyboard.press("Enter")
        page.wait_for_function("/approved/.test(document.querySelector('#ndPkgs').textContent)")
        # Build update: the tests run again on the approved package, then the panel shows one line to run.
        page.wait_for_function("!document.querySelector('#ndBuild').disabled && document.activeElement?.id === 'ndBuild'")
        head_before = git("rev-parse", "HEAD", cwd=self.repo)
        page.keyboard.press("Enter")
        page.wait_for_function("/get_update\\.py --from/.test(document.querySelector('#ndUpCmd').textContent)", timeout=180000)
        self.assertIn("all tests passed", page.inner_text("#ndUpState"))
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo), head_before)  # the app did not touch the user's repo
        self.assertEqual(git("branch", "--list", cwd=self.repo).replace("* ", ""), "my-app-branch")
        up = api("/api/headless/status")["update"]
        self.assertEqual(page.inner_text("#ndUpCmd"), up["command"])
        self.assertEqual([p["id"] for p in up["packages"]], [pid])
        # The user runs the shown line (get_update.py from this repo). His branch moves forward and holds the change.
        sandbox = up["command"].split('"')[1]
        run = subprocess.run([sys.executable, str(ROOT / "get_update.py"), "--from", sandbox, up["branch"], "--yes"],
                             cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD", cwd=self.repo), "my-app-branch")
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo), up["commit"])
        self.assertIn("def sub", (self.repo / APP_DIR / "calc.py").read_text())
        self.assertTrue((self.repo / TESTS_DIR / "test_calc_sub.py").is_file())
        self.shot(page, "night-after-update")
        # Esc closes the panel and the focus goes back to the header button.
        page.keyboard.press("Escape")
        page.wait_for_function("!document.querySelector('#nightDlg').open && document.activeElement?.id === 'nightBtn'")
        self.assertNotIn("TO REVIEW", page.inner_text("#nightBtn"))
        self.assertEqual(self.errors, [])
        page.close()

    def test_2_a_missing_model_blocks_start_until_it_is_fixed(self):
        api("/api/headless/settings", {"review_model": "no-such-model"})
        api("/api/headless/backlog", {"title": "Add a multiply function to calc.py"})  # so only the model is wrong
        try:
            page = self.open_panel()
            page.wait_for_function("/no-such-model/.test(document.querySelector('#ndChecks').textContent)")
            self.assertEqual(page.eval_on_selector_all("#ndChecks li .badge.err", "els => els.length"), 1)
            self.assertIn("What to do:", page.inner_text("#ndChecks"))
            self.assertTrue(page.is_disabled("#ndStart"))
            # Fix it in Settings with the keyboard only; the ready check runs again and Start opens.
            page.focus("#ndSettings summary")
            page.keyboard.press("Enter")
            page.fill("#ndBudget input[name=review_model]", "mentor")
            page.press("#ndBudget input[name=review_model]", "Enter")
            page.wait_for_function("!document.querySelector('#ndStart').disabled", timeout=15000)
            self.assertNotIn("FIX", page.inner_text("#ndChecks"))
            self.assertEqual(self.errors, [])
            page.close()
        finally:
            api("/api/headless/settings", {"review_model": "mentor"})

    def test_3_page_never_scrolls_and_the_dialog_fits(self):
        for width, height in ((1400, 900), (390, 800)):
            for scale in (1.0, 1.25, 1.5):
                with self.subTest(width=width, scale=scale):
                    page = self.open_panel(width, height, scale)
                    r = page.evaluate("""() => { const s = document.scrollingElement, d = document.querySelector('#nightDlg').getBoundingClientRect(),
                        b = document.querySelector('#nightDlg .nd-body'), cols = getComputedStyle(b).gridTemplateColumns.split(' ').length;
                        return {sh: s.scrollHeight, ch: s.clientHeight, sw: s.scrollWidth, cw: s.clientWidth, top: d.top, bottom: d.bottom,
                                left: d.left, right: d.right, h: innerHeight, w: innerWidth, sideways: b.scrollWidth > b.clientWidth, cols}; }""")
                    self.assertEqual(r["sh"], r["ch"], r)          # CLAUDE.md section 8
                    self.assertLessEqual(r["sw"], r["cw"], r)
                    self.assertTrue(r["top"] >= 0 and r["bottom"] <= r["h"] and r["left"] >= 0 and r["right"] <= r["w"], r)
                    self.assertFalse(r["sideways"], r)
                    self.assertEqual(r["cols"], 1 if width < 720 else 2, r)
                    page.keyboard.press("Tab")
                    ring = page.evaluate("(() => { const cs = getComputedStyle(document.activeElement); return cs.outlineStyle + ' ' + cs.outlineWidth; })()")
                    self.assertFalse(ring.startswith("none"), ring)  # visible keyboard focus
                    self.shot(page, f"night-{width}-x{scale}")
                    self.assertEqual(self.errors, [])
                    page.close()

    def test_4_reduced_motion_stops_the_blinking_phase(self):
        page = self.open_panel(reduced_motion="reduce")
        name = page.evaluate("""() => { const li = document.createElement('li'); li.dataset.s = 'now';
            const ol = document.querySelector('#ndPhases'); ol.hidden = false; ol.appendChild(li); return getComputedStyle(li).animationName; }""")
        self.assertEqual(name, "none")
        page.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
