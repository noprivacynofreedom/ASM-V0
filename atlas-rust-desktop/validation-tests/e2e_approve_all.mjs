// Approve-all additions to the approval gate (index.html): a bar button when >=2 calls wait,
// Ctrl/Cmd+click on an Approve button, and the Ctrl+Enter / Ctrl+Shift+Enter shortcuts.
// Run from anywhere:  node atlas-rust-desktop/validation-tests/e2e_approve_all.mjs
// Needs Python 3 and Playwright.
import { spawn } from "node:child_process";
import fs from "node:fs"; import os from "node:os"; import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
const require = createRequire(import.meta.url);
let chromium;
try { ({ chromium } = require("playwright")); } catch { ({ chromium } = require(require.resolve("playwright", { paths: ["/opt/node22/lib/node_modules", "/usr/local/lib/node_modules", "/usr/lib/node_modules"] }))); }
const HERE = path.dirname(fileURLToPath(import.meta.url));
const APP = path.join(HERE, "..", "src-tauri", "resources", "atlas");
const FAKE_PORT = 18431, APP_PORT = 18432;
const data = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-approve-"));
fs.writeFileSync(path.join(data, "settings.json"), JSON.stringify({ server_port: APP_PORT, upstream_port: FAKE_PORT, embedding_model: "", mcp_auto_tools: false }));
const py = process.platform === "win32" ? "python" : "python3";
const procs = [spawn(py, [path.join(HERE, "fake_llama_swap.py"), String(FAKE_PORT), "8192"], { stdio: "ignore" }),
  spawn(py, ["server.py"], { cwd: APP, env: { ...process.env, ATLAS_DATA_DIR: data, ATLAS_OBSERVABILITY_DB: path.join(data, "o.sqlite3") }, stdio: "ignore" })];
process.on("exit", () => procs.forEach(p => p.kill()));
for (let i = 0; i < 100; i++) { try { if ((await fetch(`http://127.0.0.1:${APP_PORT}/`)).ok) break; } catch {} await new Promise(r => setTimeout(r, 150)); }

const browser = await chromium.launch();
let fails = 0;
const expect = (name, cond) => { console.log((cond ? "PASS " : "FAIL ") + name); if (!cond) fails++; };

async function fresh() {
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
  const posted = [];
  const rows = ["a0", "a1", "a2"].map(id => ({ id, server: "atlas", tool: "web_search", tier: "consequential", args: "query=x", created: 0, expires: Date.now() / 1000 + 600 }));
  await page.route("**/api/approvals", r => r.request().method() === "GET"
    ? r.fulfill({ contentType: "application/json", body: JSON.stringify({ ok: true, pending: rows.filter(x => !posted.some(p => p.id === x.id)) }) })
    : r.continue());
  await page.route("**/api/approvals/*", r => { const id = decodeURIComponent(r.request().url().split("/").pop()); let decision = ""; try { decision = JSON.parse(r.request().postData() || "{}").decision; } catch {} posted.push({ id, decision }); return r.fulfill({ contentType: "application/json", body: JSON.stringify({ ok: true }) }); });
  await page.goto(`http://127.0.0.1:${APP_PORT}/`);
  await page.waitForFunction(() => document.querySelector("#hdrModel option[value='assist']"));
  await page.waitForFunction(() => !document.querySelector("#approvals").hidden);
  return { page, posted };
}
// All three ids approved (not denied), and no duplicate POSTs.
const all3 = p => p.length === 3 && ["a0", "a1", "a2"].every(id => p.some(x => x.id === id && x.decision === "approve"));
const one = p => p.length === 1 && p[0].decision === "approve";

{ const { page, posted } = await fresh();
  const t = await page.evaluate(() => document.querySelector(".approvals-bar [data-approve-all]")?.textContent || "");
  expect("bar reads APPROVE ALL (3)", t.includes("APPROVE ALL (3)"));
  await page.click(".approvals-bar [data-approve-all]"); await page.waitForTimeout(600);
  expect("APPROVE ALL approves all three", all3(posted)); await page.close(); }

{ const { page, posted } = await fresh();
  await page.click("[data-approval][data-decision='approve']", { modifiers: ["Control"] }); await page.waitForTimeout(600);
  expect("Ctrl+click Approve approves all three", all3(posted)); await page.close(); }

{ const { page, posted } = await fresh();
  await page.click("[data-approval][data-decision='approve']"); await page.waitForTimeout(600);
  expect("plain click approves exactly one", one(posted)); await page.close(); }

{ const { page, posted } = await fresh();
  await page.keyboard.press("Control+Shift+Enter"); await page.waitForTimeout(600);
  expect("Ctrl+Shift+Enter approves all three", all3(posted)); await page.close(); }

{ const { page, posted } = await fresh();
  await page.keyboard.press("Control+Enter"); await page.waitForTimeout(600);
  expect("Ctrl+Enter approves exactly one", one(posted)); await page.close(); }

{ const { page, posted } = await fresh();  // Ctrl+Enter in the chat box must approve, not also send the draft.
  await page.click("#input"); await page.type("#input", "draft kept");
  await page.keyboard.press("Control+Enter"); await page.waitForTimeout(600);
  const val = await page.evaluate(() => document.querySelector("#input").value);
  expect("Ctrl+Enter in chat box approves one and keeps the draft (no send)", one(posted) && val.includes("draft kept")); await page.close(); }

{ const { page, posted } = await fresh();  // A slash hint being picked with Ctrl+Enter must NOT also approve.
  await page.click("#input"); await page.type("#input", "/ne");
  await page.waitForFunction(() => { const h = document.getElementById("slashHints"); return h && !h.hidden; });
  await page.keyboard.press("Control+Enter"); await page.waitForTimeout(600);
  expect("Ctrl+Enter while a slash hint is open does not approve", posted.length === 0); await page.close(); }

{ const { page, posted } = await fresh();  // Enter during IME composition must NOT approve.
  await page.evaluate(() => { const ev = new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true }); Object.defineProperty(ev, "isComposing", { get: () => true }); document.dispatchEvent(ev); });
  await page.waitForTimeout(400);
  expect("Ctrl+Enter during IME composition does not approve", posted.length === 0); await page.close(); }

await browser.close();
console.log(fails ? `\nAPPROVE-ALL E2E: ${fails} check(s) failed` : "\nE2E PASSED: approve-all, Ctrl+click and shortcuts");
process.exit(fails ? 1 : 0);
