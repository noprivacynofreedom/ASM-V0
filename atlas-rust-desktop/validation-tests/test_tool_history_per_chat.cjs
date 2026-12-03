// Each chat has its own tool history that can be shown or hidden (item 10) and the Live control says what it does
// (item 11); the model picker names "auto" (item 12). Real index.html in headless Chromium.
// Run by test_tool_history_per_chat.py. Prints "ok" or exits 1.
const assert = require('node:assert/strict');
const { start } = require('./atlas_page_harness.cjs');

(async () => {
  const h = await start();
  if (!h) { console.log('skip: no Playwright browser'); process.exit(77); }
  try {
    const page = await h.newPage({ width: 1300, height: 800 });
    const r = await page.evaluate(() => {
      const a = newChat(), b = newChat();
      a.messages.push({ role: 'user', content: 'list files' },
        { role: 'assistant', content: 'done', at: Date.now(), toolEvents: [
          { server: 'commander', tool: 'list_workspace_files', status: 'VERIFIED', args_preview: 'path=.', result_preview: '3 files' },
          { server: 'commander', tool: 'web_search', status: 'FAILED', args_preview: 'q=x', error: 'offline' }] });
      b.messages.push({ role: 'user', content: 'hi' }, { role: 'assistant', content: 'hello', at: Date.now() });
      const out = {};
      const open = (c) => openChatRow(c);
      const shown = () => ({ hidden: $('#toolHistory').hidden, state: $('#toolHistState').textContent, rows: $('#toolHistory').querySelectorAll('.th-row').length, text: $('#toolHistory').textContent });
      open(a); out.aStart = shown();
      $('#toolHistBtn').click(); out.aOpen = shown();
      open(b); out.bAfter = shown();
      $('#toolHistBtn').click(); out.bOpen = shown();
      open(a); out.aBack = shown();
      $('#toolHistBtn').click(); out.aClosed = shown();
      out.liveLabel = $('#liveHarnessBtn').textContent.trim();
      out.liveTitle = $('#liveHarnessBtn').title;
      out.autoLabel = label('auto');
      out.scrolls = document.scrollingElement.scrollHeight > document.scrollingElement.clientHeight;
      return out;
    });
    assert.equal(r.aStart.hidden, true, 'hidden by default');
    assert.equal(r.aOpen.hidden, false); assert.equal(r.aOpen.rows, 2, 'chat A lists its two tool runs');
    assert.match(r.aOpen.text, /list_workspace_files/); assert.match(r.aOpen.text, /offline/);
    assert.equal(r.bAfter.hidden, true, 'chat B is not affected by chat A being open');
    assert.equal(r.bOpen.rows, 0); assert.match(r.bOpen.text, /No tool has run in this chat/);
    assert.equal(r.aBack.hidden, false, 'chat A remembers it was open');
    assert.equal(r.aClosed.hidden, true, 'it can be hidden again');
    assert.match(r.liveLabel, /^Live panel: (on|off)$/);
    assert.match(r.liveTitle, /still show in the chat/);
    assert.match(r.autoLabel, /Atlas picks the model/);
    assert.equal(r.scrolls, false, 'the page does not scroll');
    assert.deepEqual(page.errors, [], 'no page errors');
    console.log('ok');
  } finally {
    await h.stop();
  }
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
