// Shared helper for browser tests of the chat page (index.html): a fake llama-swap, the real server.py
// on free ports and a temp data folder, and a headless Chromium. Nothing here touches the live app
// (ports 8080 and 8090) or the user's data. Used by the test_*.py files that run a .cjs script.
//
//   const { start } = require('./atlas_page_harness.cjs');
//   const h = await start({ settings: {...}, fake: { env: {...} } });
//   const page = await h.newPage({ width: 1400, height: 900 });
//   ... h.stop();
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');

const HERE = __dirname;
const APP = path.join(HERE, '..', 'src-tauri', 'resources', 'atlas');

function loadPlaywright() {
  const roots = [undefined, ...String(process.env.NODE_PATH || '').split(path.delimiter).filter(Boolean)];
  for (const root of roots) {
    try { return require(root ? require.resolve('playwright', { paths: [root] }) : 'playwright'); } catch (e) { /* try next */ }
  }
  return null;
}

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.once('error', reject);
    srv.listen(0, '127.0.0.1', () => { const { port } = srv.address(); srv.close(() => resolve(port)); });
  });
}

async function waitFor(url, tries = 150) {
  for (let i = 0; i < tries; i++) {
    try { if ((await fetch(url)).ok) return true; } catch (e) { /* not up yet */ }
    await new Promise((r) => setTimeout(r, 120));
  }
  return false;
}

async function start(options = {}) {
  const pw = loadPlaywright();
  if (!pw) return null;
  const exe = pw.chromium.executablePath();
  if (!fs.existsSync(exe)) return null;
  const fakePort = await freePort();
  const appPort = await freePort();
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-page-'));
  fs.writeFileSync(path.join(dataDir, 'settings.json'), JSON.stringify({
    server_port: appPort, upstream_port: fakePort, embedding_model: '', mcp_auto_tools: false, ...(options.settings || {}),
  }));
  const py = process.platform === 'win32' ? 'python' : 'python3';
  const procs = [];
  procs.push(spawn(py, [path.join(HERE, 'fake_llama_swap.py'), String(fakePort), '8192'], { stdio: 'ignore' }));
  procs.push(spawn(py, ['server.py'], {
    cwd: APP,
    env: { ...process.env, ATLAS_DATA_DIR: dataDir, ATLAS_OBSERVABILITY_DB: path.join(dataDir, 'o.sqlite3'), ...(options.env || {}) },
    stdio: 'ignore',
  }));
  const base = `http://127.0.0.1:${appPort}`;
  if (!(await waitFor(`${base}/`))) { procs.forEach((p) => p.kill()); return null; }
  const browser = await pw.chromium.launch();
  const pages = [];
  return {
    base, dataDir, appPort, fakePort,
    async newPage(viewport = { width: 1400, height: 900 }, routes = null) {
      const page = await browser.newPage({ viewport });
      page.errors = [];
      page.on('pageerror', (e) => page.errors.push(String(e && e.message || e)));
      if (routes) await routes(page);
      await page.goto(`${base}/`);
      await page.waitForFunction(() => typeof S !== 'undefined' && S.bots && S.bots.length && document.querySelector('#hdrModel'));
      pages.push(page);
      return page;
    },
    async stop() {
      try { await browser.close(); } catch (e) { /* closed */ }
      procs.forEach((p) => { try { p.kill(); } catch (e) { /* gone */ } });
      try { fs.rmSync(dataDir, { recursive: true, force: true }); } catch (e) { /* busy on Windows */ }
    },
  };
}

module.exports = { start, freePort, loadPlaywright };
