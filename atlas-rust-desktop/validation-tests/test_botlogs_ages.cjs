// Swarm Board (atlas_botlogs.js): the ages must move on a poll that returns the same log.
// Runs the real script against a small fake page and a fake clock. Run by test_botlogs_ages.py.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SCRIPT = process.argv[2] || path.join(__dirname, '..', 'src-tauri', 'resources', 'atlas', 'atlas_botlogs.js');
let clock = Date.parse('2026-12-01T12:00:00Z');
class FakeDate extends Date { static now() { return clock; } }
const start = clock / 1000;
const raw = JSON.stringify({ runs: [{ run_id: 'r1', goal: 'g', state: 'done', category: 'code', archived: false, started: start - 7200, lead: null,
  chats: [{ conversation_id: 'c1', bot: 'coder', task: 't', state: 'done', seconds: 4, attempts: 1, lines: [{ ts: start - 5, level: 'info', message: 'wrote file' }] }] }] });

let drawn = 0;
let times = [];
const panel = {
  hidden: true, style: {}, scrollTop: 0, parentNode: null,
  setAttribute() {}, addEventListener() {},
  set innerHTML(html) {
    drawn += 1;
    times = [...html.matchAll(/<time data-ts="([^"]+)">([^<]*)<\/time>/g)]
      .map((m) => ({ textContent: m[2], getAttribute: () => m[1] }));
  },
  querySelector: () => null,
  querySelectorAll: (selector) => (selector === 'time[data-ts]' ? times : []),
};
const inset = { appendChild(el) { el.parentNode = inset; }, querySelector: () => null };
let poll = null;
vm.runInNewContext(fs.readFileSync(SCRIPT, 'utf8'), {
  Date: FakeDate,
  location: { hash: '#/atlas-bot-logs?run=r1' },
  window: { addEventListener() {} },
  document: {
    hidden: false, activeElement: null, head: { appendChild() {} }, documentElement: {},
    createElement: (tag) => (tag === 'section' ? panel : {}),
    getElementById: (id) => (id === 'atlas-botlogs' && panel.parentNode ? panel : null),
    querySelector: (selector) => (selector === '[data-slot="sidebar-inset"]' ? inset : null),
  },
  MutationObserver: class { observe() {} },
  getComputedStyle: () => ({ position: 'relative' }),
  setInterval: (fn) => { poll = fn; return 1; },
  clearInterval() {}, setTimeout, clearTimeout,
  fetch: () => Promise.resolve({ ok: true, text: () => Promise.resolve(raw) }),
});

const settle = () => new Promise((done) => setImmediate(done));
const ages = () => times.map((t) => t.textContent.split(' · ')[0]);

(async () => {
  await settle();
  assert.deepEqual(ages(), ['2h ago', '5s ago'], 'the first draw shows each age');
  const draws = drawn;
  clock += 65 * 1000;
  poll();
  await settle();
  assert.equal(drawn, draws, 'the same log is not drawn again');
  assert.deepEqual(ages(), ['2h ago', '1m ago'], 'the ages move without a new draw');
  console.log('ok');
})().catch((error) => { console.error(error.message); process.exit(1); });
