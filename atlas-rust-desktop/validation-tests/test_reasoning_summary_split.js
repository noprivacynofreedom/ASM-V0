// Regression tests for splitReasoningSummary / splitThink / md() in src-tauri/resources/atlas/index.html.
// Covers the bug where [[ATLAS_REASONING_SUMMARY]] emitted before the answer (or streamed partially)
// deleted the entire post-marker reply and left raw "[[ATLAS_REASONING_SUMMARY" stuck in the DOM.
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

const code = sliceBetween('function esc(s){', '/* ---------- render ---------- */');
const ctx = { console };
vm.createContext(ctx);
vm.runInContext(
  code + '\nthis.api = { splitReasoningSummary, md };',
  ctx,
);
const { splitReasoningSummary, md } = ctx.api;
assert.equal(typeof splitReasoningSummary, 'function', 'splitReasoningSummary helper must be defined in index.html');

// 1. Exact reproduction of the user bug: summary block emitted BEFORE the answer.
// Previously `a = a.slice(0, start)` threw away the entire answer after [[/ATLAS_REASONING_SUMMARY]].
{
  const raw = [
    '[[ATLAS_REASONING_SUMMARY]]',
    '- Goal: Explain how CPUs/GPUs interface with AI and address efficiency concerns',
    '- Approach: Break down hardware-AI interaction, discuss neural network optimization, and clarify model weight editing limitations',
    '- Checks / evidence: No tool calls needed (pure technical explanation)',
    '[[/ATLAS_REASONING_SUMMARY]]',
    '',
    'CPUs and GPUs run neural networks by turning activations and weights into matrix multiplications.',
    '',
    'Neuromorphic chips fire asynchronous spikes instead of clocked tensor tiles.',
  ].join('\n');

  const [thinking, answer] = splitReasoningSummary(raw, { final: true });
  assert.match(thinking, /Goal: Explain how CPUs\/GPUs interface with AI/);
  assert.match(thinking, /Checks \/ evidence: No tool calls needed/);
  assert.match(answer, /CPUs and GPUs run neural networks/);
  assert.match(answer, /Neuromorphic chips fire asynchronous spikes/);
  assert.doesNotMatch(answer, /ATLAS_REASONING_SUMMARY/);
}

// 2. Exact streaming-chunk reproduction: partial opening tag "[[ATLAS_REASONING_SUMMARY" arrives first.
// Must be held back while streaming so raw tag text never flashes or sticks in .body.
{
  const [t1, a1] = splitReasoningSummary('[[ATLAS_REASONING_SUMMARY', { final: false });
  assert.equal(t1, '');
  assert.equal(a1, '', 'partial opening marker must not leak into live answer body');

  const [t2, a2] = splitReasoningSummary('[[ATLAS_REASONING_SUMMARY]]\n- Goal: Test', { final: false });
  assert.equal(t2, '- Goal: Test');
  assert.equal(a2, '');

  const [t3, a3] = splitReasoningSummary('Answer so far [[/ATLAS_REASONING', { final: false });
  assert.equal(t3, '');
  assert.equal(a3, 'Answer so far');
}

// 3. Aborted duplicate opening tag before a real closed block (leaked "[[ATLAS_REASONING_SUMMARY" above summary).
{
  const raw = [
    '[[ATLAS_REASONING_SUMMARY',
    '[[ATLAS_REASONING_SUMMARY]]',
    '- Goal: Answer question',
    '- Approach: Direct explanation',
    '- Checks / evidence: None needed',
    '[[/ATLAS_REASONING_SUMMARY]]',
    '',
    'Actual answer body that must survive intact.',
  ].join('\n');

  const [thinking, answer] = splitReasoningSummary(raw, { final: true });
  assert.match(thinking, /Goal: Answer question/);
  assert.equal(answer, 'Actual answer body that must survive intact.');
  assert.doesNotMatch(answer, /ATLAS_REASONING_SUMMARY/);
}

// 4. Standard summary at the END of the answer still works and preserves everything before it.
{
  const raw = [
    'Here is the complete explanation.',
    '',
    'Second paragraph.',
    '',
    '[[ATLAS_REASONING_SUMMARY]]',
    '- Goal: Explain X',
    '- Approach: Concise two-part answer',
    '- Checks / evidence: Verified locally',
    '[[/ATLAS_REASONING_SUMMARY]]',
  ].join('\n');

  const [thinking, answer] = splitReasoningSummary(raw, { final: true });
  assert.match(thinking, /Goal: Explain X/);
  assert.equal(answer, 'Here is the complete explanation.\n\nSecond paragraph.');
}

// 5. Backtick-wrapped or bold-wrapped markers (from models echoing prompt formatting).
{
  const raw = [
    'Main reply text.',
    '',
    '`[[ATLAS_REASONING_SUMMARY]]`',
    '- Goal: Check formatting',
    '`[[/ATLAS_REASONING_SUMMARY]]`',
  ].join('\n');

  const [thinking, answer] = splitReasoningSummary(raw, { final: true });
  assert.equal(thinking, '- Goal: Check formatting');
  assert.equal(answer, 'Main reply text.');

  const boldRaw = [
    '**[[ATLAS_REASONING_SUMMARY]]**',
    '- **Goal**: Bold test',
    '**[[/ATLAS_REASONING_SUMMARY]]**',
    '',
    'Reply after bold summary.',
  ].join('\n');
  const [bt, ba] = splitReasoningSummary(boldRaw, { final: true });
  assert.equal(bt, '- **Goal**: Bold test');
  assert.equal(ba, 'Reply after bold summary.');
}

// 6. Unclosed summary block at the start when the model forgets [[/ATLAS_REASONING_SUMMARY]].
{
  const raw = [
    '[[ATLAS_REASONING_SUMMARY]]',
    '- Goal: Explain neuromorphic chips',
    '- Approach: Compare matrix units to spiking networks',
    '- Checks / evidence: Pure explanation',
    '',
    'Spiking neural networks communicate via sparse timed pulses rather than dense matrix sweeps.',
    '',
    '- They reduce idle power dramatically.',
  ].join('\n');

  const [thinking, answer] = splitReasoningSummary(raw, { final: true });
  assert.match(thinking, /Goal: Explain neuromorphic chips/);
  assert.match(thinking, /Checks \/ evidence: Pure explanation/);
  assert.match(answer, /Spiking neural networks communicate/);
  assert.match(answer, /reduce idle power dramatically/);
}

// 7. Summary in the middle of a response preserves BOTH prefix and suffix text.
{
  const raw = 'Intro paragraph.\n\n[[ATLAS_REASONING_SUMMARY]]\n- Goal: Middle block\n[[/ATLAS_REASONING_SUMMARY]]\n\nConclusion paragraph.';
  const [thinking, answer] = splitReasoningSummary(raw, { final: true });
  assert.equal(thinking, '- Goal: Middle block');
  assert.equal(answer, 'Intro paragraph.\n\nConclusion paragraph.');
}

// 8. Inline <think> text is the model's real reasoning: it goes to the Reasoning view (first value)
//    and never into the answer (second value). Normal [[wiki-links]] stay untouched,
//    and md() strips any legacy leaked [[ATLAS_REASONING_SUMMARY markers in saved history.
{
  const [t, a] = splitReasoningSummary('<think>secret scratchpad</think>\nSee [[Architecture]] for details.', { final: true });
  assert.equal(t, 'secret scratchpad');
  assert.equal(a, 'See [[Architecture]] for details.');

  // Still streaming (no closing tag yet): the reasoning shows live and the answer stays empty.
  const [liveT, liveA] = splitReasoningSummary('<think>step one, step tw', { final: false });
  assert.equal(liveT, 'step one, step tw');
  assert.equal(liveA, '');

  const legacyHtml = md('[[ATLAS_REASONING_SUMMARY\n\nRecovered text');
  assert.doesNotMatch(legacyHtml, /ATLAS_REASONING_SUMMARY/);
  assert.match(legacyHtml, /Recovered text/);
}

console.log('PASS: all splitReasoningSummary regression assertions passed');
