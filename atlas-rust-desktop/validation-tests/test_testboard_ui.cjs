// Test rounds in the Test Suite, in a real browser, against the real server with a temporary data folder
// and a temporary round list (the shipped 2026-12-02 round plus one new round and a coverage list).
// Checks: tabs, "Already passed" group, works / broken / untested, notes, reopening a pass, saved after reload,
// submit + the latest-round JSON, history table, closed round is read-only, feature board still works,
// keyboard focus, phone width, and that the page never scrolls.
// Run: NODE_PATH=<folder with playwright>/node_modules node atlas-rust-desktop/validation-tests/test_testboard_ui.cjs
// Optional: SHOT=<folder> saves screenshots.
const { spawn } = require("node:child_process");
const fs = require("node:fs"), os = require("node:os"), path = require("node:path");
const { chromium } = require("playwright");

const ATLAS = path.join(__dirname, "..", "src-tauri", "resources", "atlas");
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-tbui-"));
const data = path.join(tmp, "data"), defs = path.join(tmp, "defs");
fs.mkdirSync(data); fs.mkdirSync(path.join(defs, "rounds"), { recursive: true });
const seedFile = fs.readdirSync(path.join(ATLAS, "testboard", "rounds")).filter((f) => f.endsWith(".json")).sort()[0];
fs.copyFileSync(path.join(ATLAS, "testboard", "rounds", seedFile), path.join(defs, "rounds", seedFile));
const seed = JSON.parse(fs.readFileSync(path.join(defs, "rounds", seedFile), "utf8"));
fs.writeFileSync(path.join(defs, "rounds", "002-test.json"), JSON.stringify({
  id: "2026-12-05-test", name: "Fixes round", build: "abc1234", date: "2026-12-05",
  cards: [{ id: "new-a", area: "Chat", title: "New thing A", how: "Do A and see A." },
          { id: "new-b", area: "Chat", title: "New thing B", how: "Do B." }],
  changed: ["bot-code-review"] }));
fs.writeFileSync(path.join(defs, "coverage.json"), JSON.stringify({
  "new-b": { level: "full", tests: ["atlas-rust-desktop/validation-tests/test_x.py"], left_by_hand: "" },
  "chat-approval": { level: "part", tests: ["atlas-rust-desktop/validation-tests/test_y.py"], left_by_hand: "the look of the card" } }));
const worksN = seed.recorded.works.length, notTicked = seed.cards.length - worksN;

const runner = "import sys\nfrom pathlib import Path\nfrom http.server import ThreadingHTTPServer\nsys.path.insert(0, '.')\n" +
  "import server, testboard\ntestboard.HERE = Path(sys.argv[1])\n" +
  "h = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)\nprint(h.server_address[1], flush=True)\nh.serve_forever()\n";
const py = process.platform === "win32" ? "python" : "python3";
const proc = spawn(py, ["-c", runner, defs], { cwd: ATLAS, stdio: ["ignore", "pipe", "inherit"],
  env: { ...process.env, ATLAS_DATA_DIR: data, ATLAS_OBSERVABILITY_DB: path.join(data, "o.sqlite3"), ATLAS_RUNTIME_ROOT: ATLAS, PYTHONDONTWRITEBYTECODE: "1" } });
process.on("exit", () => proc.kill());
const port = await_port();
function await_port() { return new Promise((res, rej) => { let b = ""; proc.stdout.on("data", (d) => { b += d; const m = b.match(/^(\d+)/m); if (m) res(Number(m[1])); }); proc.on("exit", () => rej(new Error("server did not start"))); }); }

let failed = 0;
const ok = (cond, name, extra) => { if (!cond) failed++; console.log((cond ? "ok   " : "FAIL ") + name + (cond || extra === undefined ? "" : "  " + JSON.stringify(extra))); };

(async () => {
  const base = `http://127.0.0.1:${await port}`;
  const api = async (p, body) => (await fetch(base + p, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {})).json();
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, reducedMotion: "reduce" });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
  const shot = async (name) => { if (process.env.SHOT) await page.screenshot({ path: path.join(process.env.SHOT, name) }); };
  const tab = (text) => page.locator('[role=tab]', { hasText: text });
  const pressed = (cid) => page.locator(`.tb-main[data-cid="${cid}"]`).getAttribute("aria-pressed");
  const settle = () => page.waitForTimeout(250);

  await page.goto(base + "/test-suite");
  await page.waitForSelector('[role=tab]');
  const names = await page.locator('[role=tab]').allTextContents();
  ok(names.length === 4 && names[0] === "Feature board" && names[1].startsWith("Test - Fixes round") && names[2] === "Test - 06d3d960" && names[3] === "History", "tabs", names);
  ok(await tab("Test - Fixes round").getAttribute("aria-selected") === "true", "the new round opens by itself");
  const askN = notTicked + 2;  // not ticked + new-a + changed bot-code-review; new-b is covered
  ok(await page.locator("#roundScroll > .tb-area .tb-card").count() === askN, "only new, changed and not-passed cards are asked", await page.locator("#roundScroll > .tb-area .tb-card").count());
  ok(await page.locator('#roundScroll > .tb-area .tb-card[data-cid="room-ages"]').count() === 0, "a passed card is not asked");
  ok((await page.locator('details[data-group="passed"] > summary').textContent()).includes(`Already passed (${worksN - 1})`), "passed group count");
  ok(await page.locator('details[data-group="passed"]').evaluate((d) => !d.open), "passed group is collapsed");
  ok((await page.locator('details[data-group="covered"] > summary').textContent()).includes("(1)"), "covered group has the fully covered card");
  ok((await page.locator('.tb-card[data-cid="chat-approval"]').textContent()).includes("Still by hand: the look of the card"), "part coverage shows what is left by hand");
  ok((await page.locator('.tb-card[data-cid="bot-code-review"]').textContent()).includes("Changed since it passed"), "changed card says why");
  await shot("tb-round-desktop.png");

  await page.click('details[data-group="passed"] > summary');
  ok((await page.locator('details[data-group="passed"] .tb-card[data-cid="room-ages"]').textContent()).includes("Passed on build 06d3d960"), "passed card shows its build");

  // works, broken + note, untested stay apart
  await page.click('.tb-main[data-cid="new-a"]'); await settle();
  ok(await pressed("new-a") === "true", "click marks works");
  await page.click('.tb-btn[data-act="broken"][data-cid="chat-approval"]'); await settle();
  ok(await page.evaluate(() => document.activeElement && document.activeElement.dataset.fk) === "note:chat-approval", "broken moves focus to its note");
  await page.keyboard.type("no card showed"); await page.keyboard.press("Tab"); await settle();
  let s = await api("/api/testboard");
  const round = s.rounds[1], by = Object.fromEntries(round.cards.map((c) => [c.id, c]));
  ok(by["new-a"].state === "works" && by["chat-approval"].state === "broken" && by["chat-approval"].note === "no card showed" && by["bot-code-review"].state === "untested", "three states are saved apart", [by["new-a"].state, by["chat-approval"].state, by["chat-approval"].note]);

  // re-open a pass, take it back, then re-open and mark works
  await page.click('details[data-group="passed"] .tb-card[data-cid="room-ages"] [data-act="untested"]'); await settle();
  ok(await page.locator('#roundScroll > .tb-area .tb-card[data-cid="room-ages"]').count() === 1, "Test again moves a pass into the asked list");
  ok(await page.evaluate(() => document.activeElement && document.activeElement.dataset.fk) === "main:room-ages", "focus follows the card");
  await page.click('.tb-btn[data-act="clear"][data-cid="room-ages"]'); await settle();
  ok(await page.locator('#roundScroll > .tb-area .tb-card[data-cid="room-ages"]').count() === 0, "Keep earlier pass puts it back");
  ok(await page.locator('details[data-group="passed"]').evaluate((d) => d.open), "the group stayed open");

  // saved across a reload
  await page.reload(); await page.waitForSelector('[role=tab]'); await settle();
  ok(await pressed("new-a") === "true" && await page.inputValue('input[data-note="chat-approval"]') === "no card showed", "marks survive a reload");

  // submit
  await page.fill("#tbRoundNote", "slow today");
  await page.click("#tbSubmit"); await settle();
  ok((await page.textContent("#tbStatus")).includes("Submitted"), "submit says so", await page.textContent("#tbStatus"));
  const latest = await api("/api/testboard/latest");
  ok(latest.round_id === "2026-12-05-test" && latest.build === "abc1234" && latest.note === "slow today" && latest.counts.works === 1 && latest.counts.broken === 1 && latest.cards.find((c) => c.id === "chat-approval").note === "no card showed", "latest submitted round as JSON", latest.counts);
  const marksFile = path.join(data, "testboard-marks.json");
  ok(fs.existsSync(marksFile) && !fs.readdirSync(data).some((f) => f.endsWith(".tmp")), "marks are in the data folder, no temp file left");
  await page.click('#roundBar [data-export]'); await settle();
  ok(/Copy saved: exports\/test-board-/.test(await page.textContent("#tbStatus")) && fs.readdirSync(path.join(data, "exports")).length === 1, "export writes a copy");

  // keyboard: Tab reaches a card with a visible focus ring; F marks broken
  await page.focus('[role=tab][aria-selected="true"]');
  for (let i = 0; i < 6 && !(await page.evaluate(() => document.activeElement.classList.contains("tb-main"))); i++) await page.keyboard.press("Tab");
  const ring = await page.evaluate(() => { const c = getComputedStyle(document.activeElement); return document.activeElement.classList.contains("tb-main") && c.outlineStyle !== "none" && parseFloat(c.outlineWidth) >= 2; });
  ok(ring, "Tab reaches a card and its focus ring is visible");
  await page.focus('.tb-main[data-cid="bot-code-review"]');
  await page.keyboard.press("f"); await settle();
  ok(await page.locator('.tb-btn[data-act="broken"][data-cid="bot-code-review"]').getAttribute("aria-pressed") === "true", "F marks the focused card broken");
  await page.keyboard.press("Tab"); await page.keyboard.type("x"); await page.fill('input[data-note="bot-code-review"]', ""); await page.click('.tb-btn[data-act="broken"][data-cid="bot-code-review"]'); await settle();
  ok(await pressed("bot-code-review") === "false", "Broken again turns it back to untested");

  // history
  await tab("History").click();
  const head = await page.locator(".tb-matrix thead th").allTextContents();
  ok(head.length === 3 && head[1].startsWith("Test - 06d3d960") && head[2].startsWith("Test - Fixes round"), "history has a column per round", head);
  const row = async (title) => (await page.locator(".tb-matrix tbody tr", { has: page.locator(`th[scope=row]`, { hasText: title }) }).first().locator("td").allTextContents()).map((t) => t.replace(/\s+/g, " ").trim());
  const a = await row("The approval card for a write tool".slice(0, 0) + "Approval card for a write tool");
  ok(a[0].includes("Failed or not tried") && a[1].includes("Broken") && a[1].includes("no card showed"), "history: failed-or-not-tried and broken stay apart", a);
  const b = await row("Swarm Room shows how long ago");
  ok(b[0].includes("Works") && b[1].includes("Passed before"), "history: a pass carried forward", b);
  ok(await page.locator(".tb-scroller").getAttribute("tabindex") === "0", "history table scrolls from the keyboard");
  await shot("tb-history-desktop.png");

  // closed round is read-only
  await tab("Test - 06d3d960").click();
  const closed = await page.textContent("#roundScroll");
  ok(await page.locator("#roundScroll [data-act]").count() === 0 && await page.locator("#roundBar").isHidden() && closed.includes("Failed or not tried") && closed.includes("Works"), "closed round is read-only and shows not-ticked as such");
  ok(!closed.includes("Broken"), "a not-ticked card is not called broken");
  await shot("tb-closed-desktop.png");

  // arrow keys move between tabs
  await page.focus('[role=tab][aria-selected="true"]'); await page.keyboard.press("ArrowRight");
  ok(await page.locator('[role=tab][aria-selected="true"]').textContent() === "History", "arrow keys switch tabs");

  // the feature board is still there
  await tab("Feature board").click();
  ok(await page.locator("#viewToggleBtn").isVisible() && await page.locator("#roundPane").isHidden(), "feature board tab shows its buttons");
  await page.click("#seedFeaturesBtn"); await page.waitForSelector("#tileGrid .tile");
  ok(await page.locator("#tileGrid .tile").count() > 0, "feature tiles still load");
  await tab("Test - Fixes round").click();
  ok(await page.locator("#viewToggleBtn").isHidden(), "feature-only buttons are hidden on a round tab");

  // never scrolls, at desktop and phone width
  for (const [w, h] of [[1280, 800], [390, 800]]) {
    await page.setViewportSize({ width: w, height: h }); await settle();
    const r = await page.evaluate(() => { const e = document.scrollingElement; return { sh: e.scrollHeight, ch: e.clientHeight, sw: e.scrollWidth, cw: e.clientWidth, bar: document.querySelector("#tbSubmit").getBoundingClientRect().bottom, win: innerHeight }; });
    ok(r.sh === r.ch && r.sw <= r.cw && r.bar <= r.win, `page never scrolls at ${w}x${h}`, r);
    if (w === 390) { await shot("tb-round-phone.png"); await tab("History").click(); await settle(); await shot("tb-history-phone.png");
      const r2 = await page.evaluate(() => { const e = document.scrollingElement; return e.scrollHeight === e.clientHeight && e.scrollWidth <= e.clientWidth; });
      ok(r2, "history page never scrolls at phone width"); }
  }
  ok(errors.length === 0, "no page errors", errors);
  await browser.close();
  console.log(failed ? `${failed} CHECK(S) FAILED` : "E2E PASSED: test rounds");
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
