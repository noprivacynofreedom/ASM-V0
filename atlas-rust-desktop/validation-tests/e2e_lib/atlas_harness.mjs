// Shared helpers for the regression browser tests (the e2e_reg_*.mjs files).
// A test gets: two free ports picked by the OS, a fake model server written here (it can stream slowly,
// stream reasoning, answer from a script, and it records every request), a real server.py on an empty
// temporary data folder, and a headless Chromium. Nothing here touches the live app ports (8080, 8090),
// the user's data folder or the internet.
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const GLOBAL = ["/opt/node22/lib/node_modules", "/usr/local/lib/node_modules", "/usr/lib/node_modules"];

export const HERE = path.dirname(fileURLToPath(import.meta.url));
export const VALIDATION = path.join(HERE, "..");
export const APP = path.join(VALIDATION, "..", "src-tauri", "resources", "atlas");
export const SHELL_ROOT = path.join(VALIDATION, "..");
export const sleep = ms => new Promise(r => setTimeout(r, ms));

export function loadPlaywright() {
  try { return require("playwright"); } catch { return require(require.resolve("playwright", { paths: GLOBAL })); }
}
export function loadAxe() {
  return fs.readFileSync(require.resolve("axe-core/axe.min.js"), "utf8");
}

/** Ports the OS says are free right now. All are held open until all are known, so they differ. */
export async function freePorts(n) {
  const held = await Promise.all(Array.from({ length: n }, () => new Promise(r => { const s = net.createServer(); s.listen(0, "127.0.0.1", () => r(s)); })));
  const ports = held.map(s => s.address().port);
  await Promise.all(held.map(s => new Promise(r => s.close(r))));
  const live = ports.filter(p => p === 8080 || p === 8090);
  if (live.length) return freePorts(n);
  return ports;
}

/**
 * A fake llama-swap. `script(req, state)` may return one of:
 *   { text, reasoning, delayMs, chunks }      a normal stream (default: "Hello from the fake model.")
 *   { endless: true, delayMs }                 keeps writing words until the client goes away
 *   { empty: true }                            a stream with no text
 *   { toolCall: { name, args } }               the model asks for one tool (the tool is really run by server.py)
 * Every chat request body is kept in `calls`.
 */
export function startFakeModel(port, { models = ["assist", "coder"], script } = {}) {
  const calls = [];
  const state = { open: 0, wrote: 0 };
  const json = (res, code, obj) => { const b = JSON.stringify(obj); res.writeHead(code, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(b) }); res.end(b); };
  const server = http.createServer((req, res) => {
    const url = req.url.split("?")[0];
    if (req.method === "GET") {
      if (url === "/v1/models") return json(res, 200, { object: "list", data: models.map((id, i) => ({ id, object: "model", status: { value: i === 0 ? "loaded" : "unloaded" } })) });
      if (url === "/running") return json(res, 200, { running: [{ model: models[0], state: "ready" }] });
      if (url === "/health") return json(res, 200, { status: "ok" });
      if (url.endsWith("/props")) return json(res, 200, { default_generation_settings: { n_ctx: 8192 }, modalities: { vision: false } });
      return json(res, 404, { error: "not found" });
    }
    let raw = "";
    req.on("data", c => { raw += c; });
    req.on("end", () => {
      let body = {};
      try { body = JSON.parse(raw || "{}"); } catch {}
      if (url.endsWith("/tokenize")) return json(res, 200, { tokens: Array.from({ length: Math.ceil(String(body.content || "").length / 4) }, (_, i) => i) });
      if (url.endsWith("/apply-template")) return json(res, 200, { prompt: JSON.stringify(body.messages || []) });
      if (url !== "/v1/chat/completions") return json(res, 404, { error: "not found" });
      calls.push(body);
      const plan = (script && script(body, state)) || {};
      const sse = o => { try { res.write("data: " + JSON.stringify(o) + "\n\n"); } catch {} };
      if (!body.stream) {
        const text = plan.text ?? "Hello from the fake model.";
        return json(res, 200, { id: "x", object: "chat.completion", model: body.model, choices: [{ index: 0, message: { role: "assistant", content: text }, finish_reason: "stop" }], usage: { prompt_tokens: 5, completion_tokens: 5, total_tokens: 10 } });
      }
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      state.open++;
      let closed = false;
      res.on("close", () => { closed = true; state.open--; });
      const delay = plan.delayMs ?? 20;
      (async () => {
        if (plan.empty) { sse({ choices: [{ index: 0, delta: {}, finish_reason: "stop" }] }); res.write("data: [DONE]\n\n"); return res.end(); }
        for (const r of (plan.reasoningChunks || (plan.reasoning ? [plan.reasoning] : []))) { if (closed) return; sse({ choices: [{ index: 0, delta: { reasoning_content: r } }] }); await sleep(delay); }
        if (plan.toolCall) {
          sse({ choices: [{ index: 0, delta: { tool_calls: [{ index: 0, id: "call_reg_1", type: "function", function: { name: plan.toolCall.name, arguments: JSON.stringify(plan.toolCall.args || {}) } }] } }] });
          sse({ choices: [{ index: 0, delta: {}, finish_reason: "tool_calls" }], usage: { prompt_tokens: 5, completion_tokens: 3, total_tokens: 8 } });
          res.write("data: [DONE]\n\n"); return res.end();
        }
        if (plan.endless) {
          for (let i = 0; !closed; i++) { sse({ choices: [{ index: 0, delta: { content: "word" + i + " " } }] }); state.wrote++; await sleep(delay); }
          return res.end();
        }
        const parts = plan.chunks || (plan.text ?? "Hello from the fake model.").split(/(?<= )/);
        for (const p of parts) { if (closed) return; sse({ choices: [{ index: 0, delta: { content: p } }] }); state.wrote++; await sleep(delay); }
        sse({ choices: [{ index: 0, delta: {}, finish_reason: "stop" }], usage: { prompt_tokens: 5, completion_tokens: parts.length, total_tokens: 5 + parts.length }, timings: { predicted_n: parts.length, prompt_n: 5 } });
        res.write("data: [DONE]\n\n"); res.end();
      })();
    });
  });
  return new Promise(resolve => server.listen(port, "127.0.0.1", () => resolve({ server, calls, state, close: () => { try { server.closeAllConnections?.(); server.close(); } catch {} } })));
}

const KEY_NAMES = ["GEMINI_API_KEY", "VERTEX_API_KEY", "GOOGLE_CLOUD_API_KEY", "OPENROUTER_API_KEY", "GROQ_API_KEY", "CEREBRAS_API_KEY", "MISTRAL_API_KEY", "GITHUB_TOKEN", "GH_MODELS_KEY", "XAI_API_KEY", "GROK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"];
/** The environment a test server gets: no real cloud keys, no proxy, no cloud switches from the developer PC. */
function cleanEnv(extra) {
  const e = { ...process.env };
  for (const k of Object.keys(e)) if (KEY_NAMES.includes(k) || /^(ATLAS_CLOUD|ATLAS_GEMINI|ATLAS_VERTEX|ATLAS_REVIEW_LOCAL|ATLAS_SWARM_CLOUD_OFFLOAD)/.test(k) || /^(https?|all)_proxy$/i.test(k)) delete e[k];
  e.ATLAS_CLOUD_KEYS_FILE = "";
  return { ...e, ...extra };
}

/** A real server.py on an empty data folder. `settings` is merged into settings.json. */
export async function startAtlas({ upstream, port, settings = {}, env = {}, state = null }) {
  const data = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-reg-"));
  fs.writeFileSync(path.join(data, "settings.json"), JSON.stringify({ server_port: port, upstream_port: upstream, embedding_model: "", mcp_auto_tools: false, ...settings }));
  if (state) fs.writeFileSync(path.join(data, "data.json"), JSON.stringify(state));
  const py = process.platform === "win32" ? "python" : "python3";
  const child = spawn(py, ["server.py"], {
    cwd: APP,
    env: cleanEnv({ ATLAS_DATA_DIR: data, ATLAS_OBSERVABILITY_DB: path.join(data, "o.sqlite3"), ATLAS_WRITE_APPROVAL: "auto", ...env }),
    stdio: "ignore",
  });
  const url = `http://127.0.0.1:${port}/`;
  let ok = false;
  for (let i = 0; i < 150 && !ok; i++) {
    try {
      const r = await fetch(url + "api/system/runtime");
      if (r.ok) { const j = await r.json(); ok = path.basename(String(j.data_dir)) === path.basename(data) && j.upstream_port === upstream; }
    } catch {}
    if (!ok) await sleep(150);
  }
  if (!ok) { try { child.kill(); } catch {} throw new Error("server.py did not start on its own data folder"); }
  return { url, port, data, child, stop() { try { child.kill(); } catch {} try { fs.rmSync(data, { recursive: true, force: true }); } catch {} } };
}

/** Small test runner: named checks, a summary line, exit code 1 when any failed. */
export function makeRunner(title) {
  const results = [];
  // run(name, fn, { expectedFailure: "why" }) marks a known bug. It must still fail (XFAIL, the run stays green).
  // When it starts to pass (XPASS) the run says so and stays green: remove the mark then.
  const run = async (name, fn, opts = {}) => {
    if (process.env.TEST_FILTER && !name.includes(process.env.TEST_FILTER)) return;   // TEST_FILTER=live-resize runs one check
    try {
      await fn();
      if (opts.expectedFailure) { results.push([name, true, null, "xpass"]); console.log("XPASS (the bug looks fixed, remove expectedFailure):", name); }
      else { results.push([name, true]); console.log("PASS:", name); }
    } catch (e) {
      const msg = String(e && e.message || e).split("\n")[0];
      if (opts.expectedFailure) { results.push([name, true, e, "xfail"]); console.log("XFAIL (known bug: " + opts.expectedFailure + "):", name, "-", msg); }
      else { results.push([name, false, e]); console.log("FAIL:", name, "-", msg); if (process.env.DEBUG_STACK) console.log(String(e && e.stack).split("\n").slice(0, 6).join("\n")); }
    }
  };
  const finish = () => {
    const bad = results.filter(r => !r[1]);
    const xf = results.filter(r => r[3] === "xfail").length;
    console.log(`\n${title}: ${results.length - bad.length}/${results.length} passed` + (xf ? ` (${xf} known bug${xf > 1 ? "s" : ""} marked as expected failures)` : ""));
    return bad.length ? 1 : 0;
  };
  return { run, finish, results };
}

export function ensure(cond, msg) { if (!cond) throw new Error(msg); }

/** A fresh page on the chat, ready to type. Collects uncaught errors in `page.__errors`. */
export async function openChat(browser, url, { viewport = { width: 1400, height: 900 }, ctx = {} } = {}) {
  const context = await browser.newContext({ viewport, ...ctx });
  const page = await context.newPage();
  page.__errors = [];
  page.on("pageerror", e => page.__errors.push(String(e && e.message || e)));
  await page.goto(url);
  await page.waitForFunction(() => document.querySelector("#input") && typeof S === "object" && S.bots && S.bots.length, null, { timeout: 20000 });
  return page;
}

export const pageNeverScrolls = page => page.evaluate(() => { const s = document.scrollingElement; return s.scrollHeight <= s.clientHeight && s.scrollWidth <= s.clientWidth; });
