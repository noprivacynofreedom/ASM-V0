// Regression checks for how a reply is shown and ended, against a fake model that misbehaves on purpose.
// Cards: rel-progress-idle, reason-think, rel-runaway, rel-english, rel-failed-history, chat-bigfile (loop guard side).
// Real server.py + real index.html in headless Chromium. No live ports, no real cloud keys.
// Run: node atlas-rust-desktop/validation-tests/e2e_reg_reply.mjs   (needs Python 3 and Playwright)
import { freePorts, startFakeModel, startAtlas, loadPlaywright, openChat, makeRunner, ensure, sleep } from "./e2e_lib/atlas_harness.mjs";

const { chromium } = loadPlaywright();
const [fakePort, appPort] = await freePorts(2);
// Many different Chinese characters, so the loop guard (same text again) does not stop it first.
const chinese = Array.from({ length: 400 }, (_, i) => String.fromCharCode(0x4e00 + ((i * 37) % 4000)));
const fake = await startFakeModel(fakePort, {
  models: ["assist", "coder"],
  script: body => {
    const last = String([...(body.messages || [])].reverse().find(m => m.role === "user")?.content || "");
    if (/EMPTYREPLY/.test(last)) return { empty: true };
    if (/RUNAWAY/.test(last)) return { chunks: Array(5000).fill("The same sentence repeats again and again. "), delayMs: 2 };
    if (/DRIFT/.test(last)) return { chunks: ["Sure, here is the answer. ", ...chinese.map((c, i) => (i % 10 === 9 ? c + " " : c))], delayMs: 2 };
    if (/THINKTAGS/.test(last)) return { text: "<think>secret plan to compute</think>The answer is 42." };
    if (/THINKFIELD/.test(last)) return { reasoningChunks: ["hidden chain of thought one. ", "hidden chain of thought two. "], text: "The clean answer.", delayMs: 20 };
    if (/PROGRESSBOX/.test(last)) return { text: "Here is the plan.\n\n```kanban\ndone: Checked status\ndoing: Reviewing files\ntodo: Confirm next step\n```\n" };
    return { delayMs: 10 };
  },
});
const atlas = await startAtlas({ upstream: fakePort, port: appPort });
const browser = await chromium.launch();
const { run, finish } = makeRunner("reply regressions");
const send = async (page, text) => { await page.fill("#input", text); await page.press("#input", "Enter"); };
const waitEnded = (page, ms = 30000) => page.waitForFunction(() => document.querySelector("#stop").hidden && document.querySelectorAll("#log .msg.assistant").length > 0, null, { timeout: ms });
const bodyOf = page => page.evaluate(() => { const b = [...document.querySelectorAll("#log .msg.assistant .body")].pop(); return b ? b.innerText : ""; });
const movingMarks = page => page.evaluate(() => [...document.querySelectorAll("#log .msg.assistant *")]
  .filter(e => { const cs = getComputedStyle(e); return cs.animationName && cs.animationName !== "none" && cs.animationPlayState !== "paused" && (cs.animationIterationCount === "infinite" || parseFloat(cs.animationIterationCount) > 1); })
  .map(e => (e.className && e.className.baseVal === undefined ? e.className : String(e.className && e.className.baseVal)) + ":" + getComputedStyle(e).animationName));

try {
  await run("rel-progress-idle: when the reply ends no progress step keeps spinning, also after a reload", async () => {
    const page = await openChat(browser, atlas.url);
    await send(page, "PROGRESSBOX please");
    await waitEnded(page);
    const text = await page.evaluate(() => [...document.querySelectorAll("#log .msg.assistant")].pop().innerText);
    ensure(/1 OF 3 DONE/i.test(text) && /Reviewing files/.test(text), "the progress box did not show: " + text.slice(0, 200));
    ensure(!/In progress/i.test(text), "an open step is still called In progress");
    ensure((await movingMarks(page)).length === 0, "something still moves after the reply ended: " + (await movingMarks(page)).join());
    await sleep(800);                                      // the chat is saved; a reload shows it as an old chat
    await page.reload();
    await page.waitForFunction(() => document.querySelectorAll("#log .msg.assistant").length > 0, null, { timeout: 15000 });
    ensure(/Reviewing files/.test(await page.evaluate(() => document.querySelector("#log").innerText)), "the old chat did not come back with its box");
    ensure((await movingMarks(page)).length === 0, "an old chat shows a moving mark: " + (await movingMarks(page)).join());
    await page.context().close();
  });

  await run("reason-think: thinking goes to the Reasoning view, the answer stays clean (field and <think> tags)", async () => {
    const page = await openChat(browser, atlas.url);
    await send(page, "THINKFIELD please");
    await waitEnded(page);
    ensure((await bodyOf(page)).trim() === "The clean answer.", "answer body: " + JSON.stringify(await bodyOf(page)));
    ensure(/hidden chain of thought one/.test(await page.evaluate(() => [...document.querySelectorAll("#log .msg.assistant")].pop().textContent)), "the thinking is not in the reply's Reasoning view");
    await page.evaluate(() => newChat());
    await send(page, "THINKTAGS please");
    await waitEnded(page);
    const body = await bodyOf(page);
    ensure(/The answer is 42\./.test(body), "answer missing: " + body);
    ensure(!/<\/?think/i.test(body) && !/secret plan/.test(body), "think tags or thinking text leaked into the answer: " + body);
    ensure(/secret plan to compute/.test(await page.evaluate(() => [...document.querySelectorAll("#log .msg.assistant")].pop().textContent)), "the tagged thinking was thrown away instead of shown in the Reasoning view");
    await page.context().close();
  });

  await run("rel-runaway: a model that repeats itself is stopped by Atlas, with a plain notice", async () => {
    const page = await openChat(browser, atlas.url);
    await send(page, "RUNAWAY please");
    await waitEnded(page, 30000);
    const body = await bodyOf(page);
    ensure(/stopped this reply: the model was repeating itself/i.test(body), "no stop notice: " + body.slice(-200));
    ensure(body.length < 4000, "the repeated text was not cut: " + body.length + " characters");
    const t0 = Date.now();
    while (fake.state.open > 0 && Date.now() - t0 < 8000) await sleep(100);
    ensure(fake.state.open === 0, "the model request was left running");
    await page.context().close();
  });

  await run("rel-english: a reply that drifts into Chinese unasked is stopped; the model is told to answer in English", async () => {
    const page = await openChat(browser, atlas.url);
    const before = fake.calls.length;
    await send(page, "DRIFT please explain it plainly");
    await waitEnded(page, 30000);
    const body = await bodyOf(page);
    const cjk = (body.match(/[㐀-鿿]/g) || []).length;
    ensure(cjk <= 80, cjk + " Chinese characters reached the page");
    ensure(/stopped this reply: the model switched language/i.test(body), "no language stop notice: " + body.slice(-200));
    const system = String((fake.calls[before].messages || []).find(m => m.role === "system")?.content || "");
    ensure(/english/i.test(system), "the system prompt does not tell the model to answer in English");
    await page.context().close();
  });

  await run("rel-failed-history: after a failed reply the next request does not carry the old error as the model's words", async () => {
    const page = await openChat(browser, atlas.url);
    await send(page, "EMPTYREPLY please");
    await waitEnded(page, 40000);
    const shown = await bodyOf(page);
    ensure(/no text|returned no|error/i.test(shown), "the failed reply showed no error: " + shown);
    const before = fake.calls.length;
    await send(page, "second question after the failure");
    await page.waitForFunction(() => /Hello from the fake model/.test(document.querySelector("#log").innerText), null, { timeout: 20000 });
    const req = fake.calls.slice(before).pop();
    const assistants = (req.messages || []).filter(m => m.role === "assistant").map(m => String(m.content || ""));
    ensure(!assistants.some(t => /returned no text|Press Retry|tried to restart/i.test(t)), "the old error went back to the model: " + JSON.stringify(assistants));
    await page.context().close();
  });
} finally {
  await browser.close();
  fake.close();
  atlas.stop();
}
process.exit(finish());
