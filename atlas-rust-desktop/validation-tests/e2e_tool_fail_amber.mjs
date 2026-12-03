// A "no action needed" tool step (e.g. a skipped duplicate) renders amber (warn), not red (error);
// a real failure still renders red. Checks renderToolStepRowHtml's output in the loaded page.
// Run from anywhere:  node atlas-rust-desktop/validation-tests/e2e_tool_fail_amber.mjs
// Needs Python 3 and Playwright.
import { spawn } from "node:child_process";
import fs from "node:fs"; import os from "node:os"; import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
const require = createRequire(import.meta.url);
let chromium;
try { ({ chromium } = require("playwright")); } catch { ({ chromium } = require(require.resolve("playwright", { paths: ["/opt/node22/lib/node_modules", "/usr/local/lib/node_modules", "/usr/lib/node_modules"] }))); }
const HERE = path.dirname(fileURLToPath(import.meta.url));
const APP = path.join(HERE, "..", "src-tauri", "resources", "atlas");
const FAKE_PORT = 18441, APP_PORT = 18442;
const data = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-amber-"));
fs.writeFileSync(path.join(data, "settings.json"), JSON.stringify({ server_port: APP_PORT, upstream_port: FAKE_PORT, embedding_model: "", mcp_auto_tools: false }));
const py = process.platform === "win32" ? "python" : "python3";
const procs = [spawn(py, [path.join(HERE, "fake_llama_swap.py"), String(FAKE_PORT), "8192"], { stdio: "ignore" }),
  spawn(py, ["server.py"], { cwd: APP, env: { ...process.env, ATLAS_DATA_DIR: data, ATLAS_OBSERVABILITY_DB: path.join(data, "o.sqlite3") }, stdio: "ignore" })];
process.on("exit", () => procs.forEach(p => p.kill()));
for (let i = 0; i < 100; i++) { try { if ((await fetch(`http://127.0.0.1:${APP_PORT}/`)).ok) break; } catch {} await new Promise(r => setTimeout(r, 150)); }

const browser = await chromium.launch();
const page = await browser.newPage();
await page.goto(`http://127.0.0.1:${APP_PORT}/`);
await page.waitForFunction(() => typeof renderToolStepRowHtml === "function");

// Benign skip is keyed on the backend's structured duplicate_suppressed flag, not the error text.
const dup = await page.evaluate(() => renderToolStepRowHtml({ tool: "web_search", status: "FAILED", error: "Duplicate: you already called this exact tool", duplicate_suppressed: true, round: 1 }, 0, {}));
const real = await page.evaluate(() => renderToolStepRowHtml({ tool: "web_search", status: "FAILED", error: "failed. connection refused", round: 1 }, 0, {}));
// A genuine failure whose text contains "duplicate" but has NO flag must stay red.
const realDup = await page.evaluate(() => renderToolStepRowHtml({ tool: "web_search", status: "FAILED", error: "failed. could not remove duplicate rows", round: 1 }, 0, {}));
await browser.close();

let fails = 0;
const expect = (name, cond) => { console.log((cond ? "PASS " : "FAIL ") + name); if (!cond) fails++; };
// Benign skip: amber, no-action wording, none of the red error markers.
expect("skip row uses amber (k-warn)", dup.includes("k-warn") && !dup.includes("k-bad"));
expect("skip row uses the warn pill", dup.includes("ah-pill warn"));
expect("skip row says NO ACTION NEEDED, not NEEDS FIX", dup.includes("NO ACTION NEEDED") && !dup.includes("NEEDS FIX"));
expect("skip diag heading is not WHAT WENT WRONG", dup.includes("SKIPPED") && !dup.includes("WHAT WENT WRONG"));
expect("skip indent is amber, not err", dup.includes("ah-indent warn") && !dup.includes("ah-indent err"));
// Real failure: still red.
expect("real error stays red (k-bad)", real.includes("k-bad") && !real.includes("k-warn"));
expect("real error still says NEEDS FIX / WHAT WENT WRONG", real.includes("NEEDS FIX") && real.includes("WHAT WENT WRONG"));
// A real failure that merely mentions "duplicate" must NOT be treated as a benign skip.
expect("error text with 'duplicate' but no flag stays red", realDup.includes("k-bad") && !realDup.includes("k-warn") && !realDup.includes("NO ACTION NEEDED"));

console.log(fails ? `\n${fails} CHECK(S) FAILED` : "\nE2E PASSED: benign skips are amber, real errors stay red");
process.exit(fails ? 1 : 0);
