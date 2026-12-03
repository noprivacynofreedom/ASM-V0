// When a model's chat template drops the tool list, it answers in plain text and no approval card can ever
// appear (item 1, test round 2026-12-02: "A tool call shows no approval prompt and no Approve button").
// The backend already detects this (mcp_chat.tools_ignored) and attaches atlas_notice to the reply; this
// checks the page makes that visible as a clear attention banner, not just a trailing quote easy to miss.
// Run: node atlas-rust-desktop/validation-tests/e2e_tools_dropped_notice.mjs   (needs Python 3 and Playwright)
import { freePorts, startFakeModel, startAtlas, loadPlaywright, openChat, makeRunner, ensure, sleep } from "./e2e_lib/atlas_harness.mjs";

const { chromium } = loadPlaywright();
const [fakePort, appPort] = await freePorts(2);
const fake = await startFakeModel(fakePort, {
  models: ["assist"],
  script: () => ({ text: "Would you like to proceed?", delayMs: 5 }),
});
const atlas = await startAtlas({ upstream: fakePort, port: appPort, settings: { mcp_auto_tools: true } });
const { run, finish } = makeRunner("tools-dropped notice");

let browser = null;
try {
  browser = await chromium.launch();
  await run("tools-dropped: the page shows an attention banner, not just a buried note", async () => {
    const page = await openChat(browser, atlas.url);
    await page.waitForFunction(() => [...document.querySelectorAll("#hdrModel option")].some(o => o.value === "assist"));
    await page.selectOption("#hdrModel", "assist");
    await page.fill("#input", "edit the config file"); await page.press("#input", "Enter");
    await page.waitForFunction(() => /Would you like to proceed/.test(document.querySelector("#log").innerText), null, { timeout: 15000 });
    await sleep(300);
    const info = await page.evaluate(() => ({
      state: document.querySelector("#activityState")?.textContent || "",
      detail: document.querySelector("#activityDetail")?.textContent || "",
      panelHidden: document.querySelector("#activityCompanion")?.hidden,
    }));
    ensure(!info.panelHidden, "the activity panel is hidden");
    ensure(/no tools available/i.test(info.state), "the activity state does not say tools are unavailable: " + info.state);
    ensure(/pick a model that supports tools/i.test(info.detail), "the activity detail does not explain why: " + info.detail);
    await page.context().close();
  });

  await run("tools-dropped: the banner survives a swarm bar on the same chat", async () => {
    const page = await openChat(browser, atlas.url);
    await page.waitForFunction(() => [...document.querySelectorAll("#hdrModel option")].some(o => o.value === "assist"));
    await page.selectOption("#hdrModel", "assist");
    // Mark the open chat as an active swarm bar chat before the reply lands, so the completion path's
    // swarm-activity sync is live too (CodeRabbit #4760260037: it used to overwrite the banner below).
    await page.evaluate(() => { const c = chat(); c.swarmRun = "r1"; c.swarmLive = true; });
    await page.fill("#input", "edit the config file"); await page.press("#input", "Enter");
    await page.waitForFunction(() => /Would you like to proceed/.test(document.querySelector("#log").innerText), null, { timeout: 15000 });
    await sleep(300);
    const info = await page.evaluate(() => ({
      state: document.querySelector("#activityState")?.textContent || "",
      detail: document.querySelector("#activityDetail")?.textContent || "",
    }));
    ensure(/no tools available/i.test(info.state), "the swarm bar overwrote the banner: " + info.state);
    ensure(/pick a model that supports tools/i.test(info.detail), "the swarm bar overwrote the detail: " + info.detail);
    await page.context().close();
  });
} finally {
  if (browser) await browser.close();
  fake.close();
  atlas.stop();
}
process.exit(finish());
