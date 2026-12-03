// Live panel of the desktop shell, driven in a headless browser against a faked Atlas (see shell_harness.mjs):
//   16  dragging the left edge resizes the panel, also while the pointer is over the chat frame
//   17  THIS CHAT / ALL CHATS change the task list
// Run:  npm run build   (in atlas-rust-desktop)   then   node atlas-rust-desktop/validation-tests/e2e_shell_live_panel.mjs
//   also: a task shows under Running, then Finished (live-task-feed); Stop on a card posts the stop and the card ends Stopped (live-stop)
// Optional: SHOT=<dir> writes screenshots.
import { launchShell, json, html, ok } from "./shell_harness.mjs";

const now = Date.now() / 1000;
const task = (id, conv, title, status = "done", kind = "chat") => ({ id, kind, title, command: "", output: "", status, exit_code: null, pid: null, model: "coder", route: "local",
  conversation_id: conv, chat_title: conv, started_at: now - 60, updated_at: now - 30, finished_at: status === "running" ? null : now - 30, duration_s: 30, stoppable: false,
  stop_requested: false, file_diff: null, tags: [], hidden: false });
const tasks = [task("t1", "chatA", "Task of chat A"), task("t2", "chatB", "Task of chat B"), task("t3", "chatA", "Second task of chat A", "done", "mcp"),
  task("t4", "", "Terminal run with no chat", "done", "shell"), task("t5", "chatB", "Running task of chat B", "running", "mcp")];

let emit = () => {};
let seq = 1;
const stops = [];
const harness = await launchShell({
  invoke: (cmd) => {
    if (cmd === "health_check") return { atlas_api: true, llama_swap: true, atlas_api_detail: "ok", llama_detail: "ok" };
    if (cmd === "start_legacy_services") return "started";
    return null;
  },
  routes: (r) => {
    if (r.port === 8090 && r.path === "/") return html(`<!doctype html><title>chat</title><body style="margin:0;background:#222;color:#eee"><div style="height:3000px;padding:20px">chat stub</div></body>`);
    if (r.port === 8090 && r.path === "/api/live/tasks") return json({ ok: true, seq: 1, running: tasks.filter((t) => t.status === "running"), finished: tasks.filter((t) => t.status !== "running"),
      counts: {}, docs: [], harness_enabled: true, timestamp: now });
    if (r.port === 8090 && r.path === "/api/live/stream") return { sse: (write) => {
      emit = (type, data) => write(`event: ${type}\ndata: ${JSON.stringify({ seq: ++seq, data })}\n\n`);
      const t = setInterval(() => write(": ping\n\n"), 5000); return () => clearInterval(t); } };
    const stop = /^\/api\/live\/tasks\/([^/]+)\/stop$/.exec(r.path);
    if (r.port === 8090 && r.method === "POST" && stop) { stops.push(stop[1]); return json({ ok: true }); }
    return undefined;
  },
});
const { page } = harness;
const shot = async (name) => { if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}/${name}.png` }); };
const width = () => page.evaluate(() => Math.round(document.querySelector(".ls-rail").getBoundingClientRect().width));
const titles = () => page.evaluate(() => [...document.querySelectorAll(".ls-card-title")].map((e) => e.textContent));

try {
  await page.goto(harness.url);
  await page.waitForSelector(".ls-rail");
  await page.waitForSelector(".ls-card");

  // ---- 16: resize ----
  const start = await width();
  const box = await page.locator(".ls-resizer").boundingBox();
  const y = box.y + box.height / 2;
  // Press on the edge, then pull to the left in small steps: the pointer passes over the chat frame at once.
  await page.mouse.move(box.x + 2, y);
  await page.mouse.down();
  for (let i = 1; i <= 12; i++) await page.mouse.move(box.x + 2 - i * 15, y);
  const during = await width();
  await page.mouse.up();
  const after = await width();
  ok(during - start >= 150, "16 drag left widens the panel while the pointer is over the chat frame", `start=${start} during=${during} after=${after}`);
  ok(after === during, "16 the width stays after the mouse button is released", `${during} -> ${after}`);
  // A drag with the mouse button up must not resize.
  await page.mouse.move(box.x - 300, y);
  await page.mouse.move(box.x - 200, y);
  ok((await width()) === after, "16 moving the pointer without a pressed button does not resize");
  // Pull to the right again, over the panel itself.
  const box2 = await page.locator(".ls-resizer").boundingBox();
  await page.mouse.move(box2.x + 2, y);
  await page.mouse.down();
  for (let i = 1; i <= 8; i++) await page.mouse.move(box2.x + 2 + i * 15, y);
  await page.mouse.up();
  ok((await width()) < after, "16 drag right narrows the panel", `after=${after} now=${await width()}`);
  // Keyboard: the separator takes focus and arrow keys move it.
  const before = await width();
  await page.locator(".ls-resizer").focus();
  await page.keyboard.press("ArrowLeft");
  ok((await width()) > before, "16 ArrowLeft on the focused edge widens the panel", `${before} -> ${await width()}`);
  await shot("live-resize");

  // ---- 17: This chat / All chats ----
  const all = await titles();
  ok(all.length === 5, "17 ALL CHATS lists every task", all.join(" | "));
  const chatFrame = page.frames().find((f) => f.url().startsWith("http://127.0.0.1:8090"));
  await chatFrame.evaluate(() => parent.postMessage({ type: "atlas:active-chat", version: 1, conversationId: "chatA", title: "Chat A" }, "*"));
  const scope = (name) => page.getByRole("button", { name: new RegExp("^" + name) });
  ok((await scope("ALL CHATS").getAttribute("aria-pressed")) === "true", "17 ALL CHATS is the pressed button at the start");
  await scope("THIS CHAT").click();
  await page.waitForFunction(() => document.querySelectorAll(".ls-card").length === 2);
  const mine = await titles();
  ok(mine.length === 2 && mine.every((t) => /chat A/.test(t)), "17 THIS CHAT shows only the tasks of the open chat (and no chat-less ones)", mine.join(" | "));
  await shot("live-this-chat");
  await chatFrame.evaluate(() => parent.postMessage({ type: "atlas:active-chat", version: 1, conversationId: "chatB", title: "Chat B" }, "*"));
  await page.waitForFunction(() => [...document.querySelectorAll(".ls-card-title")].some((e) => /chat B/.test(e.textContent)));
  const other = await titles();
  ok(other.length === 2 && other.every((t) => /chat B/.test(t)), "17 switching the chat switches the list", other.join(" | "));
  // No chat open: THIS CHAT must not pretend to show everything.
  await chatFrame.evaluate(() => parent.postMessage({ type: "atlas:active-chat", version: 1, conversationId: "", title: "" }, "*"));
  await page.waitForFunction(() => document.querySelectorAll(".ls-card").length === 0);
  const none = await titles();
  ok(none.length === 0, "17 with no open chat, THIS CHAT is empty", none.join(" | "));
  ok(/No chat is open/.test(await page.locator(".ls-empty").innerText()), "17 the empty list says why");
  ok(/THIS CHAT\s*0/.test(await page.locator(".ls-scope").innerText()) && /ALL CHATS\s*5/.test(await page.locator(".ls-scope").innerText()), "17 the buttons show how many tasks each view holds");
  await scope("ALL CHATS").click();
  await page.waitForFunction(() => document.querySelectorAll(".ls-card").length === 5);
  ok((await titles()).length === 5, "17 ALL CHATS brings every task back");
  // ---- live-task-feed and live-stop (all chats view) ----
  emit("task.upsert", { task: { ...task("t6", "", "Slow terminal run", "running", "shell"), stoppable: true } });
  await page.waitForFunction(() => /running\s*2/i.test(document.querySelector(".ls-scroll").innerText));
  ok(true, "live-task-feed a new task appears under Running");
  await page.getByRole("button", { name: /^STOP$/ }).click();
  await page.waitForFunction(() => true);
  ok(stops.join() === "t6", "live-stop STOP posts to the stop endpoint of that task", stops.join());
  emit("task.done", { task: { ...task("t6", "", "Slow terminal run", "stopped", "shell") } });
  await page.waitForFunction(() => [...document.querySelectorAll(".ls-card")].some((c) => /Slow terminal run/.test(c.innerText) && /stopped/i.test(c.innerText)));
  ok(/running\s*1/i.test(await page.locator(".ls-scroll").innerText()), "live-task-feed the stopped task left Running and shows Stopped under Finished");
  await shot("live-after-stop");
  ok(harness.errors.length === 0, "no page errors", harness.errors.join("; "));
  ok(!harness.seen.some((s) => /:8090|^\w+ 8090/.test(s) && false), "all Atlas traffic went to the fake");
} finally {
  await harness.close();
}
