// A stopped or failed reply must not read DONE on its WORK card, and the RunPod badge shows the real pod state
// (test round 2026-12-02, 12.png and the RunPod card). Runs the real index.html in headless Chromium.
// Run by test_reply_outcome_badges.py. Prints "ok" or exits 1.
const assert = require('node:assert/strict');
const { start } = require('./atlas_page_harness.cjs');

(async () => {
  const h = await start();
  if (!h) { console.log('skip: no Playwright browser'); process.exit(77); }
  try {
    const page = await h.newPage();
    const pill = (html) => (/class="ah-pill ([a-z]+)">([A-Z ]+)</.exec(html) || []).slice(1, 3).join(':');
    const r = await page.evaluate(async () => {
      const base = { model: 'm', elapsedSeconds: 3, thinking: 'some thinking', toolEvents: [], sources: [], live: false };
      const out = {
        done: renderActionHistoryHtml(base), stopped: renderActionHistoryHtml({ ...base, outcome: 'STOPPED' }),
        failed: renderActionHistoryHtml({ ...base, outcome: 'ERROR' }),
      };
      // a saved reply that was stopped keeps its badge after the chat is drawn again
      const c = newChat();
      c.messages.push({ role: 'user', content: 'q' }, { role: 'assistant', content: 'part', reasoningSummary: 'r', stopped: true, model: 'm', elapsedSeconds: 3 });
      renderLog();
      out.saved = document.querySelector('#log .msg.assistant .ah-pill')?.textContent || '';
      // RunPod: the real state wins over the wanted state
      const answers = {};
      window.fetch = async (url) => ({ ok: true, json: async () => answers.d });
      const badge = async (d) => { answers.d = d; await loadRunpodStatus(); return [$('#rtPodBadge').textContent, $('#rtPodBadge').className, $('#rtPodMeta').textContent]; };
      const pod = { id: 'p1', name: 'n', desiredStatus: 'RUNNING', costPerHr: 0.5 };
      out.starting = await badge({ ok: true, pod, state: 'starting', state_note: 'Booting, not ready yet' });
      out.running = await badge({ ok: true, pod, state: 'running', state_note: '' });
      out.stopped_pod = await badge({ ok: true, pod: { ...pod, desiredStatus: 'EXITED' }, state: 'stopped', state_note: '' });
      out.old_backend = await badge({ ok: true, pod: { ...pod, desiredStatus: 'EXITED' } });
      return out;
    });
    assert.equal(pill(r.done), 'ok:DONE');
    assert.equal(pill(r.stopped), 'warn:STOPPED', 'a stopped reply shows STOPPED');
    assert.equal(pill(r.failed), 'err:FAILED', 'a failed reply shows FAILED');
    assert.equal(r.saved, 'STOPPED', 'a saved stopped reply keeps STOPPED');
    assert.equal(r.starting[0], 'STARTING', 'a booting pod does not read RUNNING');
    assert.match(r.starting[2], /Booting, not ready yet/);
    assert.equal(r.running[0], 'RUNNING');
    assert.equal(r.stopped_pod[0], 'STOPPED');
    assert.equal(r.old_backend[0], 'STOPPED', 'without a state field the old mapping still works');
    assert.deepEqual(page.errors, [], 'no page errors');
    console.log('ok');
  } finally {
    await h.stop();
  }
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
