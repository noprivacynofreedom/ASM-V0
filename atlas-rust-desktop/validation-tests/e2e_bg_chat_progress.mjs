// A chat running in the background shows a live line on its row (current command, time ran, progress);
// the open chat does not. Drives the real index.html against a mocked /api/live/tasks.
// Run from anywhere:  node atlas-rust-desktop/validation-tests/e2e_bg_chat_progress.mjs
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
const FAKE_PORT = 18451, APP_PORT = 18452;
const data = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-bgprog-"));
fs.writeFileSync(path.join(data, "settings.json"), JSON.stringify({ server_port: APP_PORT, upstream_port: FAKE_PORT, embedding_model: "", mcp_auto_tools: false }));
const py = process.platform === "win32" ? "python" : "python3";
const procs = [spawn(py, [path.join(HERE, "fake_llama_swap.py"), String(FAKE_PORT), "8192"], { stdio: "ignore" }),
  spawn(py, ["server.py"], { cwd: APP, env: { ...process.env, ATLAS_DATA_DIR: data, ATLAS_OBSERVABILITY_DB: path.join(data, "o.sqlite3") }, stdio: "ignore" })];
process.on("exit", () => procs.forEach(p => p.kill()));
for (let i = 0; i < 100; i++) { try { if ((await fetch(`http://127.0.0.1:${APP_PORT}/`)).ok) break; } catch {} await new Promise(r => setTimeout(r, 150)); }

const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1200, height: 900 } });
let runningTasks = [];
await page.route("**/api/live/tasks**", r => r.fulfill({ contentType: "application/json", body: JSON.stringify({ ok: true, running: runningTasks, finished: [], counts: { running: runningTasks.length } }) }));
await page.goto(`http://127.0.0.1:${APP_PORT}/`);
await page.waitForFunction(() => document.querySelector("#hdrModel option[value='assist']"));

// Two chats: the second is the open one, the first will run in the background.
const ids = await page.evaluate(() => {
  const a = newChat(); a.title = "Security scan job";
  const b = newChat(); b.title = "Foreground chat";
  save(); renderChats();
  return { bg: a.id, active: S.chat };
});
// A running task on BOTH the background chat and the open chat; only the background one should show a line.
runningTasks = [
  { conversation_id: ids.bg, status: "running", title: "Security scan", command: "nmap -sV 192.0.2.5", started_at: Date.now() / 1000 - 42, steps: [{ status: "done" }, { status: "done" }, { status: "running" }, { status: "queued" }] },
  { conversation_id: ids.active, status: "running", title: "Foreground work", command: "should not show", started_at: Date.now() / 1000 - 5, steps: [] },
];
await page.waitForTimeout(2400); // let the 2 s poll pick it up

const bg = await page.evaluate(id => { const li = document.querySelector(`#chats .chat-row[data-chat-id="${id}"]`); const el = li && li.querySelector(".chat-row-live"); const bar = el && el.querySelector(".crl-bar>i"); return el ? { hidden: el.hidden, text: el.textContent, running: li.classList.contains("is-running"), barW: bar ? bar.style.width : "" } : null; }, ids.bg);
const activeHidden = await page.evaluate(id => { const li = document.querySelector(`#chats .chat-row[data-chat-id="${id}"]`); const el = li && li.querySelector(".chat-row-live"); return el ? el.hidden : null; }, ids.active);
// Outage: no successful poll for longer than the stale window -> the line must drop, not climb forever.
const staleHidden = await page.evaluate(id => { liveLastOk = Date.now() - (LIVE_STALE_MS + 5000); decorateChatRowsLive(); const li = document.querySelector(`#chats .chat-row[data-chat-id="${id}"]`); const el = li && li.querySelector(".chat-row-live"); return el ? (el.hidden === true && !li.classList.contains("is-running")) : null; }, ids.bg);
await browser.close();

let fails = 0;
const expect = (name, cond) => { console.log((cond ? "PASS " : "FAIL ") + name); if (!cond) fails++; };
expect("background row shows the live line", bg && bg.hidden === false && bg.running === true);
expect("line shows the current command", bg && bg.text.includes("nmap -sV 192.0.2.5"));
expect("line shows an elapsed time", bg && /\d+s|\dm /.test(bg.text));
expect("progress bar is 2 of 4 = 50%", bg && bg.barW === "50%");
expect("the open chat does NOT show a live line", activeHidden === true);
expect("a stale poll (outage) drops the live line", staleHidden === true);

console.log(fails ? `\n${fails} CHECK(S) FAILED` : "\nE2E PASSED: background chat row shows live command, time and progress");
process.exit(fails ? 1 : 0);
