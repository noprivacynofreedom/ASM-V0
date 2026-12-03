// Items 19 and 20: the IED tab bar and the Learning / Knowledge pages.
//   19  the selected tab and the accents of Learning and Knowledge are the app's purple, not amber
//   20  the tabs read Learning and Knowledge
// The whole IED page sits behind a Firebase sign-in, so this bundles the real tab bar and the two real pages
// (validation-tests/ied_visual_entry.tsx) with esbuild and shows them with the built stylesheet (dist/) under
// the Atlas Web theme. Run:  npm run build   (in atlas-rust-desktop)   then   node .../e2e_shell_ied_colours.mjs
// Optional: SHOT=<dir> writes screenshots.
import path from "node:path";
import fs from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { launchShell, DIST, ok } from "./shell_harness.mjs";

const require = createRequire(import.meta.url);
const esbuild = require("esbuild");
const HERE = path.dirname(fileURLToPath(import.meta.url));
const bundle = await esbuild.build({
  entryPoints: [path.join(HERE, "ied_visual_entry.tsx")], bundle: true, write: false, format: "iife", platform: "browser", jsx: "automatic",
  define: { "import.meta.env": "{}" }, logLevel: "error",
});
const code = bundle.outputFiles[0].text;
const css = fs.readdirSync(path.join(DIST, "assets")).filter((f) => f.endsWith(".css")).sort();

const harness = await launchShell({ invoke: () => null, routes: () => undefined, viewport: { width: 1400, height: 900 } });
const { page } = harness;
const shot = async (name) => { if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}/${name}.png` }); };

// "rgb(r, g, b)" or "color(srgb ...)" or "oklab/oklch" -> [r,g,b,a] 0-255 through a canvas.
const hueOfAll = () => page.evaluate(() => {
  const c = document.createElement("canvas").getContext("2d");
  const rgba = (value) => { c.clearRect(0, 0, 1, 1); c.fillStyle = "#000"; c.fillStyle = value; c.fillRect(0, 0, 1, 1); const d = c.getImageData(0, 0, 1, 1).data; return [d[0], d[1], d[2], d[3] / 255]; };
  const hue = ([r, g, b]) => { r /= 255; g /= 255; b /= 255; const mx = Math.max(r, g, b), mn = Math.min(r, g, b), d = mx - mn; if (!d) return [0, 0]; const l = (mx + mn) / 2;
    const s = d / (1 - Math.abs(2 * l - 1)); let h = mx === r ? ((g - b) / d) % 6 : mx === g ? (b - r) / d + 2 : (r - g) / d + 4; return [(h * 60 + 360) % 360, s]; };
  const amber = [];
  for (const el of document.querySelectorAll("#root *")) {
    const st = getComputedStyle(el);
    for (const prop of ["color", "backgroundColor", "borderTopColor", "borderBottomColor", "borderLeftColor", "borderRightColor", "outlineColor", "accentColor"]) {
      if (prop.startsWith("border") && parseFloat(st[prop.replace("Color", "Width")]) === 0) continue;
      if (st[prop] === "auto") continue;
      const [r, g, b, a] = rgba(st[prop]);
      if (a < 0.05) continue;
      const [h, s] = hue([r, g, b]);
      if (h >= 25 && h <= 60 && s > 0.45) amber.push(`${el.tagName.toLowerCase()}.${String(el.className).split(" ").slice(0, 3).join(".")} ${prop}=${st[prop]}`);
    }
  }
  return amber;
});
const rgbOf = (value) => page.evaluate((v) => { const c = document.createElement("canvas").getContext("2d"); c.fillStyle = v; c.fillRect(0, 0, 1, 1); return [...c.getImageData(0, 0, 1, 1).data].slice(0, 3); }, value);

try {
  await page.goto(harness.url + "assets/none");  // a blank page on the harness origin
  await page.setContent(`<!doctype html><html data-theme="atlasweb"><head><meta charset="utf-8">${css.map((f) => `<link rel="stylesheet" href="${harness.url}assets/${f}">`).join("")}</head><body style="margin:0;background:#0a080e"><div id="root"></div></body></html>`);
  await page.addScriptTag({ content: code });
  await page.waitForSelector("nav[aria-label='IED pages']");
  await page.waitForSelector("text=Nightmare Syllabus");
  // The page stylesheet is the theme's source of truth: take the accent from it.
  const accent = await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--aw-accent").trim());

  const tabs = await page.locator("nav[aria-label='IED pages'] button").allInnerTexts();
  ok(tabs.join(",") === "Learning,Knowledge,Practice,Writeups", "20 the tabs read Learning and Knowledge", tabs.join(","));
  ok(!/Curriculum|Archive/.test(await page.locator("nav[aria-label='IED pages']").innerText()), "20 no tab still says Curriculum or Archive");

  const selectedTab = page.locator("nav[aria-label='IED pages'] button[aria-current=page]");
  const border = await selectedTab.evaluate((el) => getComputedStyle(el).borderBottomColor);
  ok(JSON.stringify(await rgbOf(border)) === JSON.stringify(await rgbOf(accent)), "19 the selected tab underline is the app's purple", `${border} vs ${accent}`);
  const text = await selectedTab.evaluate((el) => getComputedStyle(el).color);
  const [r, g, b] = await rgbOf(text);
  ok(b > g + 20 && r > g + 10, "19 the selected tab text is purple", text);

  // The colour scan must be able to see amber, or "none left" proves nothing.
  await page.evaluate(() => { const e = document.createElement("span"); e.id = "probe"; e.className = "text-amber-500"; e.textContent = "x"; document.querySelector("#root").append(e); });
  ok((await hueOfAll()).some((l) => /^span/.test(l)), "19 the colour scan sees an amber element");
  await page.evaluate(() => document.getElementById("probe").remove());

  let warm = await hueOfAll();
  ok(warm.length === 0, "19 Learning has no amber colour left", warm.slice(0, 6).join(" | "));
  await shot("ied-learning");

  await page.getByRole("button", { name: "Knowledge" }).click();
  await page.waitForSelector("text=Import to archive");
  ok(!/Upload \.zip|Import Nightmare\.zip/.test(await page.locator("main").innerText()), "18 the archive page names its import button Import to archive");
  warm = await hueOfAll();
  ok(warm.length === 0, "19 Knowledge has no amber colour left", warm.slice(0, 6).join(" | "));
  const importBg = await page.getByText("Import to archive").evaluate((el) => getComputedStyle(el.closest("label")).backgroundColor);
  ok(JSON.stringify(await rgbOf(importBg)) !== JSON.stringify([245, 158, 11]), "19 the import button is not amber", importBg);
  await shot("ied-knowledge");
  ok(harness.errors.length === 0, "no page errors", harness.errors.join("; "));
} finally {
  await harness.close();
}
