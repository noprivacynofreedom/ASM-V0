// Regression checks for the swarm cards a person tested by hand on 2026-12-02, run for real:
// a /swarm run through the real server.py swarm pipeline, against a slow fake model.
// Cards: swarm-background, swarm-bg-link, swarm-steps.
// Run: node atlas-rust-desktop/validation-tests/e2e_reg_swarm.mjs   (needs Python 3 and Playwright)
import { freePorts, startFakeModel, startAtlas, loadPlaywright, openChat, makeRunner, ensure, sleep } from "./e2e_lib/atlas_harness.mjs";

const { chromium } = loadPlaywright();
const [fakePort, appPort] = await freePorts(2);
const slowWords = "Here is a slowly written answer that takes a few seconds to arrive for this stage of the work.".split(/(?<= )/);
const fake = await startFakeModel(fakePort, {
  models: ["assist", "coder", "tasks", "mentor", "deepseek-local"],
  script: body => {
    const all = JSON.stringify(body.messages || []);
    if (/SLOWRUN/.test(all)) return { chunks: slowWords, delayMs: 260 };   // a swarm stage takes a few seconds
    return { delayMs: 10 };
  },
});
const atlas = await startAtlas({ upstream: fakePort, port: appPort, env: { ATLAS_SWARM_LOCAL_PIPELINE: "1" } });
const browser = await chromium.launch();
const { run, finish } = makeRunner("swarm regressions");
const leadOf = page => page.evaluate(() => { const l = S.chats.find(c => c.swarmFinal); return l ? { id: l.id, status: l.swarmStatus || "", phase: l.swarmPhase || "", live: !!l.swarmLive, run: l.swarmRun } : null; });

try {
  const page = await openChat(browser, atlas.url);
  const state = { leadId: "" };

  await run("swarm-background: Start swarm run (Background) opens a run that keeps going while you chat elsewhere", async () => {
    await page.click("#backgroundBtn");
    await page.waitForFunction(() => document.querySelector("#backgroundDlg")?.open);
    await page.selectOption("#backgroundMode", "local");   // 100% local, with the Plan > Combine > Test > Review lead (env below)
    await page.fill("#backgroundGoal", "write a hello function SLOWRUN");
    await page.click("#backgroundDlg button[value=start]");
    await page.waitForFunction(() => S.chats.some(c => c.swarmFinal), null, { timeout: 20000 });
    const lead = await leadOf(page);
    state.leadId = lead.id;
    ensure(lead.status === "" || lead.status === undefined || lead.live || lead.phase, "the run is not marked as working: " + JSON.stringify(lead));
    // keep chatting in an ordinary chat while the run works
    await page.evaluate(() => { const b = S.bots[0]; S.bot = b.id; newChat(); });
    await page.fill("#input", "hello while the swarm works");
    await page.press("#input", "Enter");
    await page.waitForFunction(() => /Hello from the fake model/.test(document.querySelector("#log").innerText), null, { timeout: 20000 });
    const mid = await leadOf(page);
    ensure(!mid.status, "the run ended before the test could look at it: " + JSON.stringify(mid));
  });

  await run("swarm-bg-link: another chat shows a BACKGROUND RUN button, and it opens the running swarm", async () => {
    const bar = page.locator("#swarmBar [data-openrun]");
    await bar.first().waitFor({ state: "visible", timeout: 10000 });
    ensure(/BACKGROUND RUN/i.test(await bar.first().innerText()), "the button does not say BACKGROUND RUN");
    await bar.first().click();
    await page.waitForFunction(id => S.chat === id, state.leadId);
    ensure(await page.locator("#swarmBar .st").count() >= 3, "the swarm status bar with its steps did not open");
  });

  await run("swarm-steps: clicking a step opens its live stage view, a second click closes it", async () => {
    const step = page.locator("#swarmBar .st[data-view]").first();
    await step.click();
    await page.waitForFunction(() => { const v = document.querySelector("#stageView"); return v && !v.hidden && v.innerText.trim().length > 0; }, null, { timeout: 8000 });
    ensure(await page.locator("#stageView").isVisible(), "stage view is not visible");
    const same = page.locator("#swarmBar .st[data-view].sel").first();
    await same.click();
    await page.waitForFunction(() => document.querySelector("#stageView").hidden, null, { timeout: 5000 });
  });

  await run("swarm-background: the run finishes by itself and the link goes away", async () => {
    const t0 = Date.now();
    let lead;
    while (Date.now() - t0 < 120000) { lead = await leadOf(page); if (lead && lead.status) break; await sleep(500); }
    ensure(lead && lead.status === "completed", "the run did not finish: " + JSON.stringify(lead));
    await page.evaluate(() => { newChat(); });
    await page.waitForFunction(() => !document.querySelector("#swarmBar [data-openrun]"), null, { timeout: 8000 });
    ensure(!(await page.evaluate(() => activeSwarmLeads().length)), "a finished run still counts as working");
  });
  await page.context().close();
} finally {
  await browser.close();
  fake.close();
  atlas.stop();
}
process.exit(finish());
