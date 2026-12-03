// Runs the real logo script from index.html against a tiny fake page and reports when it animates.
// Used by test_logo_orb.py. Plain Node, no packages.
const fs = require("fs");
const path = require("path");

const html = fs.readFileSync(path.join(__dirname, "..", "src-tauri", "resources", "atlas", "index.html"), "utf8");
const start = html.indexOf("(function atlasOrb()");
const script = html.slice(start, html.indexOf("\n})();", start) + "\n})();".length);

function run(reducedAtStart, saved) {
  let frames = 0, queued = null, click = null, onMotion = null;
  const motion = { matches: reducedAtStart, addEventListener: (_type, fn) => { onMotion = fn; } };
  const ctx = new Proxy({}, { get: () => () => ({ addColorStop() {} }), set: () => true });
  const canvas = { clientWidth: 60, getContext: () => ctx };
  const fx = { dataset: {}, title: "", setAttribute() {}, addEventListener: (_type, fn) => { click = fn; } };
  const store = new Map(saved ? [["atlasLogoFx", saved]] : []);
  globalThis.window = { matchMedia: () => motion, devicePixelRatio: 1, addEventListener() {} };
  globalThis.document = { hidden: false, getElementById: (id) => (id === "markFx" ? fx : canvas), addEventListener() {} };
  globalThis.localStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) };
  globalThis.Path2D = class { moveTo() {} lineTo() {} };
  globalThis.requestAnimationFrame = (fn) => { queued = fn; return ++frames; };
  globalThis.cancelAnimationFrame = () => { queued = null; };
  new Function(script)();
  return {
    animating: () => queued !== null,
    click: () => click(),
    mode: () => fx.dataset.fx,
    setReduced: (value) => { motion.matches = value; if (onMotion) onMotion(); },
  };
}

const out = {};
let orb = run(false, null);
out.normal = orb.animating();
orb.setReduced(true);
out.stopsWhenSettingTurnsOn = !orb.animating();
orb.setReduced(false);
out.restartsWhenSettingTurnsOff = orb.animating();

orb = run(true, "full");
out.savedFullStaysStill = !orb.animating();
const clicks = [];
for (let i = 0; i < 3; i++) { orb.click(); clicks.push(orb.animating()); }
out.noClickStartsIt = clicks.every((moving) => !moving);

orb = run(false, "off");
out.savedOffStaysStill = !orb.animating();
console.log(JSON.stringify(out));
