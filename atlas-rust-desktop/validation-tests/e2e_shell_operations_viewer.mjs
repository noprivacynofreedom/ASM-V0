// Items 13 and 14: the remote session inspector (Operations page, "Wayland / VNC desktop").
//   13  START / STOP for the sandbox desktop: the Docker container behind noVNC on 127.0.0.1:6080
//   14  SAVE SESSION SETTINGS, OPEN IN WINDOW and REFRESH FRAME each do something you can see
// Headless browser, faked Atlas and a faked Tauri backend (see shell_harness.mjs).
// Run:  npm run build   (in atlas-rust-desktop)   then   node atlas-rust-desktop/validation-tests/e2e_shell_operations_viewer.mjs
// Optional: SHOT=<dir> writes screenshots.
import { launchShell, json, html, ok } from "./shell_harness.mjs";

let running = false;
const state = { dockerReady: true, startFails: false };
const opened = [];
const harness = await launchShell({
  invoke: async (cmd, args) => {
    switch (cmd) {
      case "health_check": return { atlas_api: true, llama_swap: true, atlas_api_detail: "", llama_detail: "" };
      case "start_legacy_services": return "started";
      case "node_status": return { node_id: "abc", enabled: false, registered: false, remote_workloads_allowed: false, cpu_percent: 3, memory_total_mb: 16000, memory_available_mb: 8000, gpus: [], gateway_configured: false, trusted_scheduler_configured: false, sandbox_available: true, local_ledger_entries: 0 };
      case "local_ops_snapshot": return { state: { bots: [], chats: [], queue: [] }, mcp_audit: { events: [] } };
      case "gpu_telemetry": return [];
      case "node_local_models": return { models: [] };
      case "probe_viewer": return running && /6080/.test(args.url);
      case "sandbox_status": return { found: true, docker_ready: state.dockerReady, running, vnc_up: running };
      case "sandbox_start":
        if (state.startFails) return { ok: false, message: "port 6080 is used by another program or container. Stop that one first: boom" };
        running = true; return { ok: true, message: "started; it will be stopped when Atlas closes. Open http://127.0.0.1:6080/ " };
      case "sandbox_stop": running = false; return { ok: true, message: "stopped (docker compose stop). The container and its workspace are kept." };
      case "plugin:opener|open_url": opened.push(args.url); return null;
      default: return null;
    }
  },
  routes: (r) => {
    if (r.port === 8090 && r.path === "/") return html("<!doctype html><title>chat</title><body>chat stub</body>");
    if (r.port === 8090 && r.path === "/api/live/tasks") return json({ ok: true, seq: 1, running: [], finished: [], counts: {}, docs: [] });
    if (r.port === 8090 && r.path === "/api/live/stream") return { sse: () => () => {} };
    if (r.port === 6080) return running ? html("<!doctype html><title>noVNC</title><body style='background:#123'>noVNC desktop of the sandbox</body>") : { status: 502, headers: {}, body: "closed" };
    return undefined;
  },
});
const { page } = harness;
const shot = async (name) => { if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}/${name}.png` }); };
const chip = () => page.locator("[data-testid=sandbox-state]").innerText();
const hits6080 = () => harness.seen.filter((s) => /GET 6080\//.test(s)).length;

try {
  await page.goto(harness.url);
  await page.waitForSelector(".ls-rail");
  await page.getByRole("button", { name: "OPERATIONS" }).click();
  await page.waitForSelector("[data-testid=sandbox-state]");
  await page.waitForFunction(() => /STOPPED/.test(document.querySelector("[data-testid=sandbox-state]").textContent));
  ok(/STOPPED/.test(await chip()), "13 the page says the sandbox desktop is stopped");
  ok(await page.getByRole("button", { name: "STOP", exact: true }).isDisabled(), "13 STOP is off while it is stopped");
  const explain = await page.locator(".ops-sandbox").innerText();
  ok(/docker compose up -d/.test(explain) && /docker\/atlas-coder-sandbox/.test(explain) && /not your Windows desktop/.test(explain), "13 the page says what really starts", explain.slice(0, 120).replace(/\n/g, " "));

  await page.getByRole("button", { name: "START SANDBOX DESKTOP" }).click();
  await page.waitForFunction(() => /RUNNING/.test(document.querySelector("[data-testid=sandbox-state]").textContent));
  ok(harness.calls.some((c) => c.cmd === "sandbox_start"), "13 START calls the sandbox_start command");
  ok(/started; it will be stopped/.test(await page.locator("[role=status]").first().innerText()), "13 the result is shown in words");
  await page.waitForFunction(() => document.querySelector("iframe[title='Remote VNC desktop']"));
  const vnc = page.frameLocator("iframe[title='Remote VNC desktop']");
  await vnc.locator("body").getByText("noVNC desktop of the sandbox").waitFor();
  ok(true, "13 the frame shows the desktop after Start");
  ok(await page.getByRole("button", { name: "START SANDBOX DESKTOP" }).isDisabled(), "13 START is off while it runs");
  await shot("ops-sandbox-running");

  await page.getByRole("button", { name: "STOP", exact: true }).click();
  await page.waitForFunction(() => /STOPPED/.test(document.querySelector("[data-testid=sandbox-state]").textContent));
  ok(harness.calls.some((c) => c.cmd === "sandbox_stop"), "13 STOP calls the sandbox_stop command");
  ok(/docker compose stop/.test(await page.locator("[role=status]").first().innerText()), "13 STOP says what it did");

  // A failed start says why and leaves the page usable.
  state.startFails = true;
  await page.getByRole("button", { name: "START SANDBOX DESKTOP" }).click();
  await page.waitForFunction(() => /port 6080 is used/.test(document.querySelector("[role=status]")?.textContent || ""));
  ok(/STOPPED/.test(await chip()), "13 a failed start leaves it stopped and shows the reason");
  state.startFails = false;
  state.dockerReady = false;
  await page.getByRole("button", { name: "OPERATIONS" }).click();
  await page.getByRole("button", { name: /Refresh all/ }).click();
  await page.waitForFunction(() => /DOCKER NOT RUNNING/.test(document.querySelector("[data-testid=sandbox-state]").textContent), null, { timeout: 15000 });
  ok(true, "13 with Docker off the page says Docker is not running");
  state.dockerReady = true;

  // ---- 14 ----
  await page.getByRole("button", { name: "START SANDBOX DESKTOP" }).click();
  await page.waitForFunction(() => /RUNNING/.test(document.querySelector("[data-testid=sandbox-state]").textContent));
  await page.waitForFunction(() => document.querySelector("iframe[title='Remote VNC desktop']"));
  await page.getByLabel(/noVNC \/ VNC web client URL/).fill("http://127.0.0.1:6080/vnc.html");
  await page.getByRole("button", { name: "SAVE SESSION SETTINGS" }).click();
  ok(/^Saved\./.test(await page.locator("p[role=status]").innerText()), "14 SAVE SESSION SETTINGS says it saved");
  ok((await page.evaluate(() => localStorage.getItem("atlas.ops.viewerUrl"))) === "http://127.0.0.1:6080/vnc.html", "14 SAVE keeps the address in this profile");

  await page.getByRole("button", { name: "OPEN IN WINDOW" }).click();
  await page.waitForFunction(() => /Opened http/.test(document.querySelector("p[role=status]")?.textContent || ""));
  ok(opened.join() === "http://127.0.0.1:6080/vnc.html", "14 OPEN IN WINDOW hands the address to the system browser", opened.join());
  await page.getByLabel(/noVNC \/ VNC web client URL/).fill("not a url");
  await page.getByRole("button", { name: "OPEN IN WINDOW" }).click();
  await page.waitForFunction(() => /Nothing to open/.test(document.querySelector("p[role=status]")?.textContent || ""));
  ok(true, "14 OPEN IN WINDOW with a bad address says so");
  await page.getByLabel(/noVNC \/ VNC web client URL/).fill("http://127.0.0.1:6080/");

  const before = hits6080();
  await page.getByRole("button", { name: "REFRESH FRAME" }).click();
  await page.waitForFunction((n) => true, before);
  await page.waitForTimeout(600);
  ok(hits6080() > before, "14 REFRESH FRAME loads the frame again", `${before} -> ${hits6080()} requests`);
  ok(/Frame reloaded/.test(await page.locator("p[role=status]").innerText()), "14 REFRESH FRAME says it reloaded");
  await shot("ops-viewer-buttons");
  ok(harness.errors.length === 0, "no page errors", harness.errors.join("; "));
} finally {
  await harness.close();
}
