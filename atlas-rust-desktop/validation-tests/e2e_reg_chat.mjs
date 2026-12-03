// Regression checks for the chat page, one per card a person tested by hand on 2026-12-02.
// Real server.py + real index.html in headless Chromium, a fake model server (e2e_lib/atlas_harness.mjs),
// an empty temporary data folder and free ports. Never the live ports 8080 / 8090.
// Cards: chat-send, chat-stop, chat-thoughts-scroll, library-open, activity-close, a11y-keyboard (focus),
//        a11y-narrow, bot-menu, bot-menu-keys, models-auto, models-cloud-group, web-picker, models-auto-code,
//        chat-plain-fast, chat-tools-still, kanban-open.
// Run: node atlas-rust-desktop/validation-tests/e2e_reg_chat.mjs   (needs Python 3 and Playwright)
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { freePorts, startFakeModel, startAtlas, loadPlaywright, loadAxe, openChat, makeRunner, ensure, sleep, pageNeverScrolls } from "./e2e_lib/atlas_harness.mjs";

const { chromium } = loadPlaywright();
const [fakePort, appPort] = await freePorts(2);
const longReasoning = Array.from({ length: 60 }, (_, i) => `Thinking step ${i}: weigh option ${i} against the rest of the plan. `);
const fake = await startFakeModel(fakePort, {
  models: ["assist", "coder", "tasks"],
  script: (body, state) => {
    const last = String([...(body.messages || [])].reverse().find(m => m.role === "user")?.content || "");
    const hasToolResult = (body.messages || []).some(m => m.role === "tool");
    if ((body.tools || []).length && /list the files/.test(last) && !hasToolResult) return { toolCall: { name: "atlas-commander__list_workspace_files", args: {} } };
    if (hasToolResult) return { text: "Done listing the files." };
    if (/EMPTYREPLY/.test(last)) return { empty: true };
    if (/ENDLESS/.test(last)) return { endless: true, delayMs: 40 };
    if (/LONGTHINK/.test(last)) return { reasoningChunks: longReasoning, delayMs: 5, text: "Final answer after long thinking." };
    if (/SLOWTEXT/.test(last)) return { text: "alpha beta gamma delta epsilon zeta eta theta", delayMs: 250 };
    return { delayMs: 15 };
  },
});
const atlas = await startAtlas({ upstream: fakePort, port: appPort });
// A second Atlas with its tools switched on and a workspace that holds one known file.
const [toolPort] = await freePorts(1);
const workspace = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-reg-ws-"));
fs.writeFileSync(path.join(workspace, "marker_file_xyz.txt"), "hi");
const atlasTools = await startAtlas({ upstream: fakePort, port: toolPort, settings: { mcp_auto_tools: true, workspace_dir: workspace } });
const browser = await chromium.launch();
const { run, finish } = makeRunner("chat regressions");
const send = async (page, text) => { await page.fill("#input", text); await page.press("#input", "Enter"); };
const lastBody = page => page.evaluate(() => { const a = [...document.querySelectorAll("#log .msg.assistant .body")].pop(); return a ? a.innerText : ""; });

try {
  await run("chat-send: text streams in piece by piece, with no page error", async () => {
    const page = await openChat(browser, atlas.url);
    await send(page, "SLOWTEXT please");
    const seen = new Set();
    const t0 = Date.now();
    while (Date.now() - t0 < 15000) {
      const t = await lastBody(page);
      if (t) seen.add(t.length);
      if (/theta/.test(t)) break;
      await sleep(60);
    }
    const final = await lastBody(page);
    ensure(/alpha beta gamma delta epsilon zeta eta theta/.test(final), "full text missing: " + final);
    ensure(seen.size >= 3, "the answer did not grow in steps (saw " + [...seen].join(",") + ")");
    ensure(await page.locator("#log .msg").count() >= 2, "no #log .msg rows");
    ensure(page.__errors.length === 0, "page errors: " + page.__errors.join(" | "));
    await page.context().close();
  });

  await run("chat-stop: Stop keeps the text so far and nothing more is written", async () => {
    const page = await openChat(browser, atlas.url);
    await send(page, "ENDLESS please");
    await page.waitForFunction(() => { const a = [...document.querySelectorAll("#log .msg.assistant .body")].pop(); return a && /word3 /.test(a.innerText); }, null, { timeout: 15000 });
    ensure(await page.locator("#stop").isVisible(), "Stop is not visible while the reply runs");
    await page.click("#stop");
    await page.waitForFunction(() => document.querySelector("#stop").hidden, null, { timeout: 8000 });
    const kept = await lastBody(page);
    ensure(/word0/.test(kept), "the partial text was lost: " + JSON.stringify(kept.slice(0, 80)));
    await sleep(1500);
    const later = await lastBody(page);
    ensure(later === kept, "text kept growing after Stop");
    ensure(await page.locator("#send").isVisible(), "Send did not come back after Stop");
    const t0 = Date.now();
    while (fake.state.open > 0 && Date.now() - t0 < 8000) await sleep(100);
    ensure(fake.state.open === 0, "the model request was left running after Stop");
    await page.context().close();
  });

  await run("chat-thoughts-scroll: a long thought panel scrolls inside itself, the page does not", async () => {
    const page = await openChat(browser, atlas.url, { viewport: { width: 1280, height: 720 } });
    await send(page, "LONGTHINK please");
    await page.waitForFunction(() => { const a = [...document.querySelectorAll("#log .msg.assistant .body")].pop(); return a && /Final answer after long thinking/.test(a.innerText); }, null, { timeout: 20000 });
    // Open every folded thought/work row of the last reply the way a person does: by clicking its summary.
    await page.evaluate(() => { const m = [...document.querySelectorAll("#log .msg.assistant")].pop(); m.querySelectorAll("details").forEach(d => { d.open = true; }); m.querySelectorAll("[aria-expanded=false]").forEach(b => b.click()); });
    await sleep(300);
    const r = await page.evaluate(() => {
      const m = [...document.querySelectorAll("#log .msg.assistant")].pop();
      const scrollers = [...m.querySelectorAll("*")].filter(e => { const cs = getComputedStyle(e); return /(auto|scroll)/.test(cs.overflowY) && e.scrollHeight > e.clientHeight + 4 && e.clientHeight > 0 && /Thinking step/.test(e.textContent); });
      const s = document.scrollingElement;
      return { scrollers: scrollers.length, fits: scrollers.every(e => e.getBoundingClientRect().height <= innerHeight), pageScrolls: s.scrollHeight > s.clientHeight };
    });
    ensure(r.scrollers >= 1, "no scrollable thought panel holds the long reasoning");
    ensure(r.fits, "the thought panel is taller than the window");
    ensure(!r.pageScrolls, "the page itself scrolls");
    await page.context().close();
  });

  await run("library-open: LIBRARY opens at once, even when the library list is slow", async () => {
    const page = await openChat(browser, atlas.url);
    await page.route(/\/api\/(knowledge|library|sources)[^/]*/, async route => { await sleep(4000); await route.continue(); });
    const t0 = Date.now();
    await page.click("#knowledgeBtn");
    await page.waitForFunction(() => document.querySelector("#knowledgeDlg")?.open, null, { timeout: 1500 });
    ensure(Date.now() - t0 < 1500, "the dialog needed " + (Date.now() - t0) + " ms");
    ensure(await page.locator("#knowledgeDlg").isVisible(), "dialog is open but not visible");
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector("#knowledgeDlg").open);
    await page.context().close();
  });

  await run("activity-close: ACTIVITY opens Recent actions; the X and Esc close it", async () => {
    const page = await openChat(browser, atlas.url);
    const open = () => page.evaluate(() => !document.querySelector("#activityDetails").hidden);
    await page.click("#activityToggle");
    ensure(await open(), "Recent actions did not open");
    await page.click("#activityClose");
    ensure(!(await open()), "the X did not close it");
    await page.click("#activityToggle");
    ensure(await open(), "Recent actions did not open a second time");
    await page.keyboard.press("Escape");
    await sleep(150);
    ensure(!(await open()), "Esc did not close it");
    await page.context().close();
  });

  await run("a11y-keyboard: Tab never loses focus, every stop shows a focus ring, a dialog opens and closes by key", async () => {
    const page = await openChat(browser, atlas.url);
    await page.evaluate(() => document.activeElement && document.activeElement.blur());
    let lost = 0; const noRing = [];
    for (let i = 0; i < 45; i++) {
      await page.keyboard.press("Tab");
      const f = await page.evaluate(() => {
        const e = document.activeElement; if (!e || e === document.body) return null;
        const cs = getComputedStyle(e);
        const ring = (cs.outlineStyle !== "none" && parseFloat(cs.outlineWidth) > 0) || (cs.boxShadow && cs.boxShadow !== "none");
        const r = e.getBoundingClientRect();
        return { id: e.id || e.tagName, ring, shown: r.width > 0 && r.height > 0 };
      });
      if (!f) { lost++; continue; }
      if (f.shown && !f.ring) noRing.push(f.id);
    }
    ensure(lost <= 2, "focus fell on the page body " + lost + " times");
    ensure(noRing.length === 0, "no visible focus on: " + noRing.join(", "));
    await page.focus("#knowledgeBtn");
    await page.keyboard.press("Enter");
    await page.waitForFunction(() => document.querySelector("#knowledgeDlg").open);
    ensure(await page.evaluate(() => document.querySelector("#knowledgeDlg").contains(document.activeElement)), "focus did not move into the dialog");
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => !document.querySelector("#knowledgeDlg").open);
    ensure(await page.evaluate(() => document.activeElement && document.activeElement.id === "knowledgeBtn"), "focus did not come back to LIBRARY");
    await page.context().close();
  });

  await run("a11y-narrow: at 320 px wide nothing is cut off and the input box stays visible", async () => {
    for (const [w, h] of [[320, 640], [360, 560]]) {
      const page = await openChat(browser, atlas.url, { viewport: { width: w, height: h } });
      await send(page, "hello at narrow width");
      await page.waitForFunction(() => document.querySelectorAll("#log .msg.assistant .stats").length > 0 && document.querySelector("#stop").hidden, null, { timeout: 15000 });
      const r = await page.evaluate(() => {
        const box = e => { const r = e.getBoundingClientRect(); return { l: r.left, r: r.right, t: r.top, b: r.bottom, w: r.width, h: r.height }; };
        const input = box(document.querySelector("#input")), send = box(document.querySelector("#send"));
        const s = document.scrollingElement;
        return { input, send, vw: innerWidth, vh: innerHeight, hscroll: s.scrollWidth > s.clientWidth, vscroll: s.scrollHeight > s.clientHeight };
      });
      ensure(!r.hscroll && !r.vscroll, `${w}px: the page scrolls`);
      ensure(r.input.l >= 0 && r.input.r <= r.vw && r.input.b <= r.vh && r.input.h > 10, `${w}px: input box is cut off ` + JSON.stringify(r.input));
      ensure(r.send.l >= 0 && r.send.r <= r.vw && r.send.b <= r.vh && r.send.w > 10, `${w}px: Send is cut off ` + JSON.stringify(r.send));
      await page.context().close();
    }
  });

  await run("bot-menu: right-click shows Edit bot, Duplicate, Delete bot; Edit bot opens the editor; no Edit bot in the header", async () => {
    const page = await openChat(browser, atlas.url);
    const headerHasEdit = await page.evaluate(() => [...document.querySelectorAll(".head button, header button")].some(b => /edit bot/i.test(b.textContent)));
    ensure(!headerHasEdit, "the header still has an Edit bot button");
    const before = await page.locator("#bots .bot").count();
    await page.locator("#bots .bot").first().click({ button: "right" });
    await page.waitForSelector("#botMenu:not([hidden])");
    const items = await page.locator("#botMenu [role=menuitem]").allInnerTexts();
    ensure(JSON.stringify(items.map(s => s.trim().toLowerCase())) === JSON.stringify(["edit bot", "duplicate", "delete bot"]), "menu items: " + items.join(" | "));
    await page.locator("#botMenu [data-bot-act=dup]").click();
    await page.waitForFunction(n => document.querySelectorAll("#bots .bot").length === n + 1, before);
    await page.locator("#bots .bot").first().click({ button: "right" });
    await page.locator("#botMenu [data-bot-act=edit]").click();
    await page.waitForFunction(() => document.querySelector("#dlg")?.open);
    ensure(await page.locator("#dlg").isVisible(), "the editor did not open");
    await page.context().close();
  });

  await run("bot-menu-keys: Shift+F10 opens the menu, arrows move, Escape closes and gives focus back", async () => {
    const page = await openChat(browser, atlas.url);
    await page.locator("#bots .bot").first().focus();
    await page.keyboard.press("Shift+F10");
    await page.waitForSelector("#botMenu:not([hidden])");
    const focusLabel = () => page.evaluate(() => document.activeElement.textContent.trim().toLowerCase());
    ensure(await focusLabel() === "edit bot", "first item is not focused: " + await focusLabel());
    await page.keyboard.press("ArrowDown");
    ensure(await focusLabel() === "duplicate", "ArrowDown did not move to Duplicate");
    await page.keyboard.press("ArrowDown");
    ensure(await focusLabel() === "delete bot", "ArrowDown did not move to Delete bot");
    await page.keyboard.press("ArrowUp");
    ensure(await focusLabel() === "duplicate", "ArrowUp did not move back");
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => document.querySelector("#botMenu").hidden);
    ensure(await page.evaluate(() => document.activeElement.classList.contains("bot")), "focus did not return to the bot");
    await page.context().close();
  });

  await run("models-auto / models-cloud-group / web-picker: auto is local; cloud and web: models sit in their own group", async () => {
    const page = await openChat(browser, atlas.url);
    await page.waitForFunction(() => document.querySelectorAll("#hdrModel optgroup").length >= 2, null, { timeout: 15000 });
    const groups = await page.evaluate(() => Object.fromEntries([...document.querySelectorAll("#hdrModel optgroup")].map(g => [g.label, [...g.children].map(o => o.value)])));
    const local = Object.entries(groups).find(([k]) => /^LOCAL/.test(k))?.[1] || [];
    const cloud = Object.entries(groups).find(([k]) => /^CLOUD/.test(k))?.[1] || [];
    ensure(local.includes("auto"), "auto is not in the local group: " + local.join());
    ensure(["assist", "coder", "tasks"].every(m => local.includes(m)), "local models missing: " + local.join());
    ensure(cloud.length > 0 && cloud.every(m => /^(cloud|web):/.test(m)), "cloud group holds a non-cloud model: " + cloud.join());
    ensure(!local.some(m => /^(cloud|web):/.test(m)), "a cloud model sits in the local group");
    for (const w of ["web:claude", "web:chatgpt", "web:gemini"]) ensure(cloud.includes(w), w + " is not in the picker");
    await page.context().close();
  });

  await run("models-auto-code: auto sends a code request to the coder model and the reply header says CODER", async () => {
    const page = await openChat(browser, atlas.url);
    await page.waitForFunction(() => [...document.querySelectorAll("#hdrModel option")].some(o => o.value === "auto"));
    await page.selectOption("#hdrModel", "auto");
    const before = fake.calls.length;
    await send(page, "fix this function: def add(a, b): return a - b");
    await page.waitForSelector("#log .msg.assistant .stats", { timeout: 15000 });
    const models = fake.calls.slice(before).map(c => c.model);
    ensure(models.length && models.every(m => m === "coder"), "the model server was asked for: " + models.join());
    const who = await page.evaluate(() => [...document.querySelectorAll("#log .msg.assistant .who")].pop().innerText);
    ensure(/coder/i.test(who), "reply header: " + who);
    await page.context().close();
  });

  await run("chat-plain-fast: a plain question sends no tools and shows no tool call", async () => {
    const page = await openChat(browser, atlasTools.url);
    await page.waitForFunction(() => [...document.querySelectorAll("#hdrModel option")].some(o => o.value === "assist"));
    await page.selectOption("#hdrModel", "assist");
    const before = fake.calls.length;
    await send(page, "why is the sky blue?");
    await page.waitForSelector("#log .msg.assistant .stats", { timeout: 15000 });
    const plain = fake.calls.slice(before);
    ensure(plain.length === 1, "a plain question needed " + plain.length + " model calls");
    ensure(!(plain[0].tools && plain[0].tools.length), "a plain question carried tool schemas");
    const rows = await page.locator("#log .msg.assistant .ah-step-details").count();
    ensure(rows === 0, "a plain answer shows " + rows + " tool rows");
    await page.context().close();
  });

  await run("chat-tools-still: a file question really runs a tool and the action history shows it", async () => {
    const page = await openChat(browser, atlasTools.url);
    await page.waitForFunction(() => [...document.querySelectorAll("#hdrModel option")].some(o => o.value === "assist"));
    await page.selectOption("#hdrModel", "assist");
    const before = fake.calls.length;
    await send(page, "list the files in the project folder");
    await page.waitForFunction(() => /Done listing the files/.test(document.querySelector("#log").innerText), null, { timeout: 20000 });
    const calls = fake.calls.slice(before);
    ensure(calls[0].tools && calls[0].tools.length > 0, "the first request carried no tools");
    const toolMsg = calls.flatMap(c => c.messages || []).find(m => m.role === "tool");
    ensure(toolMsg && /marker_file_xyz\.txt/.test(String(toolMsg.content)), "the tool result never reached the model: " + JSON.stringify(toolMsg).slice(0, 200));
    ensure(await page.locator("#log .msg.assistant .ah-step-details").count() >= 1, "the action history shows no tool row");
    await page.context().close();
  });

  await run("look-logo: the sidebar logo ball is drawn and moves on its own", async () => {
    const page = await openChat(browser, atlas.url);
    const shot = () => page.evaluate(() => { const c = document.querySelector("#markOrb"); return c ? c.toDataURL().length + ":" + c.toDataURL().slice(-80) : ""; });
    const a = await shot();
    ensure(a.length > 40, "the logo canvas is empty or missing");
    let moved = false;
    for (let i = 0; i < 10 && !moved; i++) { await sleep(250); moved = (await shot()) !== a; }
    ensure(moved, "the logo ball is a still picture (no change in 2.5 s)");
    await page.context().close();
  });

  await run("next-error-red: red error text and the red badge pass the colour contrast check", async () => {
    const page = await openChat(browser, atlas.url);
    await send(page, "EMPTYREPLY please");
    await page.waitForFunction(() => /returned no text|Error/.test(document.querySelector("#log").innerText) && document.querySelector("#stop").hidden, null, { timeout: 40000 });
    await page.evaluate(() => { const b = S.bots[0]; S.bots.push({ ...b, id: "nomodel-bot", name: "Missing model bot", model: "no-such-model" }); renderBots(); });
    await page.addScriptTag({ content: loadAxe() });
    const bad = await page.evaluate(async () => {
      const r = await axe.run(document, { runOnly: { type: "rule", values: ["color-contrast"] } });
      return r.violations.flatMap(v => v.nodes.map(n => (n.target || []).join(" ") + " :: " + (n.any[0] && n.any[0].message || "").slice(0, 110)));
    });
    ensure(bad.length === 0, "contrast problems: " + bad.slice(0, 5).join(" | "));
    ensure(await page.evaluate(() => [...document.querySelectorAll("#bots .badge, #bots [class*=badge]")].some(e => /NO MODEL|NO KEY/.test(e.textContent))), "the test did not show the red badge it checks");
    await page.context().close();
  });

  await run("kanban-open: the Quality Board opens with five columns and the page does not scroll", async () => {
    const page = await openChat(browser, atlas.url);
    await page.evaluate(() => window.postMessage({ type: "atlas:open-quality-board", version: 1 }, "*"));
    await page.waitForFunction(() => document.querySelector("#qbColumns") && document.querySelector("#qbColumns").offsetParent !== null, null, { timeout: 8000 });
    await page.waitForFunction(() => document.querySelectorAll("#qbColumns .qb-col").length >= 5, null, { timeout: 8000 });
    const n = await page.locator("#qbColumns .qb-col").count();
    ensure(n === 5, "the board has " + n + " columns");
    ensure(await pageNeverScrolls(page), "the page scrolls with the board open");
    await page.setViewportSize({ width: 1100, height: 700 });
    ensure(await pageNeverScrolls(page), "the page scrolls with the board open at 1100x700");
    await page.context().close();
  });
} finally {
  await browser.close();
  fake.close();
  atlas.stop();
  atlasTools.stop();
}
process.exit(finish());
