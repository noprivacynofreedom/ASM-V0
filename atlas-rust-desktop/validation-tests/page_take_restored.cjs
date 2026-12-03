// Runs the chat page's own takeRestored(): what the page does when a save answers with a reply it never had.
const fs = require('fs');
const path = require('path');

const page = fs.readFileSync(path.join(__dirname, '..', 'src-tauri', 'resources', 'atlas', 'index.html'), 'utf8').replace(/\r\n/g, '\n');
const start = page.indexOf('function takeRestored(');
const end = page.indexOf('\nfunction save()', start);
if (start < 0 || end < 0) throw new Error('takeRestored() is not in index.html before save()');
const source = page.slice(start, end);

const prompt = () => ({ role: 'user', content: 'test', at: 1000 });
const reply = () => ({ role: 'assistant', content: 'README.md written.', at: 1500, serverRev: 1, detached: true });
const answer = () => ({ ok: true, serverRev: 1, restored: [{ chatId: 'c1', after: prompt(), message: reply() }] });

// scroll: where the reader is. Returns the page state and what it redrew.
function run(chat, reply_ = answer(), { open = 'c1', scrollTop = 900, serverRev } = {}) {
  const S = { chat: open, chats: [chat], serverRev };  // serverRev: the number the page holds
  const drawn = { list: 0, log: 0 };
  const log = { scrollTop, scrollHeight: 1000, clientHeight: 100 };
  new Function('S', '$', 'renderChats', 'renderLog', 'data', source + '\ntakeRestored(data);')(
    S, () => log, () => { drawn.list += 1; }, () => { drawn.log += 1; log.scrollTop = 0; }, reply_);
  return { S, drawn, log, text: S.chats[0].messages.map(m => m.content) };
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const both = ['test', 'README.md written.'];
const results = {};

let r = run({ id: 'c1', messages: [prompt()] });
results.adds_it_after_its_prompt = same(r.text, both);
results.keeps_the_new_number = r.S.serverRev === 1;
results.redraws_the_open_chat = r.drawn.log === 1 && r.drawn.list === 1;

r = run({ id: 'c1', messages: [prompt(), { role: 'user', content: 'next', at: 2000 }] });
results.stays_before_a_newer_message = same(r.text, ['test', 'README.md written.', 'next']);

r = run({ id: 'c1', messages: [prompt(), reply()] });
results.never_adds_it_twice = same(r.text, both);

// A save queued earlier can answer late, with a reply the page already got and the user then deleted.
r = run({ id: 'c1', messages: [prompt()] }, answer(), { serverRev: 1 });
results.does_not_bring_back_a_reply_deleted_before_a_late_answer = same(r.text, ['test']) && r.drawn.log === 0;

const newer = { role: 'assistant', content: 'second', at: 1600, serverRev: 2, detached: true };
const two = { ok: true, serverRev: 2, restored: [...answer().restored, { chatId: 'c1', after: prompt(), message: newer }] };
r = run({ id: 'c1', messages: [prompt()] }, two, { serverRev: 1 });
results.still_adds_a_newer_reply_from_that_answer = same(r.text, ['test', 'second']) && r.S.serverRev === 2;

// An export posts outside the save queue, so its answer can arrive after a newer one.
r = run({ id: 'c1', messages: [prompt()] }, answer(), { serverRev: 2 });
results.never_moves_the_number_back = r.S.serverRev === 2;

r = run({ id: 'c1', messages: [{ role: 'user', content: 'reworded', at: 3000 }] });
results.leaves_out_a_reply_whose_prompt_was_removed = same(r.text, ['reworded']);

r = run({ id: 'c1', messages: [prompt(), { role: 'user', content: 'next', at: 2000 }], compact: { upto: 2, summary: 's' } });
results.moves_the_compact_mark_with_its_message = r.S.chats[0].compact.upto === 3;

r = run({ id: 'c1', messages: [prompt()] }, answer(), { open: 'other' });
results.does_not_redraw_another_chat = same(r.text, both) && r.drawn.log === 0;

r = run({ id: 'c1', messages: [prompt()] }, answer(), { scrollTop: 200 });
results.keeps_the_place_of_a_reader_who_scrolled_up = r.log.scrollTop === 200;

r = run({ id: 'c1', messages: [prompt()] });
results.follows_the_newest_message_at_the_bottom = r.drawn.log === 1;

r = run({ id: 'c1', messages: [prompt()] }, { ok: true });
results.does_nothing_for_a_plain_answer = same(r.text, ['test']) && r.S.serverRev === undefined && r.drawn.list === 0;
r = run({ id: 'c1', messages: [prompt()] }, null);
results.does_nothing_for_no_answer = same(r.text, ['test']);

console.log(JSON.stringify(results));
