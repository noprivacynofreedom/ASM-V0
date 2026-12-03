// Chat WORK block: ordered reasoning + tool rows of one reply.
// Runs the real tracker and renderer functions from src-tauri/resources/atlas/index.html.
import fs from 'node:fs';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const html = fs.readFileSync(path.join(here, '..', 'src-tauri', 'resources', 'atlas', 'index.html'), 'utf8');

function sliceBetween(from, to) {
  const a = html.indexOf(from);
  const b = html.indexOf(to, a);
  assert.ok(a >= 0 && b > a, `Expected slice from ${JSON.stringify(from)} to ${JSON.stringify(to)}`);
  return html.slice(a, b);
}

const ctx = { console, performance };
vm.createContext(ctx);
vm.runInContext(
  sliceBetween('function esc(s){', '/* ---------- render ---------- */')
    + '\nthis.api = { workTracker, ahWorkSummary, ahHumanToolTitle, renderActionHistoryHtml, WORK_TEXT_CAP, md };',
  ctx,
);
const { workTracker, ahWorkSummary, ahHumanToolTitle, renderActionHistoryHtml, WORK_TEXT_CAP, md } = ctx.api;

const docsTool = {
  tool: 'list_docs', server: 'docs', status: 'COMPLETED', round: 1, duration_ms: 4,
  args_preview: '{}', result_preview: 'configuration.md', error: null, trace_id: 'call_docs_1',
  title: 'List llama-swap documentation',
};
const cfgTool = {
  tool: 'get_config', server: 'config', status: 'COMPLETED', round: 1, duration_ms: 17,
  args_preview: '{"section": "models"}', result_preview: 'models: assist', error: null, trace_id: 'call_cfg_1',
};

// 1. The tracker keeps reasoning and tool calls in the order they arrived.
const work = workTracker();
work.reason('Plan: ');
work.reason('list the docs.');
work.tools([docsTool]);
work.tools([docsTool]);            // the same list again (status update) adds no step
work.tools([docsTool, cfgTool]);
work.reason('Now compare.');
const saved = work.saved();
assert.deepEqual(JSON.parse(JSON.stringify(saved.map(x => x.k === 'r' ? ['r', x.n, x.text] : ['t', x.i]))), [
  ['r', 2, 'Plan: list the docs.'],
  ['t', 0],
  ['t', 1],
  ['r', 1, 'Now compare.'],
]);
assert.ok(saved.every(x => x.k !== 'r' || (Number.isFinite(x.ms) && x.ms >= 0)), 'each reasoning block has a duration');
assert.ok(!saved.some(x => 'live' in x || 't0' in x), 'saved steps carry no live-only fields');

// 2. A long reasoning block is cut for display and says so.
const long = workTracker();
long.reason('x'.repeat(WORK_TEXT_CAP + 500));
const longSaved = long.saved();
assert.equal(longSaved[0].text.length, WORK_TEXT_CAP);
assert.equal(longSaved[0].cut, true);

// 3. The settled card: title, summary line, row order, plain title + raw tool id + argument preview.
const card = renderActionHistoryHtml({
  model: 'assist', elapsedSeconds: 64.12, thinking: '', toolEvents: [docsTool, cfgTool], sources: [], live: false,
  workSteps: [
    { k: 'r', ms: 9800, n: 120, text: 'Read <b>docs</b> first' },
    { k: 't', i: 0 },
    { k: 't', i: 1 },
    { k: 'r', ms: 54100, n: 733, text: 'Compare' },
  ],
});
assert.match(card, /class="ah-title">WORK<\/span>/);
assert.match(card, /class="ah-sub">~853 reasoning tokens · 64\.1s · 2 tool calls<\/span>/);
assert.match(card, /class="ah-pill ok">DONE<\/span>/);
const order = ['>TRUE REASONING<', 'List llama-swap documentation', 'Get config', '~733 tokens'].map(s => card.indexOf(s));
assert.ok(order.every(i => i >= 0), `rows missing: ${order}`);
assert.deepEqual([...order].sort((a, b) => a - b), order, 'rows keep the order reasoning -> tool -> tool -> reasoning');
assert.match(card, /<span class="ah-dur">9\.8s<\/span>/);
assert.match(card, /<span class="ah-dur">54\.1s<\/span>/);
assert.match(card, /<span class="ah-target" title="docs__list_docs">docs__list_docs<\/span>/);
assert.match(card, /<span class="ah-target" title="config__get_config">config__get_config<\/span>/);
assert.match(card, /<span class="ah-step-text">\{&quot;section&quot;: &quot;models&quot;\}<\/span>/);
assert.match(card, /<span class="ah-dur">4ms<\/span>/);
assert.match(card, /<div class="ah-step-label">Arguments<\/div>/);
assert.match(card, /<div class="ah-step-label">Result<\/div>/);
assert.match(card, /<div class="ah-indent reason">Read &lt;b&gt;docs&lt;\/b&gt; first<\/div>/, 'reasoning text is escaped');
assert.doesNotMatch(card, /<b>docs<\/b>/);

// 4. A tool without a server title gets a readable one from its id.
assert.equal(ahHumanToolTitle('read_workspace_file'), 'Read workspace file');
assert.equal(ahHumanToolTitle(''), 'Tool');

// 5. A chat saved before the work block (no workSteps) still shows its tool rows.
const oldCard = renderActionHistoryHtml({ model: 'assist', elapsedSeconds: 3, toolEvents: [cfgTool], live: false });
assert.match(oldCard, /Get config/);
assert.match(oldCard, /class="ah-sub">3\.0s · 1 tool call<\/span>/);

// 6. A reply with reasoning only still gets a card. A reply with nothing gets none.
assert.match(renderActionHistoryHtml({ live: false, workSteps: [{ k: 'r', ms: 1200, n: 9, text: 'think' }] }), /~9 reasoning tokens/);
assert.equal(renderActionHistoryHtml({ live: false, workSteps: [], toolEvents: [] }), '');

// 7. Swarm rows carry a ready label: no server__tool id is made up for them.
const swarm = renderActionHistoryHtml({
  toolEvents: [{ tool: '10x: CTO', server: 'swarm', status: 'COMPLETED', args_preview: '', error: null, trace_id: 'sw1' }],
  title: 'Swarm action history', live: false,
});
assert.match(swarm, /<span class="ah-action ah-ttl">10x: CTO<\/span>/);
assert.doesNotMatch(swarm, /swarm__10x/);
assert.match(swarm, /1 step</);

assert.equal(ahWorkSummary({ steps: [], toolCount: 0, seconds: null }), '');

// 8. The answer keeps its structure: headings, numbered lists with their numbers, bullets, rules, inline code.
const answer = md([
  '# What you are not using', '', '## Routing', '', '1. **Profiles** with `profiles:`', '2. Hooks', '',
  'Some text.', '', '3. Filters', '', '- a bullet', '* another', '', '---', '', '###### Small print',
].join('\n'));
assert.match(answer, /<h3 class="md-h">What you are not using<\/h3>/);
assert.match(answer, /<h4 class="md-h">Routing<\/h4>/);
assert.match(answer, /<ol start="1"><li><strong>Profiles<\/strong> with <code>profiles:<\/code><\/li><li>Hooks<\/li><\/ol>/);
assert.match(answer, /<p>Some text\.<\/p><ol start="3"><li>Filters<\/li><\/ol>/, 'a split numbered list keeps its number');
assert.match(answer, /<ul><li>a bullet<\/li><li>another<\/li><\/ul>/);
assert.match(answer, /<hr class="md-hr">/);
assert.match(answer, /<h6 class="md-h">Small print<\/h6>/);
assert.doesNotMatch(md('#hashtag is not a heading'), /md-h/);
assert.match(md('1. one\n- two'), /<ol start="1"><li>one<\/li><\/ol><ul><li>two<\/li><\/ul>/, 'list kind change closes the list');

console.log('chat work block: ok');
