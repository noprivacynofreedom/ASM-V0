// The working folder is saved per chat, applies only to that chat, and the control shows the folder of the chat in use
// (item 6, test round 2026-12-02). Runs the real page against the real server.py with a fake model. Run by
// test_workspace_per_chat.py. Prints "ok" or exits 1.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { start } = require('./atlas_page_harness.cjs');

(async () => {
  const h = await start();
  if (!h) { console.log('skip: no Playwright browser'); process.exit(77); }
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-ws-'));
  const dirA = path.join(root, 'project-alpha'), dirB = path.join(root, 'project-beta');
  fs.mkdirSync(dirA); fs.mkdirSync(dirB);
  try {
    const posts = [];
    const page = await h.newPage({ width: 1400, height: 900 }, async (p) => {
      p.on('request', (req) => { if (req.method() === 'POST' && req.url().endsWith('/api/workspace')) posts.push(JSON.parse(req.postData() || '{}').path); });
    });
    const ids = await page.evaluate(() => {
      const a = newChat(), b = newChat();
      return { a: a.id, b: b.id };
    });
    const label = () => page.evaluate(() => ({ text: $('#wsBtn').textContent.trim(), title: $('#wsBtn').title, path: $('#wsPath').value }));
    const openChat = (id) => page.evaluate((i) => { openChatRow(S.chats.find((c) => c.id === i)); }, id);
    const setFolder = async (dir) => {
      await page.click('#wsBtn'); await page.waitForFunction(() => $('#wsInfo').textContent !== 'Loading…'); await page.fill('#wsPath', dir); await page.click('#wsSet');
      await page.waitForFunction((d) => /Saved for this chat only/.test($('#wsInfo').textContent), dir);
      await page.evaluate(() => $('#wsDlg').close());
    };

    // A new chat has no folder
    await openChat(ids.a);
    assert.equal((await label()).text, 'Workspace', 'a new chat shows no folder');

    // Chat A gets a folder: saved on the chat, shown on its button
    await setFolder(dirA);
    const savedA = await page.evaluate((i) => S.chats.find((c) => c.id === i).workspace, ids.a);
    assert.ok(savedA.endsWith('project-alpha'), 'the folder is saved on chat A: ' + savedA);
    assert.match((await label()).text, /Workspace: project-alpha/, 'the button shows the folder of chat A');

    // Chat B is not touched: it has no override of its own, so its EDIT DIALOG shows no folder, but its BUTTON
    // shows the folder actually in use right now (A's), since B follows the shared folder live (2026-12-01,
    // CodeRabbit + the repo's own PR #122 learning: "workspace === undefined ... follows the shared workspace").
    await openChat(ids.b);
    assert.match((await label()).text, /Workspace: project-alpha/, "chat B's button shows the shared folder it is following");
    await page.click('#wsBtn'); await page.waitForFunction(() => $('#wsInfo').textContent !== 'Loading…');
    assert.equal((await label()).path, '', 'the dialog of chat B shows an empty folder');
    assert.match(await page.textContent('#wsInfo'), /no working folder/);
    await page.evaluate(() => $('#wsDlg').close());
    assert.equal(await page.evaluate((i) => S.chats.find((c) => c.id === i).workspace, ids.b), undefined, 'chat B stays without a folder (no override: it follows the shared folder live)');

    // Chat B gets its own folder: chat A keeps its own
    await setFolder(dirB);
    await openChat(ids.a);
    assert.match((await label()).text, /Workspace: project-alpha/, 'chat A still shows its own folder');
    await page.click('#wsBtn'); await page.waitForFunction(() => $('#wsInfo').textContent !== 'Loading…');
    assert.ok((await label()).path.endsWith('project-alpha'), 'the dialog of chat A shows its own folder');
    await page.evaluate(() => $('#wsDlg').close());

    // Sending in a chat points the server at that chat's folder first (the server was last set for B)
    posts.length = 0;
    await openChat(ids.b);
    await page.evaluate(() => send('hello from B'));
    assert.deepEqual(posts, [], "the server already works in the folder of B: nothing is set again");
    await openChat(ids.a);
    await page.evaluate(() => send('hello from A'));
    assert.ok(posts.length === 1 && posts[0].endsWith('project-alpha'), 'sending in A sets the server folder to A: ' + JSON.stringify(posts));
    posts.length = 0;
    await openChat(ids.b);
    await page.evaluate(() => send('again from B'));
    assert.ok(posts.length === 1 && posts[0].endsWith('project-beta'), 'sending in B sets the server folder back to B: ' + JSON.stringify(posts));
    await openChat(ids.a);
    await page.evaluate(() => send('and A'));
    const server = await (await fetch(`${h.base}/api/workspace`)).json();
    assert.ok(server.setting.endsWith('project-alpha'), 'the server works in the folder of the chat that sent last');

    // A chat saved before this change takes the folder it was using. wsAdoptLegacy() already ran once at page
    // load (it is gated to run only once ever), so clear that flag to simulate the install that still needs it.
    const legacy = await page.evaluate(async () => {
      const old = { id: 'legacy1', botId: S.bot, title: 'Old chat', messages: [] };
      S.chats.push(old); S.wsLegacyAdopted = false; await wsAdoptLegacy();
      return { legacy: old.workspace, adopted: S.wsLegacyAdopted };
    });
    assert.ok(legacy.legacy.endsWith('project-alpha'), 'an old chat adopts the folder in use');
    assert.equal(legacy.adopted, true, 'the migration is marked done so it never re-stamps chats on a later startup');

    // A chat made after the migration ran does not get stamped onto whatever folder happens to be active
    const fresh = await page.evaluate(() => newChat().workspace);
    assert.equal(fresh, undefined, 'a new chat has no override (follows the shared folder, not stamped onto it)');

    // A reload after the migration already ran once: wsServer starts unknown again (a fresh page load), but
    // the button must still show the shared folder for a chat that follows it, even though S.wsLegacyAdopted
    // is already true and the migration itself does not run again (2026-12-01, CodeRabbit).
    const reload = await page.evaluate(async () => {
      wsServer = null;
      const c = chat();
      await wsAdoptLegacy();
      return { workspace: c.workspace, adopted: S.wsLegacyAdopted, text: $('#wsBtn').textContent.trim() };
    });
    assert.equal(reload.workspace, undefined, 'the chat following the shared folder still has no override of its own');
    assert.equal(reload.adopted, true, 'the migration itself does not re-run on a later reload');
    assert.match(reload.text, /Workspace: project-alpha/, "the button shows the shared folder after a reload, even though migration already ran");
    assert.deepEqual(page.errors, [], 'no page errors');
    console.log('ok');
  } finally {
    await h.stop();
    try { fs.rmSync(root, { recursive: true, force: true }); } catch (e) { /* busy */ }
  }
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
