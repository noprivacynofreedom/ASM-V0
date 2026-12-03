// Runs the React desktop shell (atlas-rust-desktop/src: top tabs, IED, CONDUIT, LLAMA-SWAP, LIVE panel, Operations)
// in plain headless Chromium, without the Tauri window.
//   - The shell is built with vite into a temporary folder and served by a small proxy of ours.
//   - The shell's chat frame points at http://127.0.0.1:8090 (hard-coded). Chromium is started with our proxy as its only
//     way out, loopback included (<-loopback>), and the proxy answers port 8090 from a test server.py. So the live app is
//     never contacted. A probe request proves this before any test runs, and the run stops if the proxy did not see it.
//   - Tauri commands (invoke) are answered by a mock the test can extend.
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { createRequire } from "node:module";
import { SHELL_ROOT, freePorts, sleep } from "./atlas_harness.mjs";

const require = createRequire(import.meta.url);
const MIME = { ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json", ".woff2": "font/woff2", ".ico": "image/x-icon" };

export { buildShell } from "./shell_build.mjs";

/**
 * The proxy every 127.0.0.1 request of the browser lands on.
 * Host 127.0.0.1:8090 -> atlas server (the test one). Any other host:port -> the built shell files.
 * `seen` lists the Host header of every request, so a test can prove where traffic went.
 */
export async function startShellProxy({ dist, atlasPort, swapPort = 0, extra = {} }) {
  dist = path.resolve(dist);
  const [port] = await freePorts(1);
  const seen = [];
  const server = http.createServer((req, res) => {
    // The browser uses us as its HTTP proxy, so req.url is the full address it wanted.
    const wanted = new URL(req.url, "http://" + (req.headers.host || "127.0.0.1"));
    const host = wanted.host;
    req.url = wanted.pathname + wanted.search;
    seen.push(host + " " + req.method + " " + wanted.pathname);
    if (host === "127.0.0.1:8090") {
      // Say "8090" to the browser and the real test port to server.py, so its own Host / Origin checks still pass.
      const headers = { ...req.headers, host: `127.0.0.1:${atlasPort}` };
      for (const h of ["origin", "referer"]) if (headers[h]) headers[h] = String(headers[h]).replace("127.0.0.1:8090", `127.0.0.1:${atlasPort}`);
      const up = http.request({ host: "127.0.0.1", port: atlasPort, path: req.url, method: req.method, headers }, r => {
        res.writeHead(r.statusCode, r.headers);
        r.pipe(res);
        res.on("close", () => r.destroy());
      });
      up.on("error", () => { try { res.writeHead(502); res.end("test server unreachable"); } catch {} });
      req.pipe(up);
      res.on("close", () => up.destroy());
      return;
    }
    if (host === "127.0.0.1:8080") {
      // The llama-swap page reads port 8080 straight from the shell. Answer it from the fake model server, with CORS.
      const cors = { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "GET,POST,OPTIONS" };
      if (!swapPort) { res.writeHead(503, cors); return res.end("no fake llama-swap"); }
      if (req.method === "OPTIONS") { res.writeHead(204, cors); return res.end(); }
      const up = http.request({ host: "127.0.0.1", port: swapPort, path: req.url, method: req.method, headers: { ...req.headers, host: `127.0.0.1:${swapPort}` } }, r => { res.writeHead(r.statusCode, { ...r.headers, ...cors }); r.pipe(res); res.on("close", () => r.destroy()); });
      up.on("error", () => { try { res.writeHead(502, cors); res.end(); } catch {} });
      req.pipe(up); res.on("close", () => up.destroy());
      return;
    }
    if (!/^127\.0\.0\.1:\d+$/.test(host)) { res.writeHead(403); return res.end("outside traffic is blocked in tests"); }
    const url = decodeURIComponent(req.url.split("?")[0]);
    if (extra[url]) return extra[url](req, res);
    let file = path.join(dist, url === "/" ? "index.html" : url);
    if (!file.startsWith(dist) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) file = path.join(dist, "index.html");
    res.writeHead(200, { "Content-Type": MIME[path.extname(file)] || "application/octet-stream", "Cache-Control": "no-store" });
    fs.createReadStream(file).pipe(res);
  });
  await new Promise(r => server.listen(port, "127.0.0.1", r));
  return { port, seen, close: () => { try { server.closeAllConnections?.(); server.close(); } catch {} } };
}

/** Answers for the Tauri commands the shell calls. Anything not listed answers null. */
export const DEFAULT_TAURI = {
  health_check: { atlas_api: true, llama_swap: true, atlas_api_detail: "test", llama_detail: "test" },
  system_metrics: { cpu_percent: 12, memory_used_bytes: 8e9, memory_total_bytes: 32e9 },
  start_legacy_services: "ready",
  gpu_telemetry: [{ name: "Test GPU", vendor: "test", vram_total_mb: 16384, vram_free_mb: 12000, utilization_percent: 37, source: "test" }],
  node_status: { node_id: "test-node", enabled: false, registered: false, remote_workloads_allowed: false, cpu_percent: 5, memory_total_mb: 32000, memory_available_mb: 20000, gpus: [], gateway_configured: false, trusted_scheduler_configured: false, sandbox_available: false, local_ledger: null },
  node_local_models: { models: [] },
  local_ops_snapshot: {},
  hexstrike_start: "started",
  hexstrike_proxy: "{}",
};

/** Runs before the shell's own scripts in every page: a stand-in for the Tauri bridge. Every command goes to the test (node). */
export function tauriInitScript() {
  return `(() => {
    window.__tauriCalls = [];
    let cb = 1;
    window.__TAURI_INTERNALS__ = {
      metadata: { currentWindow: { label: "main" }, currentWebview: { label: "main", windowLabel: "main" } },
      transformCallback: () => cb++,
      unregisterCallback: () => {},
      convertFileSrc: p => p,
      invoke: async (cmd, args) => { window.__tauriCalls.push([cmd, args]); return await window.__tauriCall(cmd, args === undefined ? null : args); },
    };
    window.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} };
  })();`;
}

/** Opens the shell: returns { page, ctx, proxy }. The chat frame is served by the test server.py. */
export async function openShell(chromium, { dist, atlas, swapPort = 0, tauri = {}, viewport = { width: 1400, height: 900 } }) {
  const proxy = await startShellProxy({ dist, atlasPort: atlas.port, swapPort });
  const browser = await chromium.launch({ proxy: { server: `http://127.0.0.1:${proxy.port}`, bypass: "<-loopback>" } });
  const ctx = await browser.newContext({ viewport });
  const answers = { ...DEFAULT_TAURI, ...tauri };
  const tauriCalls = [];
  // A command answers with a value, or with a function (args) => value that may throw. Unknown commands answer null.
  await ctx.exposeFunction("__tauriCall", async (cmd, args) => {
    tauriCalls.push([cmd, args]);
    const a = answers[cmd];
    const v = typeof a === "function" ? await a(args) : a;
    return v === undefined ? null : v;
  });
  await ctx.addInitScript(tauriInitScript());
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  page.__errors = [];
  page.on("pageerror", e => page.__errors.push(String(e && e.message || e)));
  // Proof first, on a port nothing uses: a request to it must arrive at OUR proxy. Only then is the shell opened, whose
  // chat frame asks for port 8090.
  const [probePort] = await freePorts(1);
  await page.goto("about:blank");
  await page.evaluate(p => fetch(`http://127.0.0.1:${p}/__probe`, { mode: "no-cors" }).catch(() => null), probePort);
  if (!proxy.seen.some(s => s.startsWith(`127.0.0.1:${probePort} GET /__probe`))) {
    await browser.close(); proxy.close();
    throw new Error("the browser proxy did not receive the 127.0.0.1 request to the test proxy; stopped before opening the shell");
  }
  await page.goto("http://127.0.0.1:1420/");
  await page.waitForSelector(".app-frame", { timeout: 20000 });
  return { page, ctx, browser, proxy, tauriCalls, close: async () => { await browser.close().catch(() => {}); proxy.close(); } };
}
