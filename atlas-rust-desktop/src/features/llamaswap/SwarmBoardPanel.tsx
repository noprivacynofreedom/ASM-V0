// Swarm Board tab of the native llama-swap page. Same data and same layout as the "Swarm Board" page that
// atlas_botlogs.js adds to llama-swap's own UI (Operations > llama-swap in the chat): one card per swarm run,
// a coloured tag per bot, a plain-language log per bot, and how long ago each line was written.
// The data comes from hw_proxy (:8091), which answers /__atlas/bot-logs.json for local pages.
import { useEffect, useMemo, useState } from 'react';
import { C, MONO } from './theme';

export const BOT_LOGS_URL = 'http://127.0.0.1:8091/__atlas/bot-logs.json?limit=60&lines=60';

type LogLine = { ts: number; level: string; message: string };
export type BoardChat = {
  conversation_id: string; bot: string; task: string; state: string; seconds: number; attempts: number; error: string; lines: LogLine[];
};
export type BoardRun = {
  run_id: string; goal: string; state: string; category: string; archived: boolean; started: number; lead: BoardChat | null; chats: BoardChat[];
};

const STATE: Record<string, { c: string; w: string; m: string }> = {
  queued: { c: '#60a5fa', w: 'Queued', m: '○' },
  running: { c: '#f59e0b', w: 'Running', m: '●' },
  stalled: { c: '#fb923c', w: 'Stalled', m: '!' },
  done: { c: '#22c55e', w: 'Done', m: '✓' },
  failed: { c: '#ef4444', w: 'Failed', m: '✕' },
  timeout: { c: '#e879f9', w: 'Timed out', m: '⧗' },
  cancelled: { c: '#9ca3af', w: 'Stopped', m: '■' },
};
const CATEGORY: Record<string, { c: string; w: string }> = {
  code: { c: '#2dd4bf', w: 'Code' }, research: { c: '#a78bfa', w: 'Research' }, writing: { c: '#f9a8d4', w: 'Writing' },
  data: { c: '#38bdf8', w: 'Data' }, design: { c: '#fcd34d', w: 'Design' }, other: { c: '#94a3b8', w: 'Other' },
};
type Filter = 'all' | 'live' | 'problems' | 'archive';

export function ago(ts: number, nowSec: number): string {
  const s = Math.max(0, Math.floor(nowSec - ts));
  return s < 60 ? `${s}s ago` : s < 3600 ? `${Math.floor(s / 60)}m ago` : s < 86400 ? `${Math.floor(s / 3600)}h ago` : `${Math.floor(s / 86400)}d ago`;
}
const clock = (ts: number) => new Date(ts * 1000).toLocaleTimeString();
export const when = (ts: number, nowSec: number) => `${ago(ts, nowSec)} · ${clock(ts)}`;
function dur(sec: number): string {
  const s = Math.round(sec || 0);
  return s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}
function matches(run: BoardRun, q: string): boolean {
  if (!q) return true;
  const hay = [run.goal, run.run_id, run.state, run.category, ...run.chats.map((c) => `${c.bot} ${c.task}`)].join(' ').toLowerCase();
  return hay.includes(q);
}

function useBotLogs(active: boolean) {
  const [runs, setRuns] = useState<BoardRun[] | null>(null);
  const [error, setError] = useState('');
  const [tick, setTick] = useState(0);
  useEffect(() => {
    if (!active) return;
    let alive = true;
    const load = async () => {
      try {
        const res = await fetch(BOT_LOGS_URL, { cache: 'no-store' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (!alive) return;
        setRuns(Array.isArray(data.runs) ? data.runs : []);
        setError('');
      } catch (e) {
        if (alive) setError(`Could not read bot logs from Atlas: ${(e as Error).message}`);
      }
    };
    void load();
    const timer = window.setInterval(() => { if (!document.hidden) void load(); }, 3000);
    return () => { alive = false; window.clearInterval(timer); };
  }, [active, tick]);
  return { runs, error, refresh: () => setTick((t) => t + 1) };
}

/** Seconds since 1970, moved on every second so each "how long ago" stays true between polls. */
function useNowSec(): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const t = window.setInterval(() => { if (!document.hidden) setNow(Date.now() / 1000); }, 1000);
    return () => window.clearInterval(t);
  }, []);
  return now;
}

const btn = (pressed = false) => ({
  background: pressed ? '#2a1a3d' : 'transparent', border: `1px solid ${pressed ? C.accent : C.lineStrong}`, color: C.text,
  font: `11px ${MONO}`, padding: '4px 10px', cursor: 'pointer',
}) as const;

function Tag({ chat, lead, open, onToggle }: { chat: BoardChat; lead?: boolean; open: boolean; onToggle: () => void }) {
  const s = STATE[chat.state] || STATE.queued;
  return (
    <button type="button" onClick={onToggle} aria-expanded={open} title={chat.task || chat.bot}
      style={{ display: 'inline-flex', gap: 6, alignItems: 'center', flexWrap: 'wrap', textAlign: 'left', cursor: 'pointer', color: s.c, background: `${s.c}1f`,
        border: `1px solid ${s.c}`, borderRadius: lead ? 4 : 999, padding: '2px 10px', font: `600 11px ${MONO}`, textTransform: lead ? 'uppercase' : 'none', maxWidth: '100%' }}>
      <span aria-hidden="true">{s.m}</span>
      {lead ? 'Swarm Lead' : chat.bot.replace(/^10x:\s*/i, '')} · {s.w}
      <span style={{ fontWeight: 400 }}>{dur(chat.seconds)}</span>
    </button>
  );
}

function LogBlock({ chat, nowSec }: { chat: BoardChat; nowSec: number }) {
  return (
    <div aria-label={`${chat.bot} log`} style={{ marginTop: 10, borderTop: `1px solid ${C.line}`, paddingTop: 8, display: 'flex', flexDirection: 'column', gap: 4 }}>
      <div style={{ color: C.muted, font: `11px ${MONO}`, overflowWrap: 'anywhere' }}>{chat.bot} · {chat.task} · attempts {chat.attempts}</div>
      {chat.lines.length === 0 && <div style={{ color: C.muted, font: `11px ${MONO}` }}>No log lines yet.</div>}
      {chat.lines.map((l, i) => (
        <div key={`${l.ts}-${i}`} style={{ font: `12px/1.5 ${MONO}`, color: l.level === 'error' ? '#f87171' : C.dim, overflowWrap: 'anywhere' }}>
          <time dateTime={new Date(l.ts * 1000).toISOString()} style={{ fontWeight: 600, marginRight: 6, color: C.text }}>{when(l.ts, nowSec)}</time>
          {l.level === 'error' ? '(problem) ' : ''}{l.message}
        </div>
      ))}
    </div>
  );
}

function RunCard({ run, nowSec, openKeys, toggle, onOpenChat }: {
  run: BoardRun; nowSec: number; openKeys: Record<string, boolean>; toggle: (key: string) => void; onOpenChat: (conversationId: string, runId: string) => void;
}) {
  const s = STATE[run.state] || STATE.queued;
  const cat = CATEGORY[run.category] || CATEGORY.other;
  const color = run.archived ? cat.c : s.c;
  const key = `run:${run.run_id}`;
  const everyChat = run.chats.concat(run.lead ? [run.lead] : []);
  const done = run.chats.filter((c) => c.state === 'done').length;
  const errs = everyChat.filter((c) => c.error);
  const showAll = !!openKeys[key];
  const opened = everyChat.filter((c) => openKeys[`chat:${c.conversation_id}`]);
  const openChatId = run.lead ? run.lead.conversation_id : run.chats[0]?.conversation_id || '';
  return (
    <article aria-label={`Swarm run ${run.goal || run.run_id}`}
      style={{ border: `1px solid ${C.line}`, borderLeft: `4px solid ${color}`, background: C.deep, padding: 12, opacity: run.archived ? 0.85 : 1 }}>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
        {run.lead
          ? <Tag chat={run.lead} lead open={!!openKeys[`chat:${run.lead.conversation_id}`]} onToggle={() => toggle(`chat:${run.lead!.conversation_id}`)} />
          : <span style={{ color: s.c, border: `1px solid ${s.c}`, padding: '2px 10px', font: `600 11px ${MONO}`, textTransform: 'uppercase' }}>{s.m} Run · {s.w}</span>}
        {run.archived && <span style={{ background: cat.c, color: '#111', padding: '1px 8px', font: `600 10px ${MONO}` }}>{cat.w} · archived</span>}
        <span style={{ flex: '1 1 240px', minWidth: 0, color: C.text, font: `13px ${MONO}`, overflowWrap: 'anywhere' }}>{run.goal || '(no goal saved)'}</span>
        <span style={{ color: C.muted, font: `11px ${MONO}`, overflowWrap: 'anywhere' }}>
          Started <time>{when(run.started, nowSec)}</time> · bots {done}/{run.chats.length} · {run.run_id}
        </span>
        <button type="button" style={btn()} onClick={() => onOpenChat(openChatId, run.run_id)}>Open Chat</button>
        <button type="button" style={btn()} aria-expanded={showAll} onClick={() => toggle(key)}>{showAll ? 'Hide all logs' : 'Show all logs'}</button>
      </div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 8 }}>
        {run.chats.map((c) => <Tag key={c.conversation_id} chat={c} open={!!openKeys[`chat:${c.conversation_id}`]} onToggle={() => toggle(`chat:${c.conversation_id}`)} />)}
      </div>
      {!showAll && errs.length > 0 && <div style={{ marginTop: 8, color: '#f87171', font: `12px ${MONO}`, overflowWrap: 'anywhere' }}>{errs[0].bot}: {errs[0].error}</div>}
      {(showAll ? everyChat : opened).map((c) => <LogBlock key={c.conversation_id} chat={c} nowSec={nowSec} />)}
    </article>
  );
}

export function SwarmBoardPanel({ onOpenChat }: { onOpenChat: (conversationId: string, runId: string) => void }) {
  const { runs, error, refresh } = useBotLogs(true);
  const nowSec = useNowSec();
  const [filter, setFilter] = useState<Filter>('all');
  const [query, setQuery] = useState('');
  const [openKeys, setOpenKeys] = useState<Record<string, boolean>>({});
  const toggle = (key: string) => setOpenKeys((o) => ({ ...o, [key]: !o[key] }));
  const q = query.trim().toLowerCase();
  const all = useMemo(() => (runs || []).filter((r) => matches(r, q)), [runs, q]);
  const live = all.filter((r) => !r.archived);
  const problems = all.filter((r) => ['failed', 'timeout', 'stalled'].includes(r.state));
  const archive = all.filter((r) => r.archived);
  const filters: Array<[Filter, string, number]> = [['all', 'All', all.length], ['live', 'Live and open', live.length], ['problems', 'Problems', problems.length], ['archive', 'Archive', archive.length]];
  const list = filter === 'problems' ? problems : live;
  const h3 = { margin: '14px 0 8px', color: C.muted, font: `600 11px ${MONO}`, letterSpacing: 1, textTransform: 'uppercase' } as const;
  const card = (r: BoardRun) => <RunCard key={r.run_id} run={r} nowSec={nowSec} openKeys={openKeys} toggle={toggle} onOpenChat={onOpenChat} />;
  return (
    <section aria-label="Swarm Board" style={{ border: `1px solid ${C.line}`, background: C.card, padding: 16, marginBottom: 16 }}>
      <div style={{ color: C.muted, font: `400 10px ${MONO}`, letterSpacing: 1.5 }}>LLAMA-SWAP / SWARM RUNS</div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center', margin: '2px 0 10px' }}>
        <h2 style={{ margin: 0, flex: '1 1 auto', color: C.text, font: `600 15px ${MONO}` }}>Swarm Board</h2>
        <input type="search" aria-label="Search swarm board" placeholder="Search runs…" value={query} onChange={(e) => setQuery(e.target.value)}
          style={{ background: C.deep, border: `1px solid ${C.line}`, color: C.text, font: `12px ${MONO}`, padding: '5px 10px', minWidth: 180 }} />
        <div role="group" aria-label="Filter runs" style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
          {filters.map(([id, label, n]) => <button key={id} type="button" style={btn(filter === id)} aria-pressed={filter === id} onClick={() => setFilter(id)}>{label} ({n})</button>)}
        </div>
        <button type="button" style={btn()} onClick={refresh}>Refresh</button>
      </div>
      <div aria-label="State colours" style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
        {Object.entries(STATE).map(([k, s]) => (
          <span key={k} style={{ color: s.c, background: `${s.c}1f`, border: `1px solid ${s.c}`, borderRadius: 999, padding: '2px 10px', font: `600 11px ${MONO}` }}>{s.m} {s.w}</span>
        ))}
      </div>
      {error && <div role="alert" style={{ marginTop: 10, color: '#f87171', font: `12px ${MONO}`, overflowWrap: 'anywhere' }}>{error}</div>}
      {runs === null && !error && <div style={{ marginTop: 12, color: C.muted, font: `12px ${MONO}` }}>Reading swarm runs…</div>}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        {filter !== 'archive' && runs !== null && (
          <>
            <h3 style={h3}>{filter === 'problems' ? 'Problems' : 'Live and open runs'}</h3>
            {list.length ? list.map(card) : <div style={{ color: C.muted, font: `12px ${MONO}`, textAlign: 'center', padding: '28px 0' }}>No runs here.</div>}
          </>
        )}
        {(filter === 'all' || filter === 'archive') && runs !== null && (
          <>
            <h3 style={h3}>Archive</h3>
            {archive.length === 0 && <div style={{ color: C.muted, font: `12px ${MONO}`, textAlign: 'center', padding: '28px 0' }}>Finished runs appear here, sorted by category.</div>}
            {Object.keys(CATEGORY).map((k, i) => {
              const group = archive.filter((r) => r.category === k);
              if (!group.length) return null;
              const first = Object.keys(CATEGORY).findIndex((c) => archive.some((r) => r.category === c));
              return (
                <details key={k} open={q ? true : i === first}>
                  <summary style={{ cursor: 'pointer', color: C.muted, font: `11px ${MONO}`, marginBottom: 8 }}>
                    <span style={{ background: CATEGORY[k].c, color: '#111', padding: '1px 8px', font: `600 10px ${MONO}` }}>{CATEGORY[k].w}</span> {group.length} finished
                  </summary>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>{group.map(card)}</div>
                </details>
              );
            })}
          </>
        )}
      </div>
    </section>
  );
}
