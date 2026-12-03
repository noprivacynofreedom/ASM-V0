// Item 15: the top LLAMA-SWAP tab of the desktop shell has a Swarm Board tab.
// Headless browser, faked Atlas (see shell_harness.mjs). The board reads :8091/__atlas/bot-logs.json, shows
// each run with "how long ago" times that move, and Open Chat opens the run in the chat page.
// Run:  npm run build   (in atlas-rust-desktop)   then   node atlas-rust-desktop/validation-tests/e2e_shell_swarm_board.mjs
// Optional: SHOT=<dir> writes screenshots.
import { launchShell, json, html, ok } from "./shell_harness.mjs";

const now = Date.now() / 1000;
const line = (ago, message, level = "info") => ({ seq: 1, ts: now - ago, level, message });
const chat = (id, bot, state, lines, extra = {}) => ({ conversation_id: id, bot, task: `task of ${bot}`, state, status: state, started: now - 100, updated: now - 5, seconds: 80, attempts: 1, error: "", phase: "", routes: [], lines, ...extra });
const runs = [
  { run_id: "sw1", goal: "build a calculator", state: "running", category: "code", archived: false, started: now - 100, updated: now - 5,
    lead: chat("sw1-lead", "Swarm Lead", "running", [line(70, "Lead is combining the answers")]),
    chats: [chat("sw1-a", "10x: Product Manager", "done", [line(95, "Waiting in line.", "info"), line(60, "My job: define scope.")]),
      chat("sw1-b", "10x: SDE", "failed", [line(30, "OpenRouter Free sent back no text", "error")], { error: "OpenRouter Free sent back no text" })] },
  { run_id: "sw2", goal: "write a haiku", state: "done", category: "writing", archived: true, started: now - 7200, updated: now - 7000, lead: null,
    chats: [chat("sw2-a", "writer", "done", [line(7100, "wrote it")])] },
];

const harness = await launchShell({
  invoke: (cmd) => (cmd === "health_check" ? { atlas_api: true, llama_swap: true, atlas_api_detail: "", llama_detail: "" } : cmd === "start_legacy_services" ? "ok" : null),
  routes: (r) => {
    if (r.port === 8090 && r.path === "/") return html(`<!doctype html><title>chat</title><body>chat stub<script>window.__msgs=[];addEventListener("message",e=>__msgs.push(e.data));</script></body>`);
    if (r.port === 8090 && r.path === "/api/live/tasks") return json({ ok: true, seq: 1, running: [], finished: [], counts: {}, docs: [] });
    if (r.port === 8090 && r.path === "/api/live/stream") return { sse: () => () => {} };
    if (r.port === 8091 && r.path === "/__atlas/bot-logs.json") return json({ runs, now, cloud: null });
    return undefined;
  },
});
const { page } = harness;
const shot = async (name) => { if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}/${name}.png` }); };

try {
  await page.goto(harness.url);
  await page.waitForSelector(".ls-rail");
  await page.getByRole("button", { name: "LLAMA-SWAP" }).first().click();
  await page.getByRole("button", { name: /Swarm Board/ }).click();
  await page.waitForSelector("article[aria-label^='Swarm run']");
  ok(/Live and open runs/i.test(await page.locator("section[aria-label='Swarm Board']").innerText()) && (await page.locator("article[aria-label='Swarm run build a calculator']").count()) === 1, "15 the Swarm Board tab lists the live run");
  const filters = await page.getByRole("group", { name: "Filter runs" }).innerText();
  ok(/All \(2\)/.test(filters) && /Live and open \(1\)/.test(filters) && /Problems \(0\)/.test(filters) && /Archive \(1\)/.test(filters), "15 filters count the runs", filters.replace(/\n/g, " "));
  const card = page.locator("article").first();
  ok(/build a calculator/.test(await card.innerText()) && /Swarm Lead/i.test(await card.innerText()) && /Product Manager/.test(await card.innerText()), "15 the card shows goal, lead and bots");
  ok(/Started 1m ago · /.test(await card.innerText()), "15 the start line has how long ago and the clock time", (await card.innerText()).split("\n").find((l) => /Started/.test(l)));
  await card.getByRole("button", { name: "Show all logs" }).click();
  const text = await card.innerText();
  ok(/1m ago · \d{1,2}:\d{2}:\d{2}/.test(text) && /35s ago · /.test(text) === false, "15 each log line has how long ago and the clock time");
  ok(/OpenRouter Free sent back no text/.test(text), "15 a bot problem shows in its log");
  // The ages move on their own.
  const secs = card.locator("time", { hasText: /^\d+s ago/ }).first();
  const first = await secs.innerText();
  await page.waitForTimeout(2100);
  ok((await secs.innerText()) !== first, "15 the ages move without a new poll", `${first} -> ${await secs.innerText()}`);
  await shot("swarm-board-tab");
  await page.getByRole("button", { name: /^Archive \(1\)/ }).click();
  await page.waitForSelector("details");
  ok(/write a haiku/.test(await page.locator("details").first().innerText()), "15 the Archive filter shows finished runs by category");
  await page.getByRole("button", { name: /^All \(2\)/ }).click();
  await page.getByLabel("Search swarm board").fill("calculator");
  ok((await page.locator("article").count()) === 1 && /Archive \(0\)/.test(await page.getByRole("group", { name: "Filter runs" }).innerText()), "15 search narrows the runs");
  await page.getByLabel("Search swarm board").fill("");
  // Open Chat goes to the chat page with the run id.
  await page.getByRole("button", { name: "Open Chat" }).first().click();
  const chatFrame = page.frames().find((f) => f.url().startsWith("http://127.0.0.1:8090"));
  await chatFrame.waitForFunction(() => window.__msgs.some((m) => m && m.type === "atlas:open-chat"));
  const msg = await chatFrame.evaluate(() => window.__msgs.find((m) => m.type === "atlas:open-chat"));
  ok(msg.run_id === "sw1" && msg.conversation_id === "sw1-lead", "15 Open Chat sends the run and its lead chat to the chat page", JSON.stringify(msg));
  await page.waitForSelector("iframe[title='Atlas Chat']");
  ok(await page.getByRole("button", { name: "CHAT" }).first().getAttribute("aria-current") === "page", "15 Open Chat switches to the chat page");
  ok(harness.errors.length === 0, "no page errors", harness.errors.join("; "));
} finally {
  await harness.close();
}
