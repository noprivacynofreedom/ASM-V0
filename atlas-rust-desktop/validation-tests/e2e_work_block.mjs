// Headless Chromium/Edge E2E gate for the chat WORK block in index.html.
// The page talks to a real server.py on test ports. Only POST /v1/chat/completions is replaced
// inside the page, by a stream with reasoning -> tool -> tool -> reasoning -> answer, so the real
// send path draws the block. No live Atlas or llama-swap port is used.
// Verifies:
//   1. Zero uncaught JS exceptions on load, on send, after a reload and on a second send.
//   2. Live card: title WORK, WORKING pill, spinner. Settled card: summary line, rows in order,
//      plain title + raw tool id + argument preview + duration. Short stats line at the bottom.
//   3. Keyboard: Enter on a focused row opens it (Arguments, Result) and the focus is visible.
//   4. Reasoning text is shown escaped, saved with the chat, and never sent back to the model.
//   5. Square corners in every theme. Spinner stands still with reduced motion.
//   6. The page never scrolls at 1400x900 (x1.25), 1280x800 (x1.5) and 375x812, with all rows open.
//   7. While a reply arrives: spinners keep turning, a click opens a step, selected text stays
//      selected, and the chat follows new text only when the reader is at the bottom.
// Run: node atlas-rust-desktop/validation-tests/e2e_work_block.mjs
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const APP = path.join(HERE, "..", "src-tauri", "resources", "atlas");
const FAKE_PORT = 18551;
const APP_PORT = 18552;
const CDP_PORT = 18553;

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
// Fake llama-swap: model list only. The completion call is replaced inside the page.
let upstreamChatCalls = 0;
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
  if (req.method === "POST" && req.url === "/v1/chat/completions") upstreamChatCalls++;
  res.writeHead(404);
  res.end("not found");
});

await new Promise(resolve => fakeUpstream.listen(FAKE_PORT, "127.0.0.1", resolve));

const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-wb-e2e-"));
const userData = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-wb-chrome-"));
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

const sleep = ms => new Promise(r => setTimeout(r, ms));
const fail = (msg, extra) => {
  console.error("FAIL:", msg, extra === undefined ? "" : JSON.stringify(extra, null, 1));
  try { cdp.close(); } catch {}
  cleanup();
  process.exit(1);
};
const setView = (width, height, deviceScaleFactor) =>
  cdp.send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor, mobile: false });

async function boot() {
  await cdp.send("Page.navigate", { url: `http://127.0.0.1:${APP_PORT}/` });
  for (let i = 0; i < 100; i++) {
    let ok = false;
    try { ok = await cdp.eval("Boolean(document.querySelector('#input') && typeof S === 'object' && S.bots && S.bots.length)"); } catch {}
    if (ok) return;
    await sleep(100);
  }
  fail("page did not boot");
}

// The reply the page receives: reasoning -> tool (running, done) -> second tool -> reasoning -> answer.
const ev1run = {
  tool: "list_docs", server: "docs", status: "RUNNING", round: 1, started_at: Date.now() / 1000, duration_ms: null,
  elapsed_ms: 1, args_preview: "{}", result_preview: null, error: null, trace_id: "call_docs_1",
  title: "List llama-swap documentation",
};
const ev1 = { ...ev1run, status: "COMPLETED", duration_ms: 4, elapsed_ms: 4, result_preview: "configuration.md\nprofiles.md" };
const ev2 = {
  tool: "get_config", server: "config", status: "COMPLETED", round: 1, started_at: Date.now() / 1000, duration_ms: 17,
  elapsed_ms: 17, args_preview: '{"section": "models"}', result_preview: "models:\n  assist: { ttl: 900 }", error: null,
  trace_id: "call_cfg_1",
};
const reason = text => ({ choices: [{ index: 0, delta: { reasoning_content: text } }] });
const content = text => ({ choices: [{ index: 0, delta: { content: text } }] });
const REASON_1 = "The user asks about <b>llama-swap</b>. List docs first.";
const frames = [
  reason("The user asks "), reason("about <b>llama-swap</b>. "), reason("List docs first."),
  { atlas_tool_events: [ev1run] }, { atlas_tool_events: [ev1] }, { atlas_tool_events: [ev1, ev2] },
  reason("Compare config "), reason("with docs."),
  content("### Not used\n\n"), content("1. **Profiles**\n2. `hooks`\n"),
  {
    choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
    usage: { prompt_tokens: 8064, completion_tokens: 3817, total_tokens: 11881 },
    timings: { prompt_n: 8064, cache_n: 0, predicted_n: 3817, predicted_per_second: 49.88 },
    atlas_tool_events: [ev1, ev2],
  },
];
const stubSrc = `(() => {
  const realFetch = window.fetch.bind(window);
  const frames = ${JSON.stringify(frames)};
  window.__sentBodies = [];
  window.fetch = (url, opts) => {
    if (!String(url).endsWith("/v1/chat/completions")) return realFetch(url, opts);
    window.__sentBodies.push(String((opts && opts.body) || ""));
    const enc = new TextEncoder();
    const body = new ReadableStream({
      async start(ctrl) {
        for (const f of frames) {
          ctrl.enqueue(enc.encode("data: " + JSON.stringify(f) + "\\n\\n"));
          await new Promise(r => setTimeout(r, 70));
        }
        ctrl.enqueue(enc.encode("data: [DONE]\\n\\n"));
        ctrl.close();
      },
    });
    return Promise.resolve(new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } }));
  };
})()`;
const sendSrc = text => `(() => {
  const inp = document.querySelector('#input');
  inp.focus();
  inp.value = ${JSON.stringify(text)};
  inp.dispatchEvent(new Event('input', { bubbles: true }));
  inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
})()`;
const probeSrc = `(() => {
  const msgs = Array.from(document.querySelectorAll('#log .msg'));
  const asst = msgs.findLast(m => m.classList.contains('assistant'));
  if (!asst) return { msgCount: msgs.length, done: false, live: false };
  const card = asst.querySelector('.ah-card');
  const spin = card && card.querySelector(':scope > summary .ah-spin');
  const txt = (root, sel) => { const el = root && root.querySelector(sel); return el ? el.textContent : ''; };
  const rows = card ? Array.from(card.querySelectorAll('.ah-tree > li')).map(li => ({
    title: txt(li, '.ah-action'), raw: txt(li, '.ah-target'), arg: txt(li, '.ah-step-text'), dur: txt(li, '.ah-dur'), meta: txt(li, '.ah-meta'),
  })) : [];
  const stats = Array.from(asst.querySelectorAll('.stats')).pop();
  const se = document.scrollingElement;
  return {
    msgCount: msgs.length, done: Boolean(stats), stats: stats ? stats.textContent : '',
    title: txt(card, '.ah-title'), sub: txt(card, '.ah-sub'), pill: txt(card, ':scope > summary .ah-pill'),
    live: Boolean(spin), spinAnim: spin ? getComputedStyle(spin).animationName : '',
    rows, body: (asst.querySelector('.body') || {}).innerHTML || '',
    pageFits: se.scrollHeight === se.clientHeight && se.scrollWidth === se.clientWidth,
  };
})()`;
async function waitSettled() {
  let sawLive = null, last = null;
  for (let i = 0; i < 200; i++) {
    last = await cdp.eval(probeSrc);
    if (last.live && !sawLive) sawLive = last;
    if (last.done) break;
    await sleep(50);
  }
  return { last, sawLive };
}
const WANT_ROWS = ["TRUE REASONING", "List llama-swap documentation", "Get config", "TRUE REASONING"];
function checkSettled(s, when) {
  if (!s || !s.done) fail(`${when}: reply never settled`, s);
  if (s.title !== "WORK" || s.pill !== "DONE") fail(`${when}: card title/pill wrong`, { title: s.title, pill: s.pill });
  if (!/^~5 reasoning tokens · \d+\.\ds · 2 tool calls$/.test(s.sub)) fail(`${when}: summary line wrong`, s.sub);
  if (JSON.stringify(s.rows.map(r => r.title)) !== JSON.stringify(WANT_ROWS)) fail(`${when}: rows out of order`, s.rows);
  if (s.rows[0].meta !== "~3 tokens" || s.rows[3].meta !== "~2 tokens") fail(`${when}: reasoning token counts wrong`, s.rows);
  if (!s.rows[0].dur || !s.rows[3].dur) fail(`${when}: a reasoning row has no duration`, s.rows);
  if (s.rows[1].raw !== "docs__list_docs" || s.rows[1].dur !== "4ms") fail(`${when}: first tool row wrong`, s.rows[1]);
  if (s.rows[2].raw !== "config__get_config" || s.rows[2].dur !== "17ms" || !s.rows[2].arg.includes('"section"')) fail(`${when}: second tool row wrong`, s.rows[2]);
  if (!/^3,817 tokens · \d+\.\d s · 49\.9 tok\/s · first token \d+\.\d s · prompt 8,064$/.test(s.stats)) fail(`${when}: stats line wrong`, s.stats);
  if (!s.body.includes('<h5 class="md-h">Not used</h5>') || !s.body.includes('<ol start="1">') || !s.body.includes("<code>hooks</code>")) {
    fail(`${when}: answer markdown not rendered (heading, numbered list, inline code)`, s.body);
  }
}

// ---- 1. load + send ----
await setView(1400, 900, 1.25);
await boot();
await cdp.eval(stubSrc);
await cdp.eval(sendSrc("What can llama-swap do that I am not using?"));
const first = await waitSettled();
if (!first.sawLive) fail("the live card never showed a spinner", first.last);
if (first.sawLive.title !== "WORK" || first.sawLive.pill !== "WORKING") fail("live card title/pill wrong", first.sawLive);
checkSettled(first.last, "first send");
if (first.last.msgCount < 2) fail("expected #log .msg count >= 2", first.last.msgCount);

// ---- 2. keyboard: Enter on a focused tool row opens it, focus is visible ----
const rowSel = n => `document.querySelectorAll('#log .msg.assistant .ah-card .ah-tree > li')[${n}]`;
const focused = await cdp.eval(`(() => { const s = ${rowSel(1)}.querySelector('summary'); s.focus(); return document.activeElement === s; })()`);
if (!focused) fail("could not focus the tool row");
await cdp.send("Input.dispatchKeyEvent", { type: "keyDown", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13, text: "\r" });
await cdp.send("Input.dispatchKeyEvent", { type: "keyUp", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
await sleep(120);
const opened = await cdp.eval(`(() => {
  const li = ${rowSel(1)}, d = li.querySelector('details'), s = d.querySelector('summary');
  return {
    open: d.open, outline: getComputedStyle(s).outlineStyle,
    labels: Array.from(li.querySelectorAll('.ah-step-label')).map(x => x.textContent),
    pre: Array.from(li.querySelectorAll('.ah-step-pre')).map(x => x.textContent),
  };
})()`);
if (!opened.open) fail("Enter did not open the tool row", opened);
if (opened.outline === "none") fail("focused row shows no focus outline", opened);
if (JSON.stringify(opened.labels) !== JSON.stringify(["Arguments", "Result"])) fail("tool row labels wrong", opened);
if (opened.pre[0] !== "{}" || !opened.pre[1].includes("configuration.md")) fail("tool row arguments/result wrong", opened);

// ---- 3. reasoning text: shown, escaped ----
const reasonRow = await cdp.eval(`(() => {
  document.querySelectorAll('#log .msg.assistant .ah-card details.ah-step-details').forEach(d => { d.open = true; });
  const box = ${rowSel(0)}.querySelector('.ah-indent.reason');
  return { text: box ? box.textContent : null, hasTag: Boolean(box && box.querySelector('b')) };
})()`);
if (reasonRow.text !== REASON_1 || reasonRow.hasTag) fail("reasoning text wrong or not escaped", reasonRow);

// ---- 4. the page never scrolls, all rows open, 3 sizes ----
for (const [w, h, dsf] of [[1400, 900, 1.25], [1280, 800, 1.5], [375, 812, 1]]) {
  await setView(w, h, dsf);
  await sleep(200);
  const fit = await cdp.eval(`(() => {
    const se = document.scrollingElement, log = document.querySelector('#log'), card = document.querySelector('#log .msg.assistant .ah-card');
    return {
      page: se.scrollHeight === se.clientHeight && se.scrollWidth === se.clientWidth,
      logX: log.scrollWidth <= log.clientWidth + 1, cardX: card.scrollWidth <= card.clientWidth + 1,
      sizes: [se.scrollHeight, se.clientHeight, se.scrollWidth, se.clientWidth, log.scrollWidth, log.clientWidth, card.scrollWidth, card.clientWidth],
    };
  })()`);
  if (!fit.page) fail(`page scrolls at ${w}x${h} x${dsf}`, fit);
  if (!fit.logX || !fit.cardX) fail(`work block is wider than the chat at ${w}x${h}`, fit);
  // Optional pictures for a human check: ATLAS_E2E_SHOT_DIR=<folder>.
  if (process.env.ATLAS_E2E_SHOT_DIR) {
    await cdp.eval("(() => { const log = document.querySelector('#log'); log.scrollTop = 0; })()");
    const shot = await cdp.send("Page.captureScreenshot", { format: "png" });
    fs.writeFileSync(path.join(process.env.ATLAS_E2E_SHOT_DIR, `work-block-${w}x${h}.png`), Buffer.from(shot.data, "base64"));
  }
}
await setView(1400, 900, 1.25);

// ---- 5. square corners in every theme ----
const radii = await cdp.eval(`(() => {
  const root = document.documentElement, before = root.getAttribute('data-theme'), out = {};
  const card = document.querySelector('#log .msg.assistant .ah-card');
  for (const theme of ['', 'dedsec', 'atlasweb']) {
    if (theme) root.setAttribute('data-theme', theme); else root.removeAttribute('data-theme');
    out[theme || 'default'] = ['.ah-pill', '.ah-target', '.ah-step-details > summary', '.ah-indent', '.ah-step-pre']
      .map(sel => getComputedStyle(card.querySelector(sel)).borderTopLeftRadius).concat(getComputedStyle(card).borderTopLeftRadius);
  }
  if (before) root.setAttribute('data-theme', before); else root.removeAttribute('data-theme');
  return out;
})()`);
for (const [theme, list] of Object.entries(radii)) {
  if (list.some(r => r !== "0px")) fail(`work block has round corners in theme ${theme}`, radii);
}

// ---- 6. reload: the block comes back from the saved chat ----
await boot();
let reloaded = null;
for (let i = 0; i < 60; i++) {
  reloaded = await cdp.eval(probeSrc);
  if (reloaded.done && reloaded.rows.length) break;
  await sleep(100);
}
checkSettled(reloaded, "after reload");
const savedReason = await cdp.eval(`(${rowSel(0)}.querySelector('.ah-indent.reason') || {}).textContent || ''`);
if (savedReason !== REASON_1) fail("saved reasoning text lost after reload", savedReason);

// ---- 7. second send: reasoning stays out of the request, spinner still with reduced motion ----
await cdp.send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-motion", value: "reduce" }] });
await cdp.eval(stubSrc);
await cdp.eval(sendSrc("And the config?"));
const second = await waitSettled();
if (!second.sawLive) fail("second send: the live card never showed a spinner", second.last);
if (second.sawLive.spinAnim !== "none") fail("spinner still turns with reduced motion", second.sawLive.spinAnim);
checkSettled(second.last, "second send");
const sentBody = await cdp.eval("window.__sentBodies[0] || ''");
if (!sentBody.includes("What can llama-swap do")) fail("second request does not carry the chat history", sentBody.slice(0, 300));
if (sentBody.includes("List docs first") || sentBody.includes("Compare config") || sentBody.includes("workSteps")) {
  fail("saved reasoning was sent back to the model", sentBody.slice(0, 600));
}

// ---- 8. a live reply stays still: the reader can open a step, select text and scroll while it arrives ----
await cdp.send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-motion", value: "no-preference" }] });
await boot();
// This stream is fed by the test, one frame at a time.
await cdp.eval(`(() => {
  const realFetch = window.fetch.bind(window);
  window.__copies = 0;
  window.copyTextToClipboard = async () => { window.__copies++; return true; };
  window.fetch = (url, opts) => {
    if (!String(url).endsWith("/v1/chat/completions")) return realFetch(url, opts);
    const enc = new TextEncoder();
    const body = new ReadableStream({ start(ctrl) {
      window.__live = {
        push: f => ctrl.enqueue(enc.encode("data: " + JSON.stringify(f) + "\\n\\n")),
        end: () => { ctrl.enqueue(enc.encode("data: [DONE]\\n\\n")); ctrl.close(); },
      };
    } });
    return Promise.resolve(new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } }));
  };
})()`);
await cdp.eval("newChat()");
await cdp.eval(sendSrc("Show me a reply that is still arriving"));
for (let i = 0; i < 100 && !(await cdp.eval("Boolean(window.__live)")); i++) await sleep(50);
const push = async frame => { await cdp.eval(`window.__live.push(${JSON.stringify(frame)})`); await sleep(120); };
const paragraphs = (from, n) => content(Array.from({ length: n }, (_, i) => `Paragraph ${from + i} of the answer.\n\n`).join(""));
await push(reason("Looking at the docs."));
await push({ atlas_tool_events: [ev1] });
const liveCard = `Array.from(document.querySelectorAll('#log .msg.assistant .ah-card')).pop()`;
const toolRow = `Array.from(${liveCard}.querySelectorAll('details.ah-step-details')).find(d => d.textContent.includes('list_docs'))`;

// 8a. redraws keep the same elements, so a spinner keeps turning from where it was
await cdp.eval(`(() => { const c = ${liveCard}; window.__held = { spin: c.querySelector(':scope > summary .ah-spin'), row: (${toolRow}).querySelector('summary') }; })()`);
await sleep(900);
const held = await cdp.eval(`(() => {
  const a = window.__held.spin && window.__held.spin.getAnimations()[0];
  return { spin: Boolean(window.__held.spin && window.__held.spin.isConnected), row: window.__held.row.isConnected,
    turned: a ? a.currentTime : 0, turn: a ? a.effect.getTiming().duration : 0 };
})()`);
if (!held.spin || !held.row) fail("a redraw replaced the spinner or the step row", held);
if (!(held.turned > 800)) fail("the spinner keeps starting again", held);
if (!(held.turn >= 1000)) fail("the spinner turns too fast", held);

// 8b. a real click that is held across a redraw still opens the step
const at = await cdp.eval(`(() => { const s = (${toolRow}).querySelector('summary'); s.scrollIntoView({ block: 'center' }); const r = s.getBoundingClientRect(); return { x: r.left + 40, y: r.top + r.height / 2 }; })()`);
await cdp.send("Input.dispatchMouseEvent", { type: "mousePressed", x: at.x, y: at.y, button: "left", clickCount: 1 });
await sleep(600);
await cdp.send("Input.dispatchMouseEvent", { type: "mouseReleased", x: at.x, y: at.y, button: "left", clickCount: 1 });
await sleep(600);
if (!(await cdp.eval(`(${toolRow}).open`))) fail("a click held across a redraw did not open the step");

// 8c. after opening a step, new text does not pull the reader away from it
const logTop = () => cdp.eval("Math.round(document.querySelector('#log').scrollTop)");
const logGap = () => cdp.eval("(() => { const l = document.querySelector('#log'); return Math.round(l.scrollHeight - l.scrollTop - l.clientHeight); })()");
const readingAt = await logTop();
await push(paragraphs(0, 60));
if ((await logTop()) !== readingAt) fail("new text moved the reader away from the opened step", { before: readingAt, after: await logTop() });
if (!(await cdp.eval(`(${toolRow}).open`))) fail("the opened step closed while text arrived");

// 8d. back at the bottom, the chat follows again
await cdp.eval("(() => { const l = document.querySelector('#log'); l.scrollTop = l.scrollHeight; })()");
await sleep(150);
await push(paragraphs(60, 20));
if ((await logGap()) > 4) fail("the chat did not follow new text from the bottom", await logGap());

// 8e. scrolled up, the chat stays put, and selected text stays selected
await cdp.eval("(() => { document.querySelector('#log').scrollTop = 40; })()");
await sleep(150);
await cdp.eval(`(() => {
  const p = Array.from(document.querySelectorAll('#log .msg.assistant .body')).pop().querySelector('p');
  const range = document.createRange(); range.selectNodeContents(p);
  const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range);
})()`);
const selected = await cdp.eval("String(getSelection()).trim()");
await push(paragraphs(80, 20));
await sleep(400);
if ((await logTop()) !== 40) fail("the chat moved a reader who had scrolled up", await logTop());
if (!selected || (await cdp.eval("String(getSelection()).trim()")) !== selected) fail("new text dropped the selection", { selected, now: await cdp.eval("String(getSelection())") });

// selecting at the bottom also stops following, and clearing the selection does not start it again
await cdp.eval("(() => { getSelection().removeAllRanges(); const l = document.querySelector('#log'); l.scrollTop = l.scrollHeight; })()");
await sleep(150);
await cdp.eval(`(() => {
  const p = Array.from(Array.from(document.querySelectorAll('#log .msg.assistant .body')).pop().querySelectorAll('p')).pop();
  const range = document.createRange(); range.selectNodeContents(p);
  const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range);
})()`);
const selectedAt = await logTop();
await push(paragraphs(100, 20));
await cdp.eval("getSelection().removeAllRanges()");
await push(paragraphs(120, 20));
if ((await logTop()) !== selectedAt) fail("clearing a selection moved the reader to the end", { before: selectedAt, after: await logTop() });
await cdp.eval("(() => { document.querySelector('#log').scrollTop = 40; })()");
await sleep(150);

// 8f. the copy button copies once, however many redraws it has lived through
await cdp.eval(`(${toolRow}).querySelector('[data-copy-trace]').click()`);
await sleep(150);
if ((await cdp.eval("window.__copies")) !== 1) fail("one click copied more than once", await cdp.eval("window.__copies"));

// 8g. when the reply ends, the opened step stays open and the reader stays where they were
await cdp.eval("window.__live.end()");
for (let i = 0; i < 100 && !(await cdp.eval(probeSrc)).done; i++) await sleep(50);
if (!(await cdp.eval(probeSrc)).done) fail("the live reply never finished");
await sleep(300);
const ended = await cdp.eval(`({ card: ${liveCard}.open, row: (${toolRow}).open, top: Math.round(document.querySelector('#log').scrollTop) })`);
if (!ended.card || !ended.row) fail("the finished reply closed what the reader had open", ended);
if (Math.abs(ended.top - 40) > 4) fail("the finished reply moved the reader", ended);

// 8h. sending a new message follows again, also from further up
await cdp.eval("window.__live = null");
await cdp.eval(sendSrc("One more"));
for (let i = 0; i < 100 && !(await cdp.eval("Boolean(window.__live)")); i++) await sleep(50);
await push(paragraphs(0, 40));
if ((await logGap()) > 4) fail("a new message did not follow its reply", await logGap());
await cdp.eval("window.__live.end()");
await sleep(400);

cdp.close();
cleanup();

if (cdp.exceptions.length) {
  console.error("FAIL: pageerror exceptions:", cdp.exceptions);
  process.exit(1);
}
if (upstreamChatCalls) {
  console.error("FAIL: the page reached the upstream model, the in-page stream was not used:", upstreamChatCalls);
  process.exit(1);
}
console.log(`PASS: chat work block gate (0 pageerrors, ${second.last.msgCount} msgs, rows in order, keyboard open, saved + reloaded, reasoning not re-sent, square in 3 themes, no page scroll at 3 sizes, live reply stays still for the reader)`);
process.exit(0);
