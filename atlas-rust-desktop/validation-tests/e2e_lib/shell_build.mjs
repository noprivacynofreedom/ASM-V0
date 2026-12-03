// Builds the shell for the browser tests: the normal sources, with Firebase swapped for in-memory stand-ins
// (firebase_stubs/) so the IED pages open without a Google sign-in. Only the test build is changed, never the app.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL_ROOT = path.join(HERE, "..", "..");

export function buildShell() {
  const vite = path.join(SHELL_ROOT, "node_modules", "vite", "bin", "vite.js");
  if (!fs.existsSync(vite)) throw new Error("vite is not installed: run npm ci in atlas-rust-desktop");
  const out = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-shell-dist-"));
  const cfg = path.join(out + "-cfg.mjs");
  const stub = f => path.join(HERE, "firebase_stubs", f).split(path.sep).join("/");
  fs.writeFileSync(cfg, `
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
const req = createRequire(${JSON.stringify(path.join(SHELL_ROOT, "package.json"))});
const tailwind = (await import(pathToFileURL(req.resolve("@tailwindcss/vite")).href)).default;
export default {
  root: ${JSON.stringify(SHELL_ROOT)},
  plugins: [tailwind()],
  clearScreen: false,
  resolve: { alias: { "firebase/app": ${JSON.stringify(stub("app.mjs"))}, "firebase/auth": ${JSON.stringify(stub("auth.mjs"))}, "firebase/firestore": ${JSON.stringify(stub("firestore.mjs"))} } },
  define: { "import.meta.env.VITE_FIREBASE_API_KEY": JSON.stringify("test-key-not-real") },
  build: { outDir: ${JSON.stringify(out)}, emptyOutDir: true, target: "chrome110", minify: false },
  server: { fs: { allow: [${JSON.stringify(path.join(SHELL_ROOT, ".."))}] } },
};
`);
  const r = spawnSync(process.execPath, [vite, "build", "--config", cfg, "--logLevel", "error"], { cwd: SHELL_ROOT, encoding: "utf8", timeout: 240000 });
  try { fs.rmSync(cfg); } catch {}
  if (r.status !== 0) throw new Error("vite build failed: " + String(r.stderr || r.stdout).slice(0, 900));
  return out;
}
