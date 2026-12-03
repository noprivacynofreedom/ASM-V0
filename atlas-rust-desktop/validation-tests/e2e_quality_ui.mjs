// End-to-end (INBOX task 5): real server.py + real index.html in headless Chromium against
// fake_llama_swap.py. Proves the QUALITY // BOARD tab, WORKERS // LIVE drawer, swarmOnly filter,
// and "Send to Backlog" button exist and work, with 0 pageerrors and #log .msg count > 0 on send.
// Run:  node atlas-rust-desktop/validation-tests/e2e_quality_ui.mjs
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
let chromium;
try { ({ chromium } = require("playwright")); }
catch { ({ chromium } = require(require.resolve("playwright", { paths: ["/opt/node22/lib/node_modules", "/usr/local/lib/node_modules", "/usr/lib/node_modules"] }))); }

const HERE = path.dirname(fileURLToPath(import.meta.url));
const APP = path.join(HERE, "..", "src-tauri", "resources", "atlas");
const FAKE_PORT = 18431, APP_PORT = 18432;
const data = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-e2e-q-"));
fs.writeFileSync(path.join(data, "settings.json"), JSON.stringify({ server_port: APP_PORT, upstream_port: FAKE_PORT, mcp_auto_tools: false }));
const py = process.platform === "win32" ? "python" : "python3";
const procs = [
  spawn(py, [path.join(HERE, "fake_llama_swap.py"), String(FAKE_PORT), "8192"], { stdio: "inherit" }),
  spawn(py, ["server.py"], { cwd: APP, env: { ...process.env, ATLAS_DATA_DIR: data }, stdio: ["ignore", "ignore", "inherit"] }),
];
const stop = () => procs.forEach(p => { try { p.kill(); } catch {} });
process.on("exit", stop);
const wait = async (url) => { for (let i = 0; i < 100; i++) { try { const r = await fetch(url); if (r.ok) return; } catch {} await new Promise(r => setTimeout(r, 150)); } throw new Error("not up: " + url); };

let passed = 0; const ok = (n) => { passed++; console.log("ok -", n); };
try {
  await wait(`http://127.0.0.1:${FAKE_PORT}/health`);
  await wait(`http://127.0.0.1:${APP_PORT}/`);
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("dialog", d => d.accept());
  await page.goto(`http://127.0.0.1:${APP_PORT}/`);
  await page.waitForFunction(() => document.querySelector("#hdrModel option") && document.querySelector("#hdrModel").options.length > 0);
  const model = await page.evaluate(() => { const s = document.querySelector("#hdrModel"); for (const o of s.options) if (o.value) return o.value; return ""; });
  if (model) await page.selectOption("#hdrModel", model);
  ok("app loads with a model");

  // Task-5 UI elements exist.
  for (const sel of ['[data-rt-tab="quality"]', "#swarmOnly", "#workersLive", "#sendBacklog", "#qualityBoard", "#backlogTitle"]) {
    assert.ok(await page.$(sel), `missing ${sel}`);
  }
  // The WORKERS // LIVE drawer and the tab carry their labels.
  assert.match(await page.textContent('[data-rt-tab="quality"]'), /QUALITY \/\/ BOARD/);
  assert.match(await page.textContent("#workersLive summary"), /WORKERS \/\/ LIVE/);
  ok("quality tab, workers drawer, swarmOnly filter and Send-to-Backlog button are present");

  // Send a chat message; #log .msg count must go above 0.
  await page.fill("#input", "hello there");
  await page.press("#input", "Enter");
  await page.waitForFunction(() => document.querySelectorAll("#log .msg").length > 0, { timeout: 20000 });
  const msgCount = await page.evaluate(() => document.querySelectorAll("#log .msg").length);
  assert.ok(msgCount > 0, "#log .msg count is 0");
  ok(`message send renders ${msgCount} #log .msg node(s)`);

  // Open the runtime panel, switch to the QUALITY tab, and add a backlog card.
  await page.click("#runtimeBtn");
  await page.click('[data-rt-tab="quality"]');
  await page.waitForSelector('[data-rt-pane="quality"]:not([hidden])');
  await page.fill("#backlogTitle", "Harden retry path");
  await page.click("#sendBacklog");
  await page.waitForFunction(() => /Harden retry path/.test(document.querySelector("#qualityBoard")?.textContent || ""), { timeout: 10000 });
  ok("Send to Backlog adds a card that renders on the board");

  // The swarmOnly filter toggles the workers drawer text without error.
  await page.check("#swarmOnly");
  assert.match(await page.textContent("#workersLiveList"), /swarm/i);
  ok("swarmOnly filter updates the workers drawer");

  assert.equal(errors.length, 0, "pageerrors: " + JSON.stringify(errors));
  ok("0 pageerrors");

  await browser.close();
  console.log(`\nPASS (${passed} checks)`);
  process.exit(0);
} catch (e) {
  console.error("\nFAIL:", e && e.message ? e.message : e);
  process.exit(1);
}
