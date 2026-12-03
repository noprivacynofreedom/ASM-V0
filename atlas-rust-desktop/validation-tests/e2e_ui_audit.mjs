// UI audit of the chat page. A plain script: it finds every control by itself and uses each one like a person would.
// No AI model takes part. A new button is tested on the next run without any change to this file.
//
// Three passes, one per way of using the app. Each pass gets its own server and its own empty data folder.
//   keyboard  1400x900        Tab to every control, Enter to use it, Escape to close, focus must come back.
//   mouse     1280x800 x1.5   Real clicks. A control that is covered or off screen fails the click.
//   touch     390x844 phone   Real taps, phone width. Sidebar controls are reached through the drawer.
// On the start page, on every dialog or panel that a control opens, and on a chat with a reply:
//   - axe-core, WCAG 2.0 / 2.1 / 2.2 levels A and AA (names, labels, contrast, roles, target size, ...)
//   - the page itself never scrolls (CLAUDE.md section 8) and the dialog or panel fits in the window
//   - every focused control shows a focus ring, and focus stays inside a modal dialog
//   - no JavaScript error, no failed request, no HTTP 5xx
// Also: send a message and get a reply (fake model), and no endless animation under "reduce motion".
// Coverage is counted. A control that was found but not used is a failure, unless SKIP names it with a reason.
//
// Not covered: controls INSIDE dialogs and panels are checked (axe, focus, size) but not pressed, because some
// of them act on the real PC (git sync, runtime control, night dev). The React frame pages (Operations,
// Atlas Node) and the installed atlas-desktop.exe are not opened. Whether a screen is easy to understand
// is a human question.
//
// Run:  node atlas-rust-desktop/validation-tests/e2e_ui_audit.mjs
// Needs Python 3, Playwright and axe-core (npm install in atlas-rust-desktop).
// Optional: SLOW=<n> (slow the CPU n times), ONLY=keyboard|mouse|touch, REPORT=<file.json>, KNOWN=<file.json> (default ui_audit_known.json).
import { spawn } from "node:child_process";
import fs from "node:fs"; import os from "node:os"; import path from "node:path";
import net from "node:net";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
const require = createRequire(import.meta.url);
const GLOBAL = ["/opt/node22/lib/node_modules", "/usr/local/lib/node_modules", "/usr/lib/node_modules"];
let chromium;
try { ({ chromium } = require("playwright")); } catch { ({ chromium } = require(require.resolve("playwright", { paths: GLOBAL }))); }
const HERE = path.dirname(fileURLToPath(import.meta.url));
const AXE = fs.readFileSync(require.resolve("axe-core/axe.min.js"), "utf8");
const APP = path.join(HERE, "..", "src-tauri", "resources", "atlas");
const WCAG = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];
const PASSES = [
  { name: "keyboard", ctx: { viewport: { width: 1400, height: 900 } } },
  { name: "mouse", ctx: { viewport: { width: 1280, height: 800 }, deviceScaleFactor: 1.5 } },
  { name: "touch", ctx: { viewport: { width: 390, height: 844 }, deviceScaleFactor: 3, hasTouch: true, isMobile: true } },
].filter(p => !process.env.ONLY || p.name === process.env.ONLY);
// Controls that are found but not pressed. Each one needs a reason.
const SKIP = { "#send": "used by the send-a-message check", "#voice": "needs a microphone" };
// Places whose controls are pressed after another control reveals them (the phone drawer).
// Dialogs and panels are NOT here: some of their buttons act on the real PC.
const PRESS_INSIDE = ["#side"];
const LAST = /delete|archive|clear|remove/i;   // pressed last: they remove things that other controls need

// Runs inside the page. It reads the page. It scrolls a control into view to learn if a person can get to it.
function inPage() {
  const SEL = 'button,a[href],input:not([type=hidden]),select,textarea,summary,[role=button],[role=tab],[tabindex]:not([tabindex="-1"])';
  const shown = e => !!e.checkVisibility && e.checkVisibility({ checkVisibilityCSS: true, checkOpacity: true });
  const onScreen = e => { const r = e.getBoundingClientRect(); return r.width >= 4 && r.height >= 4 && r.right > 0 && r.bottom > 0 && r.left < innerWidth && r.top < innerHeight; };
  const reach = e => { if (!shown(e)) return false; if (!onScreen(e)) e.scrollIntoView({ block: "nearest", inline: "nearest" }); return onScreen(e); };
  // A name for a control that stays the same when its text changes ("0 chats" -> "1 chats").
  const raw = e => e.id ? "#" + e.id : e.dataset.botId ? "bot|" + (e.querySelector(".ttl")?.textContent || "").replace(/^[\d\s/]+/, "").trim()
    : e.tagName.toLowerCase() + "|" + (e.getAttribute("aria-label") || e.textContent || e.title || e.name || "").trim().replace(/\s+/g, " ").replace(/\d+/g, "N").slice(0, 60);
  const modal = () => [...document.querySelectorAll("dialog[open]")].filter(d => d.matches(":modal")).pop();
  const all = root => { const m = modal(), seen = {};
    return [...(root || document).querySelectorAll(SEL)].filter(e => !e.disabled && !e.closest("[inert]") && (!m || m.contains(e)) && reach(e))
      .map(e => { const k = raw(e); seen[k] = (seen[k] || 0) + 1; return { e, key: seen[k] > 1 ? k + " (" + seen[k] + ")" : k }; }); };
  const kind = e => e.matches("input,select,textarea") ? "field" : e.matches("a[href]") ? "link" : "button";
  const surf = () => [...document.querySelectorAll("dialog[open]")].concat(
    [...document.querySelectorAll("section[id],aside[id],[role=dialog]:not(dialog)[id],[role=menu][id]")].filter(e => shown(e) && onScreen(e) && !e.closest("dialog")));
  window.__ua = {
    list: sel => all(sel ? document.querySelector(sel) : null).map(c => ({ key: c.key, kind: kind(c.e), tab: c.e.tabIndex >= 0,
      expands: c.e.hasAttribute("aria-expanded") || c.e.hasAttribute("aria-haspopup") })),
    find: key => (all().find(c => c.key === key) || {}).e || null,
    focused: () => { const a = document.activeElement; if (!a || a === document.body) return null;
      const c = all().find(c => c.e === a), s = getComputedStyle(a);
      return { key: c ? c.key : raw(a), ring: (s.outlineStyle !== "none" && parseFloat(s.outlineWidth) >= 1) || s.boxShadow !== "none", inModal: !modal() || modal().contains(a) }; },
    surfaces: () => surf().map(e => "#" + e.id),
    expanded: key => { const e = (all().find(c => c.key === key) || {}).e; return !!e && e.getAttribute("aria-expanded") === "true"; },
    // Of a list of surfaces, keep the outer ones (a panel, not the sections inside it).
    outer: ids => ids.filter(i => !ids.some(j => j !== i && document.querySelector(j).contains(document.querySelector(i)))),
    layout: sel => { const s = document.scrollingElement, r = sel ? document.querySelector(sel).getBoundingClientRect() : null;
      return { pageScrolls: s.scrollHeight > s.clientHeight || s.scrollWidth > s.clientWidth,
        outside: !!r && (r.left < -1 || r.top < -1 || r.right > innerWidth + 1 || r.bottom > innerHeight + 1), isDialog: !!sel && document.querySelector(sel).matches("dialog") }; },
    endless: () => document.getAnimations().filter(a => a.playState === "running" && a.effect && a.effect.getComputedTiming().iterations === Infinity && a.effect.target && shown(a.effect.target) && onScreen(a.effect.target))
      .map(a => raw(a.effect.target) + " " + (a.animationName || "")),
  };
}

const py = process.platform === "win32" ? "python" : "python3";
const procs = [];
process.on("exit", () => procs.forEach(p => p.kill()));
// The OS picks two free ports. Both stay open until both are known, so they differ.
async function freePorts() {
  const held = await Promise.all([0, 1].map(() => new Promise(r => { const s = net.createServer(); s.listen(0, "127.0.0.1", () => r(s)); })));
  const ports = held.map(s => s.address().port);
  await Promise.all(held.map(s => new Promise(r => s.close(r))));
  return ports;
}
const alive = p => p.exitCode === null && p.signalCode === null;
const getJson = u => fetch(u).then(r => r.json()).catch(() => null);
async function startApp() {
  const [fake, port] = await freePorts(), url = `http://127.0.0.1:${port}/`;
  const data = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-ui-audit-"));
  // A throwaway git folder. Without it the server finds this checkout, and a pressed "send to inbox" button
  // writes test text into the real INBOX.md, which agents act on.
  const repo = path.join(data, "repo");
  fs.mkdirSync(path.join(repo, ".git"), { recursive: true });
  fs.writeFileSync(path.join(data, "settings.json"), JSON.stringify({ server_port: port, upstream_port: fake, embedding_model: "", mcp_auto_tools: false, workspace_dir: repo }));
  const mine = [spawn(py, [path.join(HERE, "fake_llama_swap.py"), String(fake), "8192"], { stdio: "ignore" }),
    spawn(py, ["server.py"], { cwd: APP, env: { ...process.env, ATLAS_DATA_DIR: data, ATLAS_BRAIN_REPO: repo, ATLAS_PROJECT_ROOT: repo, ATLAS_BRAIN_VAULT: "", ATLAS_BRAIN_DB: "", ATLAS_OBSERVABILITY_DB: path.join(data, "o.sqlite3") }, stdio: "ignore" })];
  procs.push(...mine);
  const stop = () => Promise.all(mine.map(p => alive(p) && new Promise(r => { p.once("exit", r); p.kill(); })));
  // Ready only when OUR two processes answer: the app reports this run's new data folder, and the fake model has had no chat yet.
  for (let i = 0; i < 100 && mine.every(alive); i++) {
    const [app, model] = await Promise.all([getJson(url + "api/system/runtime"), getJson(`http://127.0.0.1:${fake}/_last`)]);
    if (app && path.basename(String(app.data_dir)) === path.basename(data) && app.upstream_port === fake && model && model.count === 0 && mine.every(alive)) return { url, stop };
    await new Promise(r => setTimeout(r, 150));
  }
  console.error(`FAIL: the test servers did not start on ports ${fake} and ${port}`); process.exit(1);
}

// The run must leave these files of the real checkout as they were.
const GUARDED = ["INBOX.md", "IDEA_STREAM.md", "BRAIN_SNAPSHOT.md"].map(f => path.join(HERE, "..", "..", f));
const readAll = () => GUARDED.map(f => fs.existsSync(f) ? fs.readFileSync(f, "utf8") : "");
const before = readAll();

const findings = new Map();   // "rule | where" -> { rule, where, detail, passes:Set }
const add = (pass, rule, where, detail = "") => { const k = rule + " | " + where; if (!findings.has(k)) findings.set(k, { rule, where, detail, passes: new Set() }); findings.get(k).passes.add(pass); };
const stats = {};
const settle = page => page.waitForTimeout(160);

async function axe(page, pass, where, sel) {
  // Rules that axe marks "experimental" stay off, as in axe's own default: they give false alarms on rich buttons.
  const r = await page.evaluate(([s, tags]) => axe.run(s ? { include: [s] } : document, { runOnly: { type: "tag", values: tags },
    rules: Object.fromEntries(axe.getRules(["experimental"]).map(x => [x.ruleId, { enabled: false }])) }), [sel || null, WCAG]);
  for (const v of r.violations) for (const n of v.nodes) add(pass, "axe:" + v.id, n.target.join(" ").replace(/data-bot-id="[^"]+"/, "data-bot-id"),
    `${v.help} (${v.impact}). ${(n.failureSummary || "").replace(/\s+/g, " ").slice(0, 170)} Seen in: ${where}`);
}
async function layout(page, pass, where, sel) {
  const l = await page.evaluate(s => __ua.layout(s), sel || null);
  if (l.pageScrolls) add(pass, "page-scrolls", where, "the page itself scrolls");
  if (l.outside) add(pass, "outside-window", where, "does not fit inside the window");
  return l;
}
// Tab through everything that can take focus. Every control must be reached and must show a focus ring.
async function tabWalk(page, pass, where, sel) {
  const want = (await page.evaluate(s => __ua.list(s), sel || null)).filter(c => c.tab).map(c => c.key);
  const seen = new Set();
  for (let i = 0; i < want.length * 2 + 12; i++) {
    await page.keyboard.press("Tab");
    const f = await page.evaluate(() => __ua.focused());
    if (!f) continue;
    if (!f.ring) add(pass, "no-focus-ring", f.key, "takes keyboard focus but shows no outline. Seen in: " + where);
    if (!f.inModal) add(pass, "focus-leaves-dialog", where, "Tab moved focus out of the open dialog to " + f.key);
    if (seen.has(f.key) && want.every(k => seen.has(k))) break;
    seen.add(f.key);
  }
  for (const k of want) if (!seen.has(k)) add(pass, "not-reachable-by-tab", k, "Tab never reaches it. Seen in: " + where);
}
async function load(page, url) {
  await page.goto(url);
  await page.waitForFunction(() => [...document.querySelectorAll("#hdrModel option")].some(o => o.value === "assist"), null, { timeout: 15000 });
  await page.evaluate(AXE);
  await settle(page);
}
// Reach a control with the Tab key only, like a keyboard user. focus() would also land on controls that Tab skips.
// A widget that moves focus with the arrow keys instead would be reported here. The page has none today.
async function tabTo(page, el) {
  const max = await page.evaluate(() => __ua.list().length * 2 + 12);
  for (let i = 0; i <= max; i++) {
    if (await el.evaluate(e => document.activeElement === e)) return true;
    await page.keyboard.press("Tab");
  }
  return false;
}
// Use one control the way this pass uses the app. true = used, false = could not be used, null = not on the page.
async function press(page, P, c, again = true) {
  const el = (await page.evaluateHandle(k => __ua.find(k), c.key)).asElement();
  if (!el) return null;
  try {
    if (P === "keyboard") {
      if (!await tabTo(page, el)) {
        if (again && !await el.evaluate(e => e.isConnected)) return press(page, P, c, false);   // redrawn while tabbing
        add(P, "not-reachable-by-tab", c.key, "Tab never reaches it. Seen in: " + page.step); return false; }
      const f = await page.evaluate(() => __ua.focused());
      if (!f.ring) add(P, "no-focus-ring", c.key, "takes keyboard focus but shows no outline. Seen in: " + page.step);
      if (c.kind !== "field") await page.keyboard.press("Enter");
    } else await (P === "touch" ? el.tap({ timeout: 2500 }) : el.click({ timeout: 2500 }));
  } catch (e) { if (again && /not attached/.test(String(e.message))) return press(page, P, c, false);
    add(P, "cannot-" + (P === "touch" ? "tap" : "click"), c.key, String(e.message || e).split("\n")[0].slice(0, 160)); return false; }
  await settle(page);
  return true;
}
// Press every control of one page state. restore() brings the state back after a control changed it.
async function crawl(page, P, st, state, restore, known) {
  const home = page.url();
  const base = await page.evaluate(() => __ua.surfaces());
  const everything = await page.evaluate(() => __ua.list());
  const first = everything.filter(c => !known.has(c.key));
  // Delete comes before Archive: an archived chat hides its own Delete button.
  const queue = first.filter(c => !LAST.test(c.key)).concat(first.filter(c => LAST.test(c.key)).reverse()).map(c => ({ ...c, path: [] }));
  for (const c of queue) known.add(c.key);
  const drawers = new Set();   // a drawer gives its controls once, on its first opening
  const open = async c => { for (const k of c.path) await press(page, P, { key: k, kind: "button" }); return press(page, P, c); };
  for (let i = 0; i < queue.length; i++) {
    const c = queue[i];
    page.step = `${state}: ${c.path.concat(c.key).join(" > ")}`;
    st.found++;
    if (SKIP[c.key]) { st.skipped++; continue; }
    let ok = await open(c);
    if (ok === null) { await restore(); ok = await open(c); }
    if (ok === null) { add(P, "control-vanished", c.key, "seen in '" + state + "', gone before it could be used. Chat list now: " + (await page.evaluate(() => __ua.list("#chats").map(x => x.key).join(" ; "))).slice(0, 300)); continue; }
    if (!ok) { await restore(); continue; }
    st.used++;
    if (page.url() !== home) { st.resets++; await restore(); continue; }
    const ignore = c.path.length ? base.concat(PRESS_INSIDE) : base;   // the drawer is not "opened" by a control inside it
    const opened = await page.evaluate(b => __ua.outer(__ua.surfaces().filter(s => !b.includes(s))), ignore);
    for (const s of opened) {
      st.opened++;
      const where = `${s} (opened by ${c.key})`;
      await axe(page, P, where, s);
      const l = await layout(page, P, where, s);
      const inner = await page.evaluate(x => __ua.list(x), s);
      if (PRESS_INSIDE.includes(s)) { if (!drawers.has(s)) for (const n of inner) if (!known.has(n.key)) { known.add(n.key); queue.push({ ...n, path: [c.key] }); } }
      else st.checkedInside += inner.length;
      drawers.add(s);
      if (P === "keyboard" && l.isDialog) await tabWalk(page, P, where, s);
    }
    // Escape closes what opened, and focus goes back to the control that opened it.
    if (opened.length && P !== "touch") {
      await page.keyboard.press("Escape"); await settle(page);
      const left = (await page.evaluate(() => __ua.surfaces())).filter(s => opened.includes(s));
      const mustClose = left.filter(s => /Dlg$|^#dlg$/.test(s));
      if (mustClose.length) add(P, "escape-does-not-close", mustClose.join(","), "still open after Escape (opened by " + c.key + ")");
      if (c.expands && await page.evaluate(k => __ua.expanded(k), c.key)) add(P, "escape-does-not-close", c.key, "aria-expanded is still true after Escape");
      if (!left.length && P === "keyboard") { const f = await page.evaluate(() => __ua.focused());
        if (!f || f.key !== c.key) add(P, "focus-not-returned", c.key, "after Escape the focus is on " + (f ? f.key : "nothing")); }
    }
    const now = await page.evaluate(() => ({ s: __ua.surfaces(), n: __ua.list().length }));
    if (now.s.some(s => !base.includes(s)) || now.n !== everything.length) { st.resets++; await restore(); }
  }
}

const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN || undefined });
for (const pass of PASSES) {
  const P = pass.name, st = stats[P] = { found: 0, used: 0, skipped: 0, opened: 0, checkedInside: 0, resets: 0 }, t0 = Date.now();
  const app = await startApp();
  const ctx = await browser.newContext(pass.ctx);
  await ctx.addInitScript(inPage);
  const page = await ctx.newPage();
  if (process.env.SLOW) await (await ctx.newCDPSession(page)).send("Emulation.setCPUThrottlingRate", { rate: Number(process.env.SLOW) });
  page.step = "load";
  page.on("pageerror", e => add(P, "js-error", page.step, String(e).slice(0, 200)));
  page.on("console", m => { if (m.type() === "error" && !/Failed to load resource/.test(m.text())) add(P, "console-error", page.step, m.text().slice(0, 200)); });
  page.on("response", r => { if (r.status() >= 500) add(P, "http-5xx", page.step, r.status() + " " + r.url().replace(app.url, "/")); });
  page.on("requestfailed", r => { if (!/ERR_ABORTED|ERR_NO_BUFFER_SPACE/.test(r.failure()?.errorText || "")) add(P, "request-failed", page.step, r.url().replace(app.url, "/") + " " + r.failure()?.errorText); });
  page.on("dialog", d => d.dismiss());      // alert / confirm / prompt
  page.on("filechooser", () => {});          // the file picker opens inside the browser, not on the PC
  await load(page, app.url);

  // 1. Start page: rules, layout, Tab order. Then use every control once.
  await axe(page, P, "start page");
  await layout(page, P, "start page");
  if (P === "keyboard") await tabWalk(page, P, "start page");
  const known = new Set();
  await crawl(page, P, st, "start page", () => load(page, app.url), known);

  // 2. Send a message, get a reply. Then use every control that the reply added (copy, retry, pin, delete, ...).
  const send = async () => {
    await load(page, app.url);
    // Always the same state: one chat. Without this the message goes into whatever chat the last control left open
    // (a branch, an old chat), and the buttons that name the chat are not there any more.
    await page.evaluate(() => { S.chats = []; S.chat = null; save(); renderAll(); });
    const before = await page.locator("#log .msg.assistant").count();
    await page.locator("#input").fill("UI audit: say hello");
    if (P === "keyboard") await page.keyboard.press("Enter"); else await (P === "touch" ? page.locator("#send").tap() : page.locator("#send").click());
    await page.waitForFunction(k => { const m = document.querySelectorAll("#log .msg.assistant"); return m.length > k && m[m.length - 1].textContent.trim().length > 0; }, before, { timeout: 20000 });
    await page.waitForTimeout(700);
  };
  page.step = "send a message";
  try {
    await send();
    await axe(page, P, "chat with a reply");
    await layout(page, P, "chat with a reply");
    await crawl(page, P, st, "chat with a reply", send, known);
  } catch (e) { add(P, "no-reply", "send a message", String(e.message || e).split("\n")[0].slice(0, 160)); }
  await ctx.close();

  // 3. Reduced motion: nothing may animate forever.
  const rm = await browser.newContext({ ...pass.ctx, reducedMotion: "reduce" });
  await rm.addInitScript(inPage);
  const rp = await rm.newPage();
  await load(rp, app.url);
  for (const a of await rp.evaluate(() => __ua.endless())) add(P, "endless-animation", a, "still runs with prefers-reduced-motion: reduce");
  await rm.close();
  await app.stop();
  console.log(`${P.padEnd(8)} controls found ${st.found}, used ${st.used}, skipped ${st.skipped} | opened ${st.opened} dialogs/panels, ${st.checkedInside} controls inside checked (not pressed) | ${st.resets} resets, ${Math.round((Date.now() - t0) / 1000)} s`);
  if (st.used + st.skipped < st.found) add(P, "not-tested", "coverage", `${st.found - st.used - st.skipped} control(s) found but not used`);
}
await browser.close();
readAll().forEach((text, i) => { if (text !== before[i]) add("all", "wrote-into-repo", path.basename(GUARDED[i]), "the audit changed this file in the checkout"); });

// Known findings: a short list of open items, each with a reason. Anything not on it fails the run.
const knownFile = process.env.KNOWN || path.join(HERE, "ui_audit_known.json");
const known = fs.existsSync(knownFile) ? JSON.parse(fs.readFileSync(knownFile, "utf8")) : {};
const rows = [...findings.entries()].map(([k, f]) => ({ key: k, ...f, passes: [...f.passes] })).sort((a, b) => a.key.localeCompare(b.key));
const fresh = rows.filter(r => !(r.key in known)), stale = Object.keys(known).filter(k => !findings.has(k));
if (process.env.REPORT) fs.writeFileSync(process.env.REPORT, JSON.stringify({ stats, findings: rows }, null, 1));
for (const r of fresh) console.log(`FAIL ${r.rule} | ${r.where} | ${r.detail} [${r.passes.join(",")}]`);
for (const k of stale) console.log(`FIXED, remove from ${path.basename(knownFile)}: ${k}`);
console.log("skipped on purpose: " + Object.entries(SKIP).map(([k, v]) => `${k}: ${v}`).join("; "));
console.log(`${rows.length} finding(s): ${fresh.length} new, ${rows.length - fresh.length} known, ${stale.length} fixed but still listed`);
const bad = fresh.length || stale.length || !PASSES.length;
console.log(bad ? "UI AUDIT FAILED" : "E2E PASSED: UI audit");
process.exit(bad ? 1 : 0);
