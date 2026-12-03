// Quality board (items 7, 8, 9, test round 2026-12-02): no scrollbars and no jumpy redraws, a Stop button on the
// benchmark, and a leaderboard that opens without starting a benchmark. Real index.html in headless Chromium with a
// mocked /api/kanban. Run by test_quality_board_ui.py. Prints "ok" or exits 1.
const assert = require('node:assert/strict');
const { start } = require('./atlas_page_harness.cjs');

(async () => {
  const h = await start();
  if (!h) { console.log('skip: no Playwright browser'); process.exit(77); }
  try {
    const cards = Array.from({ length: 30 }, (_, i) => ({ id: 'c' + i, title: 'Tile ' + i, column: i < 25 ? 'verified' : 'queued', completion_degree: 50, health_delta_pct: 1,
      peer_review: {}, verification_status: { overall: 'pass' } }));
    let kanban = { ok: true, cards, leaderboard: [{ model: 'coder', machine: 'This PC', avg_tokens_per_sec: 40, avg_ttft_ms: 300, avg_quality_score: 80, samples: 3 }], health: {}, git_hook_snippet: '' };
    let benchHang = null;
    const page = await h.newPage({ width: 1300, height: 800 }, async (p) => {
      await p.route('**/api/kanban', (r) => r.fulfill({ contentType: 'application/json', body: JSON.stringify(kanban) }));
      await p.route('**/api/kanban/benchmark', (r) => { benchHang = r; /* never answered: the run hangs until Stop */ });
    });
    await page.evaluate(() => { showPage('quality'); return loadQualityBoard(); });
    await page.waitForSelector('#qbColumns .qb-tile');

    // 9. the leaderboard opens by itself, without the benchmark strip
    assert.equal(await page.evaluate(() => $('#qbBenchStrip').hidden), true, 'the benchmark strip is closed');
    await page.click('#qbLeaderboardBtn');
    assert.equal(await page.evaluate(() => !$('#qbLeaderboardPanel').hidden && /MODEL SPEED-VS-QUALITY LEADERBOARD/.test($('#qbLeaderboardPanel').textContent) && !!$('#qbLeaderboardPanel table')), true,
      'the leaderboard shows with its table');
    assert.equal(await page.evaluate(() => $('#qbBenchStrip').hidden), true, 'it did not need the benchmark');
    await page.click('#qbLeaderboardBtn');
    assert.equal(await page.evaluate(() => $('#qbLeaderboardPanel').hidden), true, 'the button closes it again');

    // 7. no scrollbars, but the columns still scroll; a refresh keeps the place and does not redraw unchanged tiles
    const bars = await page.evaluate(() => ['#qbColumns', '#qbColumns .qb-col-body', '#qbBenchStrip'].map((s) => getComputedStyle($(s)).scrollbarWidth));
    assert.deepEqual(bars, ['none', 'none', 'none'], 'no scrollbars are drawn');
    const res = await page.evaluate(async () => {
      const body = document.querySelector('.qb-col[data-col="verified"] .qb-col-body');
      body.scrollTop = 300; const before = body.scrollTop; const tile = body.firstElementChild;
      await loadQualityBoard();  // same data
      const sameNode = document.querySelector('.qb-col[data-col="verified"] .qb-col-body').firstElementChild === tile;
      return { before, sameNode, canScroll: body.scrollHeight > body.clientHeight, pageScrolls: document.scrollingElement.scrollHeight > document.scrollingElement.clientHeight };
    });
    assert.ok(res.canScroll && res.before > 0, 'the column still scrolls');
    assert.ok(res.sameNode, 'an unchanged board is not redrawn');
    assert.equal(res.pageScrolls, false, 'the page does not scroll');
    kanban = { ...kanban, cards: [...cards, { id: 'new1', title: 'New tile', column: 'queued', peer_review: {}, verification_status: {} }] };
    const after = await page.evaluate(async () => {
      await loadQualityBoard(); return document.querySelector('.qb-col[data-col="verified"] .qb-col-body').scrollTop;
    });
    assert.equal(after, res.before, 'a changed board keeps the column where the reader had it');

    // 8. Stop on the benchmark
    await page.click('#qbToggleBenchBtn');
    assert.equal(await page.evaluate(() => $('#qbStopBench').hidden), true, 'no Stop before a run');
    await page.click('#qbRunBenchNow');
    await page.waitForFunction(() => !$('#qbStopBench').hidden);
    assert.equal(await page.evaluate(() => $('#qbRunBenchNow').disabled), true);
    await page.click('#qbStopBench');
    await page.waitForFunction(() => /Stopped/.test($('#qbBenchStatus').textContent));
    assert.equal(await page.evaluate(() => $('#qbStopBench').hidden && !$('#qbRunBenchNow').disabled), true, 'Stop ends the wait and frees Run');
    assert.deepEqual(page.errors, [], 'no page errors');
    console.log('ok');
  } finally {
    await h.stop();
  }
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
