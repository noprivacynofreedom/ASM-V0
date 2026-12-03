// Headless Chromium/Edge E2E gate for index.html + [[ATLAS_REASONING_SUMMARY]] live streaming.
// Verifies:
//   1. Zero uncaught JS exceptions (pageerror / Runtime.exceptionThrown) on load and message send.
//   2. #input + Enter produces #log .msg count > 0 (user + assistant).
//   3. Chunked streaming of "[[ATLAS_REASONING_SUMMARY" + "]]...[[/ATLAS_REASONING_SUMMARY]]\n\n<answer>"
//      renders the full answer in .msg.assistant .body, places the summary in .ah-card Thought,
//      and leaks zero "ATLAS_REASONING_SUMMARY" text into the DOM.
//   4. The page itself never scrolls (scrollHeight <= innerHeight).
// Run: node atlas-rust-desktop/validation-tests/e2e_reasoning_summary.mjs
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const APP = path.join(HERE, "..", "src-tauri", "resources", "atlas");
const FAKE_PORT = 18541;
const APP_PORT = 18542;
const CDP_PORT = 18543;

function findBrowser() {
  const candidates = [
    process.env.CHROME_BIN,
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
    "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
  ].filter(Boolean);
  const direct = candidates.find(p => fs.existsSync(p));
  if (direct) return direct;
  const pwRoot = process.env.LOCALAPPDATA ? path.join(process.env.LOCALAPPDATA, "ms-playwright") : "";
  if (pwRoot && fs.existsSync(pwRoot)) {
    for (const entry of fs.readdirSync(pwRoot).sort().reverse()) {
      if (!entry.startsWith("chromium-")) continue;
      for (const sub of ["chrome-win64\\chrome.exe", "chrome-win\\chrome.exe"]) {
        const full = path.join(pwRoot, entry, sub);
        if (fs.existsSync(full)) return full;
      }
    }
  }
  return null;
}

const browserBin = findBrowser();
if (!browserBin) {
  console.error("FAIL: no Chromium/Chrome/Edge binary found (set CHROME_BIN to override)");
  process.exit(1);
}

// Mock llama-swap upstream that streams the exact chunked bug sequence.
const chunks = [
  "[[ATLAS_REASONING_SUMMARY",
  "]]\n- Goal: Explain how CPUs/GPUs interface with AI\n- Approach: Compare matrix math to neuromorphic spiking\n- Checks / evidence: No tool calls needed\n",
  "[[/ATLAS_REASONING_SUMMARY]]\n\n",
  "CPUs and GPUs execute neural networks via dense matrix multiplications, ",
  "whereas neuromorphic hardware fires asynchronous electrical spikes.",
];

const fakeUpstream = http.createServer((req, res) => {
  if (req.url === "/running") {
    res.writeHead(200, { "Content-Type": "application/json" });
    return res.end(JSON.stringify({ running: [{ model: "mentor", state: "ready" }] }));
  }
  if (req.url === "/v1/models") {
    res.writeHead(200, { "Content-Type": "application/json" });
    return res.end(JSON.stringify({ object: "list", data: [{ id: "mentor", object: "model" }] }));
  }
  if (req.url === "/props" || req.url.startsWith("/upstream/")) {
    res.writeHead(200, { "Content-Type": "application/json" });
    return res.end(JSON.stringify({ default_generation_settings: { n_ctx: 8192 } }));
  }
  if (req.method === "POST" && req.url === "/v1/chat/completions") {
    let body = "";
    req.on("data", c => { body += c; });
    req.on("end", async () => {
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
      });
      for (const piece of chunks) {
        const frame = {
          id: "chatcmpl-rs-test",
          object: "chat.completion.chunk",
          model: "mentor",
          choices: [{ index: 0, delta: { content: piece }, finish_reason: null }],
        };
        res.write(`data: ${JSON.stringify(frame)}\n\n`);
        await new Promise(r => setTimeout(r, 40));
      }
      const doneFrame = {
        id: "chatcmpl-rs-test",
        object: "chat.completion.chunk",
        model: "mentor",
        choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
        usage: { prompt_tokens: 120, completion_tokens: 55, total_tokens: 175 },
        timings: { prompt_n: 120, cache_n: 0, predicted_n: 55, predicted_per_second: 25.0 },
      };
      res.write(`data: ${JSON.stringify(doneFrame)}\n\n`);
      res.write("data: [DONE]\n\n");
      res.end();
    });
    return;
  }
  res.writeHead(404);
  res.end("not found");
});

await new Promise(resolve => fakeUpstream.listen(FAKE_PORT, "127.0.0.1", resolve));

const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-rs-e2e-"));
const userData = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-rs-chrome-"));
fs.writeFileSync(
  path.join(dataDir, "settings.json"),
  JSON.stringify({ server_port: APP_PORT, upstream_port: FAKE_PORT, embedding_model: "", mcp_auto_tools: false })
);

const py = process.platform === "win32" ? "python" : "python3";
const procs = [];
const cleanup = () => {
  try { fakeUpstream.close(); } catch {}
  for (const p of procs) { try { p.kill("SIGKILL"); } catch {} }
  try { fs.rmSync(dataDir, { recursive: true, force: true }); } catch {}
  try { fs.rmSync(userData, { recursive: true, force: true }); } catch {}
};
process.on("exit", cleanup);
process.on("SIGINT", () => { cleanup(); process.exit(1); });

procs.push(spawn(py, ["server.py"], {
  cwd: APP,
  env: { ...process.env, ATLAS_DATA_DIR: dataDir, ATLAS_OBSERVABILITY_DB: path.join(dataDir, "o.sqlite3") },
  stdio: "ignore",
}));

let ready = false;
for (let i = 0; i < 100; i++) {
  try { if ((await fetch(`http://127.0.0.1:${APP_PORT}/`)).ok) { ready = true; break; } } catch {}
  await new Promise(r => setTimeout(r, 100));
}
if (!ready) throw new Error("server.py did not start in time");

procs.push(spawn(browserBin, [
  "--headless=new",
  "--no-sandbox",
  "--disable-gpu",
  "--disable-dev-shm-usage",
  `--remote-debugging-port=${CDP_PORT}`,
  `--user-data-dir=${userData}`,
  "about:blank",
], { stdio: "ignore" }));

let wsUrl = null;
for (let i = 0; i < 100; i++) {
  try {
    const targets = await (await fetch(`http://127.0.0.1:${CDP_PORT}/json/list`)).json();
    const page = targets.find(t => t.type === "page" && t.webSocketDebuggerUrl);
    if (page) { wsUrl = page.webSocketDebuggerUrl; break; }
  } catch {}
  await new Promise(r => setTimeout(r, 100));
}
if (!wsUrl) throw new Error("Chromium CDP failed to start");

class CDP {
  constructor(url) {
    this.id = 0;
    this.pending = new Map();
    this.exceptions = [];
    this.ws = new WebSocket(url);
    this.ready = new Promise((res, rej) => {
      this.ws.addEventListener("open", res);
      this.ws.addEventListener("error", rej);
    });
    this.ws.addEventListener("message", ev => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { res, rej } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) rej(new Error(msg.error.message));
        else res(msg.result);
      } else if (msg.method === "Runtime.exceptionThrown") {
        this.exceptions.push(msg.params?.exceptionDetails?.text || JSON.stringify(msg.params));
      }
    });
  }
  send(method, params = {}) {
    const id = ++this.id;
    this.ws.send(JSON.stringify({ id, method, params }));
    return new Promise((res, rej) => this.pending.set(id, { res, rej }));
  }
  async eval(expr) {
    const r = await this.send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) {
      throw new Error(r.exceptionDetails.text + " " + (r.exceptionDetails.exception?.description || JSON.stringify(r.exceptionDetails)));
    }
    return r.result?.value;
  }
  close() { try { this.ws.close(); } catch {} }
}

const cdp = new CDP(wsUrl);
await cdp.ready;
await cdp.send("Page.enable");
await cdp.send("Runtime.enable");
await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1280, height: 800, deviceScaleFactor: 1, mobile: false });
await cdp.send("Page.navigate", { url: `http://127.0.0.1:${APP_PORT}/` });

// Wait for app bootstrap
for (let i = 0; i < 80; i++) {
  const booted = await cdp.eval("Boolean(document.querySelector('#input') && typeof S === 'object' && S.bots && S.bots.length)");
  if (booted) break;
  await new Promise(r => setTimeout(r, 100));
}

// Send message via #input + Enter
await cdp.eval(`(() => {
  const inp = document.querySelector('#input');
  inp.focus();
  inp.value = 'How do CPUs and GPUs compare to neuromorphic chips?';
  inp.dispatchEvent(new Event('input', { bubbles: true }));
  inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
})()`);

// Wait for reply to settle
let settled = null;
for (let i = 0; i < 120; i++) {
  settled = await cdp.eval(`(() => {
    const msgs = Array.from(document.querySelectorAll('#log .msg'));
    const asst = msgs.findLast(m => m.classList.contains('assistant'));
    const stats = asst ? (asst.querySelector('.stats')?.textContent || '') : '';
    const body = asst ? (asst.querySelector('.body')?.textContent || '') : '';
    const think = asst ? (asst.querySelector('.ah-indent.think')?.textContent || '') : '';
    const status = document.querySelector('#status')?.textContent || '';
    const scrollOk = document.documentElement.scrollHeight <= window.innerHeight + 1;
    return { msgCount: msgs.length, done: Boolean(stats), body, think, status, scrollOk };
  })()`);
  if (settled.done) break;
  await new Promise(r => setTimeout(r, 100));
}

cdp.close();
cleanup();

if (cdp.exceptions.length) {
  console.error("FAIL: pageerror exceptions:", cdp.exceptions);
  process.exit(1);
}
if (!settled || !settled.done) {
  console.error("FAIL: reply never settled:", settled);
  process.exit(1);
}
if (settled.msgCount < 2) {
  console.error("FAIL: expected #log .msg count >= 2, got:", settled.msgCount);
  process.exit(1);
}
if (!settled.body.includes("CPUs and GPUs execute neural networks") || !settled.body.includes("asynchronous electrical spikes")) {
  console.error("FAIL: assistant body missing expected answer:", JSON.stringify(settled.body));
  process.exit(1);
}
if (settled.body.includes("ATLAS_REASONING_SUMMARY")) {
  console.error("FAIL: raw ATLAS_REASONING_SUMMARY leaked into assistant body:", JSON.stringify(settled.body));
  process.exit(1);
}
if (!settled.think.includes("Goal: Explain how CPUs/GPUs interface with AI")) {
  console.error("FAIL: Action History Thought missing expected summary:", JSON.stringify(settled.think));
  process.exit(1);
}
if (!settled.scrollOk) {
  console.error("FAIL: page scrolled beyond viewport height");
  process.exit(1);
}

console.log(`PASS: headless browser gate passed (0 pageerrors, ${settled.msgCount} msgs, full answer rendered, summary captured, page never scrolled)`);
process.exit(0);
