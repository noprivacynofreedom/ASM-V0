// Shared helper for the headless checks of the desktop shell (atlas-rust-desktop/src, built into dist/).
// It never touches the real Atlas: the browser is pointed at THIS process as its HTTP proxy, so every request
// to 127.0.0.1:8090 (Atlas), :8091 (hw proxy) and :8080 (llama-swap) is answered by a fake, and the built shell
// itself is served from dist/. Tauri's invoke() is replaced by a Node function.
// Needs: npm run build (dist/), Playwright (NODE_PATH or atlas-rust-desktop/node_modules).
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
let chromium;
try { ({ chromium } = require("playwright")); } catch { ({ chromium } = require(require.resolve("playwright", { paths: ["/opt/node22/lib/node_modules", "/usr/local/lib/node_modules", "/usr/lib/node_modules"] }))); }

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const DIST = path.join(HERE, "..", "dist");
const MIME = { ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json", ".woff2": "font/woff2" };

export const json = (obj, status = 200, headers = {}) => ({ status, headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(obj) });
export const html = (body) => ({ status: 200, headers: { "Content-Type": "text/html; charset=utf-8" }, body });

/**
 * routes(req) gets { method, host, port, path, query, body } for every proxied request and returns
 * { status, headers, body } or { sse: (write, end) => cleanup } or undefined (404).
 * invoke(cmd, args) answers Tauri commands.
 */
export async function launchShell({ routes, invoke, viewport = { width: 1400, height: 900 }, storage = {} }) {
  if (!fs.existsSync(path.join(DIST, "index.html"))) throw new Error("dist/ is missing: run `npm run build` in atlas-rust-desktop first");
  const seen = [];
  const sseClosers = new Set();
  const server = http.createServer((req, res) => {
    const target = new URL(req.url.startsWith("http") ? req.url : `http://127.0.0.1:${server.address().port}${req.url}`);
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", async () => {
      const own = Number(target.port) === server.address().port;
      const info = { method: req.method, host: target.hostname, port: Number(target.port), path: target.pathname, query: target.search, body: Buffer.concat(chunks).toString("utf8") };
      if (!own) seen.push(`${info.method} ${info.port}${info.path}`);
      let out;
      if (own) {
        let file = path.join(DIST, decodeURIComponent(target.pathname === "/" ? "/index.html" : target.pathname));
        if (!file.startsWith(DIST) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) { res.writeHead(404); res.end("not found"); return; }
        res.writeHead(200, { "Content-Type": MIME[path.extname(file)] || "application/octet-stream" });
        res.end(fs.readFileSync(file));
        return;
      }
      if (req.method === "OPTIONS") {  // CORS preflight of a JSON POST: the real Atlas answers it for the local pages
        res.writeHead(204, { "Access-Control-Allow-Origin": req.headers.origin || "*", "Access-Control-Allow-Methods": "GET, POST, PUT, OPTIONS", "Access-Control-Allow-Headers": "Content-Type" });
        res.end();
        return;
      }
      try { out = await routes(info); } catch (e) { out = json({ error: String(e) }, 500); }
      if (!out) { res.writeHead(404, { "Content-Type": "text/plain" }); res.end("no fake for " + info.port + info.path); return; }
      if (out.sse) {
        res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store", "Access-Control-Allow-Origin": req.headers.origin || "*" });
        res.write(": open\n\n");
        const close = out.sse((chunk) => res.write(chunk), () => res.end());
        sseClosers.add(() => { try { close && close(); res.end(); } catch {} });
        req.on("close", () => { try { close && close(); } catch {} });
        return;
      }
      res.writeHead(out.status, { "Access-Control-Allow-Origin": req.headers.origin || "*", ...out.headers });
      res.end(out.body);
    });
  });
  // The browser must never reach a real HTTPS or CONNECT target either.
  server.on("connect", (req, socket) => { socket.destroy(); });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const port = server.address().port;

  const browser = await chromium.launch({
    proxy: { server: `http://127.0.0.1:${port}` },
    args: ["--proxy-bypass-list=<-loopback>"],
  });
  const context = await browser.newContext({ viewport });
  const calls = [];
  await context.exposeFunction("__tauriInvoke", async (cmd, args) => { calls.push({ cmd, args }); return invoke(cmd, args || {}); });
  await context.addInitScript((store) => {
    try { for (const [k, v] of Object.entries(store)) localStorage.setItem(k, v); } catch {}
    window.__TAURI_INTERNALS__ = {
      invoke: (cmd, args) => window.__tauriInvoke(cmd, args),
      transformCallback: () => 0, unregisterCallback: () => {}, convertFileSrc: (p) => p,
      metadata: { currentWindow: { label: "main" }, currentWebview: { label: "main", windowLabel: "main" } },
    };
  }, storage);
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  return {
    page, context, calls, seen, errors, port,
    url: `http://127.0.0.1:${port}/`,
    async close() { for (const c of sseClosers) c(); await browser.close(); server.close(); },
  };
}

export function ok(cond, label, extra = "") {
  console.log(`${cond ? "PASS" : "FAIL"} ${label}${extra ? "  " + extra : ""}`);
  if (!cond) process.exitCode = 1;
  return cond;
}
