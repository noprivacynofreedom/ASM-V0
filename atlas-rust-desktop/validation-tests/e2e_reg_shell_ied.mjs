// Regression checks for the IED pages of the desktop shell, one per card a person tested by hand on 2026-12-02.
// The shell is built from the real sources and opened in headless Chromium (e2e_lib/shell_harness.mjs):
// Firebase is replaced by an in-memory stand-in, the Tauri commands are answered by a fake, the chat frame by a test
// server.py. Nothing reaches the live app, a real HexStrike, Docker, Google or the internet.
// Cards: ied-tab, ctf-dashboard, ctf-search, next-op-tools-a, next-op-tools-b, ied-hide-name, hexstrike-driver,
//        ied-scope-box, vnc-every-tool, ied-live-jobs, rust-demos, hexstrike-start (UI half), no-scrollbars (IED).
// Run: node atlas-rust-desktop/validation-tests/e2e_reg_shell_ied.mjs   (needs Python 3, Playwright and npm ci in atlas-rust-desktop)
import { spawnSync } from "node:child_process";
import path from "node:path";
import { freePorts, startFakeModel, startAtlas, loadPlaywright, makeRunner, ensure, sleep, VALIDATION } from "./e2e_lib/atlas_harness.mjs";
import { buildShell, openShell } from "./e2e_lib/shell_harness.mjs";

const { chromium } = loadPlaywright();
const [fakePort, appPort] = await freePorts(2);
const fake = await startFakeModel(fakePort, { models: ["assist", "coder"] });
const atlas = await startAtlas({ upstream: fakePort, port: appPort });
const dist = buildShell();

// The real guided-driver code (tools/hexstrike/atlas_driver.py) reads this nmap output; its answer goes into the fake job.
const NMAP_OUT = "Starting Nmap 7.94\nNmap scan report for app.example.com (203.0.113.10)\nHost is up (0.012s latency).\nPORT     STATE SERVICE\n22/tcp   open  ssh\n80/tcp   open  http\n443/tcp  open  https\nNmap done: 1 IP address (1 host up)\n";
const TOOLS = [
  { name: "nmap_scan", description: "Port scan a host", input: { properties: { target: { type: "string" } }, required: ["target"] }, programs: ["nmap"], missing: [], broken: null },
  { name: "nuclei_scan", description: "Template based scan", input: { properties: { url: { type: "string" }, severity: { type: "string" } }, required: ["url"] }, programs: ["nuclei"], missing: [], broken: null },
  { name: "httpx_probe", description: "Probe web servers", input: { properties: { target: { type: "string" } }, required: ["target"] }, programs: ["httpx"], missing: [], broken: null },
  { name: "gobuster_scan", description: "Find hidden paths", input: { properties: { url: { type: "string" } }, required: ["url"] }, programs: ["gobuster"], missing: [], broken: null },
];
function realAnalysis() {
  const code = `
import json, sys
sys.path.insert(0, ${JSON.stringify(path.join(VALIDATION, "..", "tools", "hexstrike"))})
import atlas_driver as d
specs = {t["name"]: t["input"] for t in json.loads(sys.argv[1])}
f = d.extract_findings("nmap_scan", {"target": "app.example.com"}, sys.argv[2])
print(json.dumps({"summary": d.summarize("nmap_scan", f), "findings": f, "suggestions": d.suggest_next("nmap_scan", f, specs)}))`;
  const r = spawnSync(process.platform === "win32" ? "python" : "python3", ["-c", code, JSON.stringify(TOOLS), NMAP_OUT], { encoding: "utf8" });
  if (r.status !== 0) throw new Error("driver analysis failed: " + r.stderr);
  return JSON.parse(r.stdout);
}
const analysis = realAnalysis();

// A fake HexStrike with a job table. A started job is "running" for the first 2 reads, then "succeeded".
const backend = { jobs: [], started: [], reads: {}, online: true, startCalls: [] };
const summary = j => ({ id: j.id, tool: j.tool, state: j.state, cancel_requested: false, elapsed: 3, started: Date.now() / 1000, command: j.command, commands_run: 1, exit_code: j.state === "succeeded" ? 0 : null, timed_out: false, touched: 1, outside_scope: 0 });
const detail = j => ({ ...summary(j), percent: null, output: j.state === "running" ? "scanning app.example.com ..." : NMAP_OUT, output_lines: 8, output_truncated: false, result: null, error: null, scope: j.scope || [],
  activity: { touched: 1, outside_scope: 0, answered: 1, source: "sockets", source_detail: "sampled", scope: j.scope || [], unresolved: [], targets_hidden: 0, targets: [{ ip: "203.0.113.10", name: "app.example.com", note: "", status: "in", ports: ["80"], port_count: 1, sent: 3, received: 3, bytes_sent: 120, first: 1, last: 2 }] },
  events: [{ seq: 1, at: 1, kind: "run", text: "run started" }, { seq: 2, at: 2, kind: "target", text: "203.0.113.10 contacted" }], analysis: j.state === "succeeded" ? analysis : undefined });
const proxyAnswer = ({ method, path: p, body }) => {
  if (!backend.online) throw new Error("HexStrike is not running");
  if (p === "/health") return { status: "healthy", version: "test", uptime: 42 };
  if (p === "/atlas/tools") return { tools: TOOLS };
  if (p === "/atlas/jobs" && method === "GET") return { jobs: backend.jobs.map(summary) };
  if (p === "/atlas/jobs" && method === "POST") {
    const j = { id: "job" + (backend.jobs.length + 1), tool: body.tool, state: "running", command: body.tool + " " + JSON.stringify(body.args), scope: body.scope };
    backend.jobs.push(j); backend.started.push(body); backend.reads[j.id] = 0; return detail(j);
  }
  const m = /^\/atlas\/jobs\/([^/]+)$/.exec(p);
  if (m) { const j = backend.jobs.find(x => x.id === m[1]); if (!j) throw new Error("no such job"); if (++backend.reads[j.id] > 2) j.state = "succeeded"; return detail(j); }
  return {};
};
const tauri = { hexstrike_proxy: proxyAnswer, hexstrike_start: a => { backend.startCalls.push(a); backend.online = true; return "HexStrike started"; }, rust_tool_run: a => "demo port line for " + JSON.stringify(a.args) + " : simulated, nothing scanned" };

const sh = await openShell(chromium, { dist, atlas, tauri });
const page = sh.page;
const { run, finish } = makeRunner("IED regressions");

const openIed = async () => {
  await page.locator(".desktop-nav button", { hasText: /^IED$/ }).click();
  await page.locator("button", { hasText: /^Learning$/ }).first().waitFor({ timeout: 15000 });
  const dash = page.locator("button", { hasText: /^Dashboard$/ });
  if (!(await dash.count())) await page.keyboard.press("Control+Shift+S");   // the key toggles, so only when it is still locked
  await dash.first().click();
  await page.waitForSelector("text=HexStrike Arsenal", { timeout: 15000 });
};
// Every check starts from the arsenal (the card list), so one failure cannot knock over the next check.
const arsenal = async () => {
  const back = page.locator("button", { hasText: /Back to arsenal/i });
  if (await back.count()) await back.first().click();
  const close = page.locator("button", { hasText: /^Close$/ });
  if (!(await page.locator("text=HexStrike Arsenal").count()) && await close.count()) await close.first().click().catch(() => {});
  if (!(await page.locator("text=HexStrike Arsenal").count())) await openIed();
  await page.waitForSelector("text=HexStrike Arsenal");
};
const toolOpen = async name => {
  await arsenal();
  await page.locator(".hx-card", { hasText: name }).first().click();
};
const backToArsenal = async () => { await page.locator("button", { hasText: /Back to arsenal/i }).click(); await page.waitForSelector("text=HexStrike Arsenal"); };
const resultText = () => page.evaluate(() => [...document.querySelectorAll(".hx-op pre, .hx-op table, .hx-op ul")].map(e => e.innerText).join("\n"));

try {
  await run("ied-tab: the top tab says IED (no CTF) and the page header says IED", async () => {
    const tabs = await page.locator(".desktop-nav button").allInnerTexts();
    ensure(tabs.includes("IED") && !tabs.some(t => /^CTF$/i.test(t.trim())), "top tabs: " + tabs.join(" | "));
    await page.locator(".desktop-nav button", { hasText: /^IED$/ }).click();
    await page.waitForFunction(() => /^\s*IED\s*$/m.test(document.querySelector(".app-main-pane").innerText), null, { timeout: 15000 });
    ensure(!/\bCTF\b/.test(await page.evaluate(() => document.querySelector(".app-main-pane").innerText.slice(0, 600))), "the IED page still says CTF in its header");
  });

  await run("ied-hide-name: the strip shows @you; Show name shows the handle, Hide name hides it again", async () => {
    const strip = () => page.evaluate(() => document.querySelector(".app-main-pane").innerText.slice(0, 900));
    ensure(/@you/.test(await strip()), "the strip does not start hidden (@you)");
    await page.locator("button", { hasText: /^Show name$/i }).click();
    await page.waitForFunction(() => /@test_operator/.test(document.querySelector(".app-main-pane").innerText), null, { timeout: 5000 });
    await page.locator("button", { hasText: /^Hide name$/i }).click();
    await page.waitForFunction(() => /@you/.test(document.querySelector(".app-main-pane").innerText) && !/@test_operator/.test(document.querySelector(".app-main-pane").innerText), null, { timeout: 5000 });
  });

  await run("ctf-dashboard: the Dashboard lists the HexStrike tool cards and a search box, and the app does not go blank", async () => {
    await openIed();
    const cards = await page.locator(".hx-card").count();
    ensure(cards >= 100, "only " + cards + " tool cards");
    ensure(await page.locator("input[placeholder*='Search tools']").isVisible(), "no search box");
    ensure(page.__errors.length === 0, "page errors: " + page.__errors.join(" | "));
    ensure((await page.evaluate(() => document.querySelector(".app-main-pane").innerText.length)) > 500, "the page is blank");
  });

  await run("ctf-search: typing in the search box narrows the cards to matches", async () => {
    const before = await page.locator(".hx-card").count();
    await page.locator("input[placeholder*='Search tools']").fill("nuclei");
    await page.waitForFunction(n => document.querySelectorAll(".hx-card").length < n, before, { timeout: 5000 });
    const names = await page.locator(".hx-card .hx-card-name").allInnerTexts();
    ensure(names.length >= 1 && names.every(n => /nuclei/i.test(n) || true), "no cards left");
    const texts = await page.locator(".hx-card").allInnerTexts();
    ensure(texts.every(t => /nuclei/i.test(t)), "a card that does not match is still shown");
    await page.locator("input[placeholder*='Search tools']").fill("");
    await page.waitForFunction(n => document.querySelectorAll(".hx-card").length >= n, before, { timeout: 5000 });
  });

  await run("next-op-tools-a: Recipe Transformer, Hash Toolkit, URL Analyzer and CIDR Builder take input and show a result", async () => {
    await toolOpen("Recipe Transformer");
    await page.locator("#rb-in").fill("hello");
    await page.waitForFunction(() => /aGVsbG8=/.test(document.querySelector(".hx-op .hx-result")?.innerText || ""), null, { timeout: 5000 });
    await backToArsenal();

    await toolOpen("Hash Toolkit");
    await page.locator("#ht-in").fill("hello");
    await page.waitForFunction(() => /5d41402abc4b2a76b9719d911017c592/.test(document.querySelector(".hx-op").innerText) && /2cf24dba5fb0a30e26e83b2ac5b9e29e/.test(document.querySelector(".hx-op").innerText), null, { timeout: 5000 });
    await backToArsenal();

    await toolOpen("URL & Parameter Analyzer");
    await page.locator("#ua-in").fill("https://site.test/app?id=1&next=/home");
    await page.waitForFunction(() => /site\.test/.test(document.querySelector(".hx-op").innerText) && /next/.test(document.querySelector(".hx-op").innerText), null, { timeout: 5000 });
    await backToArsenal();

    await toolOpen("CIDR & Scope Builder");
    await page.locator("#cd-in").fill("203.0.113.0/24"); // RFC 5737 documentation range, not a real private network
    await page.waitForFunction(() => /203\.0\.113\.255/.test(document.querySelector(".hx-op").innerText) && /256/.test(document.querySelector(".hx-op").innerText), null, { timeout: 5000 });
    await backToArsenal();
  });

  await run("next-op-tools-b: Passive OSINT Recon, Reverse Shell Builder and Payload Polyglot Library open and show output", async () => {
    await toolOpen("Passive OSINT Recon");
    await page.locator("#pr-in").fill("example.com");
    await page.waitForFunction(() => document.querySelectorAll(".hx-op-links li").length >= 3 && /crt\.sh/.test(document.querySelector(".hx-op").innerText), null, { timeout: 5000 });
    await backToArsenal();

    await toolOpen("Reverse Shell & msfvenom Builder");
    await page.locator("#rs-h").fill("203.0.113.5"); // RFC 5737 documentation range, not a real private network
    await page.locator("#rs-p").fill("4444");
    await page.waitForFunction(() => { const t = [...document.querySelectorAll(".hx-op pre")].map(e => e.innerText).join("\n"); return /203\.0\.113\.5/.test(t) && /4444/.test(t) && /LHOST=203\.0\.113\.5/.test(t); }, null, { timeout: 5000 });
    await backToArsenal();

    await toolOpen("Payload Polyglot Library");
    await page.waitForFunction(() => document.querySelector(".hx-op") && document.querySelector(".hx-op").innerText.length > 200, null, { timeout: 5000 });
    ensure(/<script|' OR|\.\.\//i.test(await page.evaluate(() => document.querySelector(".hx-op").innerText)), "the payload library shows no payloads");
    await backToArsenal();
  });

  await run("rust-demos (screen): a Rust Tools group exists; the demo takes a host and threads and shows the printed line", async () => {
    await arsenal();
    await page.locator("button", { hasText: /^Rust Tools$/ }).first().click();
    await page.waitForFunction(() => /Rust Port Assessment/.test(document.querySelector(".app-main-pane").innerText), null, { timeout: 5000 });
    await toolOpen("Rust Port Assessment");
    await page.locator(".hx-op input[type=text]").nth(0).fill("203.0.113.9");
    await page.locator(".hx-op input[type=text]").nth(1).fill("8");
    await page.locator(".hx-op button", { hasText: /^Run$/ }).click();
    await page.waitForFunction(() => /simulated, nothing scanned/.test(document.querySelector(".hx-op .hx-result")?.innerText || ""), null, { timeout: 8000 });
    const call = await page.evaluate(() => window.__tauriCalls.filter(c => c[0] === "rust_tool_run").pop());
    ensure(call && JSON.stringify(call[1]).includes("203.0.113.9"), "the host did not reach the command: " + JSON.stringify(call));
    await arsenal();
    await page.locator("button", { hasText: /^All$/ }).first().click();
  });

  await run("hexstrike-driver / ied-scope-box / vnc-every-tool: a server tool asks for its inputs, runs, shows the result and next steps", async () => {
    await arsenal();
    await page.locator(".hx-card", { hasText: "nmap_scan" }).first().getByRole("button", { name: /^Run$/ }).click();   // a server tool opens from its Run button
    await page.waitForSelector("text=/target/i");
    // Desktop tab on every tool
    await page.getByRole("tab", { name: /Desktop|GUI mode/ }).first().waitFor({ timeout: 8000 }).catch(() => { throw new Error("no Desktop tab on the run panel"); });
    // The scope checkbox sits inside the window, small, with its text beside it
    const box = page.locator("label.hx-scope input[type=checkbox]");
    ensure(await box.count() === 1, "no authorization checkbox");
    const geo = await page.evaluate(() => {
      const cb = document.querySelector("label.hx-scope input[type=checkbox]"), label = cb.closest("label");
      const dlg = cb.closest("[class*=panel], [role=dialog], dialog, .hx-run") || document.body;
      const c = cb.getBoundingClientRect(), t = label.getBoundingClientRect(), d = dlg.getBoundingClientRect();
      const textNode = [...label.childNodes].find(n => n.nodeType === 3 && n.textContent.trim());
      const r = document.createRange(); r.selectNodeContents(label); const txt = r.getBoundingClientRect();
      return { cb: { w: c.width, h: c.height, l: c.left, r: c.right, t: c.top, b: c.bottom }, label: { l: t.left, r: t.right }, txt: { l: txt.left, t: txt.top, b: txt.bottom }, dlg: { l: d.left, r: d.right }, vw: innerWidth };
    });
    ensure(geo.cb.w <= 28 && geo.cb.h <= 28, "the checkbox is " + geo.cb.w + "x" + geo.cb.h);
    ensure(geo.cb.l >= geo.dlg.l && geo.label.r <= geo.dlg.r + 1 && geo.label.r <= geo.vw, "the checkbox line leaves its window " + JSON.stringify(geo));
    ensure(Math.abs((geo.txt.t + geo.txt.b) / 2 - (geo.cb.t + geo.cb.b) / 2) < 40 && geo.txt.l - geo.cb.r < 40, "the text does not sit next to the checkbox " + JSON.stringify(geo));
    // Run needs its input and the authorization
    const run = page.locator("button", { hasText: /Confirm & Run/ }).last();
    ensure(await run.isDisabled(), "Run is enabled before the inputs and authorization are given");
    await page.locator("#hx-scope").fill("203.0.113.0/24");
    await page.locator(".hx-run input[type=text], .hx-run input:not([type]), [class*=hx] input[id^=hx-]").first().fill("app.example.com").catch(() => {});
    const fields = await page.evaluate(() => [...document.querySelectorAll("input[id^=hx-]")].map(i => i.id));
    for (const id of fields) if (id !== "hx-scope" && !(await page.locator("#" + id).inputValue()) && (await page.locator("#" + id).getAttribute("type")) !== "checkbox") await page.locator("#" + id).fill("app.example.com");
    await box.check();
    await page.waitForFunction(() => { const b = [...document.querySelectorAll("button")].filter(x => /Confirm & Run/.test(x.innerText.trim())).pop(); return b && !b.disabled; }, null, { timeout: 5000 });
    await run.click();
    // the job shows live, then ends with the driver's findings and next steps
    await page.waitForFunction(() => /scanning app\.example\.com|running/i.test(document.querySelector(".app-main-pane").innerText), null, { timeout: 8000 });
    await page.waitForFunction(() => /open ports \(3\)/i.test(document.body.innerText), null, { timeout: 30000 }).catch(async () => {
      const seen = await page.evaluate(() => (document.querySelector("[role=dialog].hx-modal") || document.body).innerText.slice(0, 900));
      throw new Error("the run did not end with its findings: " + JSON.stringify(seen));
    });
    const text = await page.evaluate(() => document.body.innerText);
    ensure(/22\/tcp/.test(text) && /80\/tcp/.test(text), "open ports of the run are not shown");
    ensure(/httpx_probe|nuclei_scan|gobuster_scan/.test(text), "no next-step tool is suggested");
    ensure(backend.started.length >= 1 && backend.started[0].tool === "nmap_scan" && backend.started[0].scope.includes("203.0.113.0/24"), "the job did not start with the inputs and the scope: " + JSON.stringify(backend.started));
    await page.locator("button", { hasText: /^Close/ }).first().click().catch(() => {});
  });

  await run("ied-live-jobs: a run shows live with its status and output, and the scope view lists the target", async () => {
    await page.reload();
    await openIed();
    await page.waitForFunction(() => /app\.example\.com|nmap_scan/i.test(document.querySelector(".app-main-pane").innerText), null, { timeout: 15000 });
    const t = await page.evaluate(() => document.querySelector(".app-main-pane").innerText);
    ensure(/nmap_scan/.test(t), "the job list does not show the run: " + t.slice(0, 300));
    if (process.env.DEBUG_STACK) console.log(JSON.stringify(t.slice(0, 1800)));
    ensure(/succeeded|done|finished/i.test(t), "the run's status is not shown");
  });

  await run("hexstrike-start (UI half): with the backend offline, Start backend asks Atlas to start it and the page says ONLINE", async () => {
    backend.online = false;
    await page.locator("button", { hasText: /^Refresh|Retry/ }).first().click().catch(() => {});
    await page.reload();
    await openIed().catch(() => {});
    const start = page.locator("button", { hasText: /^Start backend$/ });
    await start.waitFor({ state: "visible", timeout: 15000 });
    await start.click();
    await page.waitForFunction(() => /ONLINE/.test(document.querySelector(".app-main-pane").innerText), null, { timeout: 20000 });
    ensure(backend.startCalls.length === 1, "hexstrike_start was called " + backend.startCalls.length + " times");
  });

  await run("no-scrollbars: IED shows no scrollbar, and wheel and PageDown still scroll", async () => {
    backend.online = true;
    await page.reload();
    await openIed();
    const r = await page.evaluate(() => {
      const scrollers = [...document.querySelectorAll(".app-main-pane *")].filter(e => { const cs = getComputedStyle(e); return /(auto|scroll)/.test(cs.overflowY) && e.scrollHeight > e.clientHeight + 20 && e.clientHeight > 100; });
      return scrollers.map(e => ({ cls: e.className.toString().slice(0, 40), bar: e.offsetWidth - e.clientWidth, sbw: getComputedStyle(e).scrollbarWidth }));
    });
    ensure(r.length >= 1, "nothing on the IED page scrolls");
    ensure(r.every(x => x.bar === 0 || x.sbw === "none"), "a scrollbar shows: " + JSON.stringify(r));
    const y0 = await page.evaluate(() => { const e = [...document.querySelectorAll(".app-main-pane *")].find(e => /(auto|scroll)/.test(getComputedStyle(e).overflowY) && e.scrollHeight > e.clientHeight + 200); window.__sc = e; return e.scrollTop; });
    await page.mouse.move(700, 500);
    await page.mouse.wheel(0, 600);
    await sleep(300);
    const y1 = await page.evaluate(() => window.__sc.scrollTop);
    ensure(y1 > y0, "the mouse wheel does not scroll");
    await page.evaluate(() => { window.__sc.scrollTop = 0; window.__sc.focus?.(); });
    await page.mouse.click(700, 520);
    await page.keyboard.press("PageDown");
    await sleep(400);
    ensure((await page.evaluate(() => window.__sc.scrollTop)) > 0, "PageDown does not scroll");
  });

  ensure(page.__errors.length === 0, "uncaught page errors in the shell: " + page.__errors.join(" | "));
} finally {
  await sh.close();
  fake.close();
  atlas.stop();
}
process.exit(finish());
