// One command that runs every browser test the card coverage relies on, one after the other, and says which failed.
//   node atlas-rust-desktop/validation-tests/run_browser_suite.mjs            (all)
//   ONLY=reg node ...run_browser_suite.mjs                                     (only names that contain "reg")
// CI runs the same command (job "browser-suite" in .github/workflows/ci.yml).
// Needs: Python 3, Node 22+, Playwright with Chromium and axe-core for the validation-tests folder, and
// `npm ci` in atlas-rust-desktop (the shell tests build the React shell with vite).
// Every script starts its own servers on free or private ports and its own empty data folder. None touches the live
// Atlas (8080, 8090) or the user's data. test_browser_suite_list.py keeps this list and coverage.json in step.
import { spawn } from "node:child_process";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);

// File names (in this folder). Order: fast checks first.
export const SUITE = [
  "e2e_page_never_scrolls.mjs",
  "e2e_work_block.mjs",
  "e2e_send_stop_button.mjs",
  "e2e_reasoning_summary.mjs",
  "e2e_approve_all.mjs",
  "e2e_tool_fail_amber.mjs",
  "e2e_bg_chat_progress.mjs",
  "e2e_reg_chat.mjs",
  "e2e_reg_reply.mjs",
  "e2e_reg_swarm.mjs",
  "e2e_reg_shell_ied.mjs",
  "e2e_reg_shell_pages.mjs",
  "e2e_ui_audit.mjs",
];

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  let chromeBin = process.env.CHROME_BIN || "";
  try { if (!chromeBin) chromeBin = require("playwright").chromium.executablePath(); } catch { /* the scripts find a browser themselves */ }
  const only = process.env.ONLY || "";
  const todo = SUITE.filter(f => !only || f.includes(only));
  const rows = [];
  for (const file of todo) {
    const t0 = Date.now();
    console.log(`\n===== ${file} =====`);
    const code = await new Promise(resolve => {
      const child = spawn(process.execPath, [path.join(HERE, file)], { cwd: HERE, stdio: "inherit", env: { ...process.env, CHROME_BIN: chromeBin } });
      child.on("exit", c => resolve(c ?? 1));
      child.on("error", () => resolve(1));
    });
    rows.push([file, code, Math.round((Date.now() - t0) / 1000)]);
  }
  console.log("\n===== browser suite summary =====");
  for (const [f, c, s] of rows) console.log(`${c === 0 ? "PASS" : "FAIL"}  ${f}  (${s}s)`);
  const bad = rows.filter(r => r[1] !== 0);
  console.log(bad.length ? `\n${bad.length} of ${rows.length} failed` : `\nall ${rows.length} passed`);
  process.exit(bad.length ? 1 : 0);
}
