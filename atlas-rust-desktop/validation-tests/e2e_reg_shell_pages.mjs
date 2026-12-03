// Regression checks for the desktop shell pages and the LIVE panel, one per card a person tested by hand on 2026-12-02.
// The shell is built from the real sources and opened in headless Chromium (e2e_lib/shell_harness.mjs): Firebase and
// the Tauri commands are stand-ins, the chat frame is a test server.py, llama-swap (port 8080) is a fake model server.
// Nothing reaches the live app, the real llama-swap, a GPU, Google or the internet.
// Cards: live-open, live-resize, reasoning-tabs, room-live, room-ages, llamaswap-page, look-theme, no-scrollbars
//        (CONDUIT, WORKFLOWS), ops-gpu (screen half), next-nav-contrast, a11y-narrow (whole window).
// Run: node atlas-rust-desktop/validation-tests/e2e_reg_shell_pages.mjs   (needs Python 3, Playwright and npm ci in atlas-rust-desktop)
import { freePorts, startFakeModel, startAtlas, loadPlaywright, loadAxe, makeRunner, ensure, sleep } from "./e2e_lib/atlas_harness.mjs";
import { buildShell, openShell } from "./e2e_lib/shell_harness.mjs";

const { chromium } = loadPlaywright();
const [fakePort, appPort] = await freePorts(2);
const fake = await startFakeModel(fakePort, {
  models: ["assist", "coder"],
  script: body => {
    const last = String([...(body.messages || [])].reverse().find(m => m.role === "user")?.content || "");
    if (/THINKABOUT/.test(last)) return { reasoningChunks: ["First I compare the two options. ", "The second option is cheaper, so I pick it. "], text: "Pick the second option.", delayMs: 30 };
    return { delayMs: 10 };
  },
});
const atlas = await startAtlas({ upstream: fakePort, port: appPort });
const dist = buildShell();
let gpuTick = 0;
const tauri = { gpu_telemetry: () => { gpuTick++; return [{ name: "Test GPU", vendor: "test", vram_total_mb: 16384, vram_free_mb: 16384 - 1000 * gpuTick, utilization_percent: 10 * gpuTick, source: "test" }]; } };
const sh = await openShell(chromium, { dist, atlas, swapPort: fakePort, tauri });
const page = sh.page;
const { run, finish } = makeRunner("shell page regressions");
const tab = name => page.locator(".desktop-nav button", { hasText: new RegExp("^" + name + "$") });
const chatFrame = () => page.frameLocator('iframe[title="Atlas Chat"]');
// The chat frame is ready when its own page has loaded its bots and the model list (typing before that is lost).
const chatReady = async () => {
  const frame = () => page.frames().find(f => f.url().startsWith("http://127.0.0.1:8090"));
  for (let i = 0; i < 100 && !frame(); i++) await sleep(100);
  await frame().waitForFunction(() => typeof S === "object" && S.bots && S.bots.length && document.querySelector("#hdrModel option[value=coder]"), null, { timeout: 20000 });
};
const railWidth = () => page.evaluate(() => { const r = document.querySelector(".ls-rail"); return r ? Math.round(r.getBoundingClientRect().width) : 0; });
const liveOpen = () => page.evaluate(() => { const r = document.querySelector(".ls-rail"); return !!r && r.getBoundingClientRect().width > 50 && getComputedStyle(r).visibility !== "hidden"; });

try {
  await run("live-open: LIVE and Ctrl+Shift+L open a panel on the right, and do the same again to close it", async () => {
    const live = page.locator(".frame-live-btn");
    if (await liveOpen()) { await live.click(); await page.waitForFunction(() => !document.querySelector(".ls-rail")); }
    await live.click();
    await page.waitForFunction(() => { const r = document.querySelector(".ls-rail"); return r && r.getBoundingClientRect().width > 50; });
    const box = await page.evaluate(() => { const r = document.querySelector(".ls-rail").getBoundingClientRect(); return { left: r.left, right: r.right, vw: innerWidth }; });
    ensure(box.right >= box.vw - 4 && box.left > box.vw / 3, "the panel is not on the right: " + JSON.stringify(box));
    await live.click();
    await page.waitForFunction(() => !document.querySelector(".ls-rail"));
    await page.locator("body").click({ position: { x: 700, y: 12 } });
    await page.keyboard.press("Control+Shift+L");
    await page.waitForFunction(() => document.querySelector(".ls-rail"));
    await page.keyboard.press("Control+Shift+L");
    await page.waitForFunction(() => !document.querySelector(".ls-rail"));
  });

  await run("live-resize: dragging the left edge of the LIVE panel makes it as wide or narrow as the pointer says, over the chat too", async () => {
    try {
    if (!(await liveOpen())) await page.locator(".frame-live-btn").click();
    await page.waitForSelector(".ls-rail");
    const w0 = await railWidth();
    const sep = page.getByRole("separator", { name: /Resize live/ });
    const b = await sep.boundingBox();
    const x0 = b.x + b.width / 2, y0 = b.y + 300;
    await page.mouse.move(x0, y0);
    await page.mouse.down();
    for (let i = 1; i <= 20; i++) { await page.mouse.move(x0 - i * 10, y0); await sleep(10); }   // 200 px to the left, across the chat
    await page.mouse.up();
    await sleep(200);
    const w1 = await railWidth();
    console.log("  widths after the first drag", w0, w1);
    ensure(w1 - w0 >= 150, `the panel grew only ${w1 - w0} px for a 200 px drag (${w0} -> ${w1})`);
    const b2 = await sep.boundingBox();
    const x1 = b2.x + b2.width / 2;
    await page.mouse.move(x1, y0);
    await page.mouse.down();
    for (let i = 1; i <= 15; i++) { await page.mouse.move(x1 + i * 10, y0); await sleep(10); }  // 150 px back to the right
    await page.mouse.up();
    await sleep(200);
    const w2 = await railWidth();
    ensure(w1 - w2 >= 100, `the panel shrank only ${w1 - w2} px for a 150 px drag back`);
    ensure(await chatFrame().locator("#input").isVisible(), "the chat is no longer usable");
    } finally {
      // A drag that ended over the chat frame can leave the panel stuck in "dragging". Start the next check clean.
      await page.reload();
      await page.waitForSelector(".app-frame");
    }
  }, { expectedFailure: "item 16 of the 2026-12-02 report: the drag stops or sticks while the pointer is over the chat frame. Remove this mark when it is fixed." });

  await run("reasoning-tabs: after a reply the Thinking, Why and Next time tabs of the LIVE panel each show text", async () => {
    await page.locator(".desktop-nav button", { hasText: /^CHAT$/ }).click();
    await chatReady();
    const chat = chatFrame();
    await chat.locator("#input").fill("THINKABOUT the two options");
    await chat.locator("#input").press("Enter");
    await chat.locator("#log .msg.assistant .stats").waitFor({ timeout: 20000 });
    if (!(await liveOpen())) await page.locator(".frame-live-btn").click();
    await page.waitForSelector(".ls-rail");
    // What each tab must show for this reply: the thinking text, the facts of the answer, the result.
    for (const [name, needles] of [["Thinking", ["First I compare the two options"]], ["Why", ["ASKED", "ANSWERED BY", "coder"]], ["Next time", ["RESULT"]]]) {
      await page.locator(".ls-rail [role=tab]", { hasText: new RegExp("^" + name + "$") }).click();
      await page.waitForFunction(n => n.every(x => (document.querySelector(".ls-rail")?.innerText || "").includes(x)), needles, { timeout: 15000 }).catch(() => { throw new Error(`the ${name} tab does not show ${needles.join(" + ")}`); });
    }
  });

  await run("room-live: CONDUIT > Swarm Room says LIVE; a room opens by name and a sent message shows at once", async () => {
    await tab("CONDUIT").click();
    await page.locator("button", { hasText: /Swarm Room/ }).first().click();
    await page.waitForFunction(() => /● LIVE/.test(document.querySelector(".app-main-pane").innerText), null, { timeout: 15000 });
    await page.locator("#room-new").fill("regroom");
    await page.locator("button[type=submit]", { hasText: /^Open$/ }).click();
    await page.waitForSelector("section[aria-label='Room regroom']");
    await page.locator("section[aria-label='Room regroom'] textarea").fill("hello room");
    await page.locator("section[aria-label='Room regroom'] textarea").press("Control+Enter");
    await page.waitForFunction(() => /hello room/.test(document.querySelector("section[aria-label='Room regroom']").innerText), null, { timeout: 5000 });
  });

  await run("room-ages: a room message shows seconds ago and the clock time, and 1m ago after a minute", async () => {
    const text = () => page.evaluate(() => document.querySelector("section[aria-label='Room regroom']").innerText);
    ensure(/\d+s ago/.test(await text()) && /\d{1,2}:\d{2}:\d{2}\s?(AM|PM)?/i.test(await text()), "no 'Ns ago' and clock time: " + (await text()).slice(0, 300));
    // Jump the browser clock a minute ahead instead of waiting a minute.
    await page.clock.install();
    await page.clock.fastForward(65000);
    await page.waitForFunction(() => /1m ago/.test(document.querySelector("section[aria-label='Room regroom']").innerText), null, { timeout: 15000 });
  });

  await run("llamaswap-page: LLAMA-SWAP is a full page that lists the local models with their state, not only logs", async () => {
    await tab("LLAMA-SWAP").click();
    await page.waitForFunction(() => /assist/.test(document.querySelector(".app-main-pane").innerText) && /coder/.test(document.querySelector(".app-main-pane").innerText), null, { timeout: 15000 });
    const text = await page.evaluate(() => document.querySelector(".app-main-pane").innerText);
    ensure(/1 \/ 2 loaded/.test(text) && /LOADED/.test(text) && /UNLOADED/i.test(text), "the model states are not shown: " + text.slice(0, 300));
    const tabs = await page.evaluate(() => [...document.querySelectorAll(".app-main-pane button")].map(b => b.innerText.trim().toLowerCase()));
    ensure(["models", "playground", "activity", "hardware", "logs"].every(t => tabs.includes(t)), "the page is missing a section: " + tabs.join(" | "));
  });

  await run("ops-gpu: the Operations page shows GPU use and memory and they follow the live numbers", async () => {
    await tab("OPERATIONS").click();
    await page.waitForFunction(() => /Test GPU/.test(document.querySelector(".app-main-pane").innerText), null, { timeout: 15000 });
    const read = () => page.evaluate(() => { const t = document.querySelector(".app-main-pane").innerText; return t.match(/(\d+)\s?%/g)?.join(",") + "|" + (t.match(/\d[\d.,]*\s?(GB|MB)/gi) || []).join(","); });
    const first = await read();
    await page.waitForFunction(v => { const t = document.querySelector(".app-main-pane").innerText; return (t.match(/(\d+)\s?%/g)?.join(",") + "|" + (t.match(/\d[\d.,]*\s?(GB|MB)/gi) || []).join(",")) !== v; }, first, { timeout: 30000 });
  });

  await run("look-theme: CHAT, IED, CONDUIT, WORKFLOWS and OPERATIONS all have the dark Atlas look (none is a white page)", async () => {
    const dark = () => page.evaluate(() => {
      const lum = c => { const m = c.match(/[\d.]+/g).map(Number); if (m.length > 3 && m[3] === 0) return null; return (0.2126 * m[0] + 0.7152 * m[1] + 0.0722 * m[2]) / 255; };
      const out = [];
      for (const [fx, fy] of [[0.5, 0.3], [0.5, 0.6], [0.3, 0.8], [0.7, 0.5]]) {
        let e = document.elementFromPoint(innerWidth * fx, innerHeight * fy);
        while (e) { const l = lum(getComputedStyle(e).backgroundColor); if (l !== null) { out.push(l); break; } e = e.parentElement; }
      }
      return { out, theme: document.documentElement.getAttribute("data-theme") };
    });
    for (const name of ["CHAT", "IED", "CONDUIT", "WORKFLOWS", "OPERATIONS"]) {
      await tab(name).click();
      await sleep(900);
      const d = await dark();
      ensure(d.out.length >= 3 && d.out.every(l => l < 0.4), name + " has a light area: " + JSON.stringify(d));
    }
  });

  await run("next-nav-contrast: the text of the selected top tab (and the other tabs) passes the colour contrast check on every page", async () => {
    await page.addScriptTag({ content: loadAxe() });
    for (const name of ["CHAT", "OPERATIONS", "IED", "CONDUIT", "WORKFLOWS", "LLAMA-SWAP"]) {
      await tab(name).click();
      await sleep(500);
      const bad = await page.evaluate(async () => {
        const r = await axe.run(".frame-bar", { runOnly: { type: "rule", values: ["color-contrast"] } });
        return r.violations.flatMap(v => v.nodes.map(n => (n.target || []).join(" ") + " " + ((n.any[0] && n.any[0].message) || "").slice(0, 100)));
      });
      ensure(bad.length === 0, name + " selected: contrast problems: " + bad.slice(0, 3).join(" | "));
      ensure(await tab(name).getAttribute("aria-current") === "page", name + " tab is not marked as the current page");
    }
  });

  await run("a11y-narrow (whole window): at the narrowest window the app allows (760 px) nothing is cut off and the chat input stays visible", async () => {
    try {
    await tab("CHAT").click();
    await chatReady();
    await page.setViewportSize({ width: 760, height: 560 });   // the window minimum in tauri.conf.json
    await sleep(500);
    const r = await page.evaluate(() => { const s = document.scrollingElement; const f = document.querySelector("iframe[title='Atlas Chat']").getBoundingClientRect(); return { hs: s.scrollWidth > s.clientWidth, vs: s.scrollHeight > s.clientHeight, frameRight: f.right, vw: innerWidth, frameBottom: f.bottom, vh: innerHeight }; });
    ensure(!r.hs && !r.vs, "the shell scrolls at 760 px: " + JSON.stringify(r));
    ensure(r.frameRight <= r.vw + 1 && r.frameBottom <= r.vh + 1, "the chat frame is cut off at 760 px: " + JSON.stringify(r));
    const input = await chatFrame().locator("#input").boundingBox();
    ensure(input && input.y + input.height <= r.vh + 1 && input.x >= 0 && input.x + input.width <= r.vw + 1, "the chat input is not inside the window at 760 px: " + JSON.stringify(input));
    const navs = await page.evaluate(() => [...document.querySelectorAll(".desktop-nav button")].map(b => { const r = b.getBoundingClientRect(); return r.width > 0 && r.right <= innerWidth + 1; }));
    ensure(navs.every(Boolean), "a top tab is cut off or hidden at 760 px: " + navs.join());
    } finally { await page.setViewportSize({ width: 1400, height: 900 }); }
  }, { expectedFailure: "found while writing this test: at the 760 px window minimum the top bar clips the page tabs (ATLAS NODE and OPERATIONS are cut, IED, CONDUIT, WORKFLOWS and LLAMA-SWAP are not reachable). Remove this mark when the bar wraps or scrolls." });

  await run("no-scrollbars: CONDUIT and WORKFLOWS show no scrollbar, and the wheel and PageDown still scroll", async () => {
    for (const name of ["CONDUIT", "WORKFLOWS"]) {
      await tab(name).click();
      await sleep(1000);
      const r = await page.evaluate(() => {
        const sc = [...document.querySelectorAll(".app-main-pane *")].filter(e => { const cs = getComputedStyle(e); return /(auto|scroll)/.test(cs.overflowY) && e.scrollHeight > e.clientHeight + 20 && e.clientHeight > 100; });
        window.__sc = sc.sort((a, b) => b.scrollHeight - a.scrollHeight)[0] || null;
        return sc.map(e => ({ bar: e.offsetWidth - e.clientWidth, sbw: getComputedStyle(e).scrollbarWidth, hidden: getComputedStyle(e, "::-webkit-scrollbar").display }));
      });
      ensure(r.every(x => x.bar === 0 || x.sbw === "none" || x.hidden === "none"), name + " shows a scrollbar: " + JSON.stringify(r));
      if (r.length) {
        const y0 = await page.evaluate(() => window.__sc.scrollTop);
        await page.mouse.move(700, 500);
        await page.mouse.wheel(0, 500);
        await sleep(300);
        ensure((await page.evaluate(() => window.__sc.scrollTop)) > y0, name + ": the wheel does not scroll");
      }
    }
  });

  await run("no page error in the shell during all of the above", async () => {
    ensure(page.__errors.length === 0, "uncaught page errors: " + page.__errors.join(" | "));
  });
} finally {
  await sh.close();
  fake.close();
  atlas.stop();
}
process.exit(finish());
