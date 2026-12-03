// A wheel turn over a reasoning or step box must move the chat while a reply is written (item 2, test round 2026-12-02:
// the chat seemed stuck while scrolling because the self-scrolling box took the wheel). After the reply the box scrolls
// on its own again. Runs the real index.html in headless Chromium. Run by test_log_wheel_during_reply.py.
const assert = require('node:assert/strict');
const { start } = require('./atlas_page_harness.cjs');

(async () => {
  const h = await start();
  if (!h) { console.log('skip: no Playwright browser'); process.exit(77); }
  try {
    const page = await h.newPage({ width: 1300, height: 800 });
    await page.evaluate(() => {
      const c = chat() || newChat();
      for (let i = 0; i < 40; i++) c.messages.push({ role: i % 2 ? 'assistant' : 'user', content: 'line '.repeat(40) + i });
      renderLog();
      const box = document.createElement('div');
      box.className = 'msg assistant';
      box.innerHTML = '<div class="ah-indent reason" id="rbox">' + 'reasoning line<br>'.repeat(120) + '</div>';
      $('#log').appendChild(box);
      $('#log').scrollTop = 1e9;
    });
    const spot = async () => page.evaluate(() => {
      const r = document.querySelector('#rbox'); r.scrollIntoView({ block: 'center' });
      const b = r.getBoundingClientRect(); return { x: b.left + b.width / 2, y: b.top + Math.min(b.height / 2, 120) };
    });
    const read = () => page.evaluate(() => ({ log: $('#log').scrollTop, box: document.querySelector('#rbox').scrollTop }));

    // While a reply is written the wheel moves the chat, not the box
    await page.evaluate(() => { ctrl = new AbortController(); document.querySelector('#rbox').scrollTop = 300; });
    let p = await spot(); await page.mouse.move(p.x, p.y);
    const a = await read(); await page.mouse.wheel(0, -300); await page.waitForTimeout(150); const b = await read();
    assert.ok(b.log < a.log - 100, `the chat moves with the wheel over a box during a reply (${a.log} -> ${b.log})`);
    assert.equal(b.box, a.box, 'the box stays where it is during a reply');

    // After the reply the box takes the wheel as before
    await page.evaluate(() => { ctrl = null; document.querySelector('#rbox').scrollTop = 300; });
    p = await spot(); await page.mouse.move(p.x, p.y);
    const c = await read(); await page.mouse.wheel(0, -100); await page.waitForTimeout(150); const d = await read();
    assert.ok(d.box < c.box, `the box scrolls itself after the reply (${c.box} -> ${d.box})`);
    assert.deepEqual(page.errors, [], 'no page errors');
    console.log('ok');
  } finally {
    await h.stop();
  }
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
