// Native, Atlas-themed llama-swap page. Replaces the third-party /ui iframe with
// our own view over llama-swap's HTTP API (see useLlamaSwap). Read-only: it shows
// model state, in-flight activity, host/GPU telemetry and logs; it does not drive
// loads/unloads. Colours are the atlas-web palette, hard-coded so the page stays on
// theme regardless of the active frame theme.
import { useEffect, useMemo, useRef, useState } from 'react';
import { Activity, Boxes, Bot, Cpu, MessageSquare, ScrollText, Send, Square } from 'lucide-react';
import { useLlamaSwap, SwapModel, GpuMetric, LLAMASWAP_BASE } from './useLlamaSwap';
import { C, MONO } from './theme';
import { SwarmBoardPanel } from './SwarmBoardPanel';

type Tab = 'models' | 'playground' | 'swarm' | 'activity' | 'hardware' | 'logs';
const TABS: Array<{ id: Tab; label: string; icon: typeof Boxes }> = [
  { id: 'models', label: 'Models', icon: Boxes },
  { id: 'playground', label: 'Playground', icon: MessageSquare },
  { id: 'swarm', label: 'Swarm Board', icon: Bot },
  { id: 'activity', label: 'Activity', icon: Activity },
  { id: 'hardware', label: 'Hardware', icon: Cpu },
  { id: 'logs', label: 'Logs', icon: ScrollText },
];

function fmtBytes(n: number): string {
  if (!n) return '0';
  const gb = n / 1073741824;
  if (gb >= 1) return `${gb.toFixed(1)} GB`;
  return `${(n / 1048576).toFixed(0)} MB`;
}
function fmtUptime(ms?: number): string {
  if (!ms || ms < 0) return '';
  const s = Math.floor(ms / 1000);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h ? `${h}h ${m}m` : m ? `${m}m ${s % 60}s` : `${s}s`;
}
const isUp = (s: string) => s === 'ready' || s === 'loaded';
const isBusy = (s: string) => s === 'starting' || s === 'loading';
const stateColor = (s: string) => (isUp(s) ? C.ok : isBusy(s) ? C.warn : C.muted);

function Bar({ pct, color }: { pct: number; color: string }) {
  return (
    <div style={{ height: 6, background: C.deep, border: `1px solid ${C.line}` }}>
      <div style={{ height: '100%', width: `${Math.max(0, Math.min(100, pct))}%`, background: color }} />
    </div>
  );
}

function Section({ eyebrow, title, right, children }: { eyebrow: string; title: string; right?: React.ReactNode; children: React.ReactNode }) {
  return (
    <section style={{ border: `1px solid ${C.line}`, background: C.card, padding: 16, marginBottom: 16 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 12 }}>
        <div style={{ flex: 1 }}>
          <div style={{ color: C.muted, font: `400 10px ${MONO}`, letterSpacing: 1.5 }}>{eyebrow}</div>
          <h2 style={{ margin: '2px 0 0', color: C.text, font: `600 15px ${MONO}` }}>{title}</h2>
        </div>
        {right}
      </div>
      {children}
    </section>
  );
}

function ModelsPanel({ models }: { models: SwapModel[] }) {
  const list = models.filter((m) => !m.unlisted);
  const loaded = list.filter((m) => isUp(m.state)).length;
  return (
    <Section eyebrow="LLAMA-SWAP / MODEL REGISTRY" title="Models" right={<span style={{ color: C.muted, font: `11px ${MONO}` }}>{loaded} / {list.length} loaded</span>}>
      <div style={{ display: 'grid', gap: 8 }}>
        {list.length === 0 && <div style={{ color: C.muted, font: `12px ${MONO}` }}>No models reported.</div>}
        {list.map((m) => (
          <div key={m.id} style={{ border: `1px solid ${isUp(m.state) ? C.ok : C.line}`, background: C.deep, padding: '10px 12px', display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
            <span style={{ width: 8, height: 8, borderRadius: '50%', background: stateColor(m.state), flex: 'none' }} />
            <strong style={{ color: C.text, font: `600 13px ${MONO}`, minWidth: 140 }}>{m.name || m.id}</strong>
            <span style={{ color: stateColor(m.state), font: `400 10px ${MONO}`, letterSpacing: 1, textTransform: 'uppercase' }}>{m.state}</span>
            {m.aliases?.map((a) => (
              <span key={a} style={{ color: C.accent, font: `10px ${MONO}`, border: `1px solid ${C.lineStrong}`, padding: '1px 6px' }}>{a}</span>
            ))}
            <span style={{ flex: 1 }} />
            {m.functionCalling && <span style={{ color: C.ok, font: `10px ${MONO}` }}>tools</span>}
            {m.contextLength ? <span style={{ color: C.muted, font: `11px ${MONO}` }}>ctx {(m.contextLength / 1024).toFixed(0)}k</span> : null}
            {m.upstream && <span style={{ color: C.muted, font: `11px ${MONO}` }}>{m.upstream}</span>}
            {isUp(m.state) && m.uptimeMs ? <span style={{ color: C.ok, font: `11px ${MONO}` }}>up {fmtUptime(m.uptimeMs)}</span> : null}
          </div>
        ))}
      </div>
    </Section>
  );
}

function ActivityPanel({ data }: { data: ReturnType<typeof useLlamaSwap> }) {
  return (
    <>
      {data.paused && (
        <div style={{ border: `1px solid ${C.warn}`, background: '#1a1405', color: C.warn, font: `12px ${MONO}`, padding: '8px 12px', marginBottom: 16 }}>
          Queue is PAUSED — new requests are held.
        </div>
      )}
      <Section eyebrow="LLAMA-SWAP / IN-FLIGHT" title="Activity" right={<span style={{ color: data.inflight ? C.ok : C.muted, font: `11px ${MONO}` }}>{data.inflight} active</span>}>
        {data.inflight === 0 && <div style={{ color: C.muted, font: `12px ${MONO}` }}>No in-flight requests.</div>}
      </Section>
      <Section eyebrow="LLAMA-SWAP / UPSTREAMS" title="Running processes">
        {data.running.length === 0 && <div style={{ color: C.muted, font: `12px ${MONO}` }}>No model process is loaded.</div>}
        <div style={{ display: 'grid', gap: 10 }}>
          {data.running.map((r) => (
            <div key={r.model} style={{ border: `1px solid ${C.ok}`, background: C.deep, padding: 12 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 8, flexWrap: 'wrap' }}>
                <strong style={{ color: C.text, font: `600 13px ${MONO}` }}>{r.model}</strong>
                <span style={{ color: C.ok, font: `10px ${MONO}`, letterSpacing: 1, textTransform: 'uppercase' }}>{r.state}</span>
                <span style={{ flex: 1 }} />
                <span style={{ color: C.muted, font: `11px ${MONO}` }}>{r.proxy}</span>
                {r.ttl ? <span style={{ color: C.muted, font: `11px ${MONO}` }}>ttl {r.ttl}s</span> : null}
              </div>
              {r.cmd && <pre style={{ margin: 0, color: C.dim, font: `11px/1.5 ${MONO}`, background: C.bg, border: `1px solid ${C.line}`, padding: 8, whiteSpace: 'pre-wrap', wordBreak: 'break-all' }}>{r.cmd.trim()}</pre>}
            </div>
          ))}
        </div>
      </Section>
    </>
  );
}

function GpuCard({ g }: { g: GpuMetric }) {
  const vram = g.memTotalBytes ? (g.memUsedBytes / g.memTotalBytes) * 100 : 0;
  return (
    <div style={{ border: `1px solid ${C.line}`, background: C.deep, padding: 12 }}>
      <div style={{ display: 'flex', alignItems: 'center', marginBottom: 8 }}>
        <strong style={{ color: C.text, font: `600 12px ${MONO}`, flex: 1 }}>{g.name}</strong>
        <span style={{ color: C.muted, font: `11px ${MONO}` }}>{g.tempCelsius ? `${g.tempCelsius.toFixed(0)}°C` : '—'} · {g.fanPercent ? `fan ${g.fanPercent.toFixed(0)}%` : 'fan —'} · {g.powerWatts ? `${g.powerWatts.toFixed(0)}W` : '—'}</span>
      </div>
      <div style={{ display: 'flex', justifyContent: 'space-between', color: C.muted, font: `10px ${MONO}`, marginBottom: 3 }}>
        <span>COMPUTE</span><span style={{ color: C.text }}>{g.utilPercent.toFixed(0)}%</span>
      </div>
      <Bar pct={g.utilPercent} color={C.accent} />
      <div style={{ display: 'flex', justifyContent: 'space-between', color: C.muted, font: `10px ${MONO}`, margin: '8px 0 3px' }}>
        <span>VRAM</span><span style={{ color: C.text }}>{fmtBytes(g.memUsedBytes)} / {fmtBytes(g.memTotalBytes)}</span>
      </div>
      <Bar pct={vram} color={vram > 90 ? C.warn : C.ok} />
    </div>
  );
}

function HardwarePanel({ data }: { data: ReturnType<typeof useLlamaSwap> }) {
  const hw = data.hardware;
  if (!hw) return <Section eyebrow="LLAMA-SWAP / HOST" title="Hardware"><div style={{ color: C.muted, font: `12px ${MONO}` }}>Waiting for telemetry…</div></Section>;
  const cpuAvg = hw.cpuCores.length ? hw.cpuCores.reduce((a, b) => a + b, 0) / hw.cpuCores.length : 0;
  const memPct = hw.memTotalBytes ? (hw.memUsedBytes / hw.memTotalBytes) * 100 : 0;
  return (
    <>
      <Section eyebrow="LLAMA-SWAP / COMPUTE" title="Processor & memory" right={<span style={{ color: C.muted, font: `11px ${MONO}` }}>{hw.cpuCores.length} cores</span>}>
        <div style={{ display: 'flex', justifyContent: 'space-between', color: C.muted, font: `10px ${MONO}`, marginBottom: 3 }}>
          <span>CPU LOAD</span><span style={{ color: C.text }}>{cpuAvg.toFixed(0)}%</span>
        </div>
        <Bar pct={cpuAvg} color={C.accent} />
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 3, margin: '10px 0' }}>
          {hw.cpuCores.map((c, i) => (
            <div key={i} title={`core ${i}: ${c.toFixed(0)}%`} style={{ width: 16, height: 26, background: C.bg, border: `1px solid ${C.line}`, display: 'flex', alignItems: 'flex-end' }}>
              <div style={{ width: '100%', height: `${Math.min(100, c)}%`, background: c > 75 ? C.warn : C.accent }} />
            </div>
          ))}
        </div>
        <div style={{ display: 'flex', justifyContent: 'space-between', color: C.muted, font: `10px ${MONO}`, margin: '0 0 3px' }}>
          <span>SYSTEM MEMORY</span><span style={{ color: C.text }}>{fmtBytes(hw.memUsedBytes)} / {fmtBytes(hw.memTotalBytes)}</span>
        </div>
        <Bar pct={memPct} color={memPct > 90 ? C.warn : C.ok} />
        <div style={{ color: C.muted, font: `10px ${MONO}`, marginTop: 8 }}>
          NETWORK {fmtBytes(hw.networkBytesTotal)} total
          {Object.keys(hw.loadAverage).length ? ` · LOAD ${Object.entries(hw.loadAverage).map(([k, v]) => `${k} ${v.toFixed(2)}`).join(' / ')}` : ''}
        </div>
      </Section>
      {hw.gpus.length > 0 && (
        <Section eyebrow="LLAMA-SWAP / ACCELERATORS" title="GPU devices" right={<span style={{ color: C.muted, font: `11px ${MONO}` }}>{hw.gpus.length} detected</span>}>
          <div style={{ display: 'grid', gap: 12, gridTemplateColumns: 'repeat(auto-fit,minmax(260px,1fr))' }}>
            {hw.gpus.map((g) => <GpuCard key={g.id} g={g} />)}
          </div>
        </Section>
      )}
    </>
  );
}

function LogsPanel({ refreshLogs }: { refreshLogs: () => Promise<string> }) {
  const [text, setText] = useState('');
  const [auto, setAuto] = useState(true);
  const preRef = useRef<HTMLPreElement>(null);
  useEffect(() => {
    let alive = true;
    const load = async () => { const t = await refreshLogs(); if (alive) setText(t); };
    void load();
    if (!auto) return () => { alive = false; };
    const timer = window.setInterval(() => { if (!document.hidden) void load(); }, 3000);
    return () => { alive = false; window.clearInterval(timer); };
  }, [refreshLogs, auto]);
  useEffect(() => { if (auto && preRef.current) preRef.current.scrollTop = preRef.current.scrollHeight; }, [text, auto]);
  const btn = { background: C.card, border: `1px solid ${C.line}`, color: C.text, font: `10px ${MONO}`, letterSpacing: 1, padding: '4px 10px', cursor: 'pointer' } as const;
  return (
    <Section eyebrow="LLAMA-SWAP / PROXY LOG" title="Logs" right={
      <div style={{ display: 'flex', gap: 6 }}>
        <button style={{ ...btn, borderColor: auto ? C.ok : C.line, color: auto ? C.ok : C.muted }} onClick={() => setAuto((a) => !a)}>AUTO {auto ? 'ON' : 'OFF'}</button>
        <button style={btn} onClick={() => { void refreshLogs().then(setText); }}>REFRESH</button>
      </div>
    }>
      <pre ref={preRef} style={{ margin: 0, maxHeight: '60vh', overflow: 'auto', color: C.dim, font: `11px/1.55 ${MONO}`, background: C.deep, border: `1px solid ${C.line}`, padding: 10, whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
        {text || 'No log output.'}
      </pre>
    </Section>
  );
}

function PlaygroundPanel({ models }: { models: SwapModel[] }) {
  const options = useMemo(() => models.filter((m) => !m.unlisted), [models]);
  const [model, setModel] = useState('');
  const [input, setInput] = useState('');
  const [messages, setMessages] = useState<Array<{ role: 'user' | 'assistant'; content: string }>>([]);
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState('');
  const [stats, setStats] = useState<{ tps: number | null; firstMs: number; tokens: number } | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (model || options.length === 0) return;
    const loaded = options.find((m) => isUp(m.state));
    setModel((loaded || options[0]).id);
  }, [options, model]);
  useEffect(() => { if (scrollRef.current) scrollRef.current.scrollTop = scrollRef.current.scrollHeight; }, [messages]);

  const stop = () => abortRef.current?.abort();

  const send = async () => {
    const prompt = input.trim();
    if (!prompt || streaming || !model) return;
    setError(''); setStats(null); setInput('');
    const convo = [...messages, { role: 'user' as const, content: prompt }];
    setMessages([...convo, { role: 'assistant', content: '' }]);
    setStreaming(true);
    const controller = new AbortController(); abortRef.current = controller;
    const started = performance.now(); let firstMs = 0; let tokens = 0; let acc = '';
    try {
      const res = await fetch(`${LLAMASWAP_BASE}/v1/chat/completions`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: controller.signal,
        body: JSON.stringify({ model, messages: convo, stream: true, stream_options: { include_usage: true } }),
      });
      if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = '';
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const parts = buf.split('\n\n');
        buf = parts.pop() || '';
        for (const part of parts) {
          const line = part.split('\n').find((l) => l.startsWith('data:'));
          if (!line) continue;
          const payload = line.slice(5).trim();
          if (payload === '[DONE]') continue;
          try {
            const j = JSON.parse(payload);
            const delta = j.choices?.[0]?.delta?.content;
            if (delta) {
              if (!firstMs) firstMs = performance.now() - started;
              acc += delta;
              setMessages((prev) => { const c = [...prev]; c[c.length - 1] = { role: 'assistant', content: acc }; return c; });
            }
            if (j.usage?.completion_tokens) tokens = j.usage.completion_tokens;
          } catch { /* keepalive or non-JSON frame */ }
        }
      }
      const elapsed = (performance.now() - started) / 1000;
      setStats({ tps: tokens && elapsed ? tokens / elapsed : null, firstMs, tokens });
    } catch (e) {
      if ((e as Error).name !== 'AbortError') setError((e as Error).message || 'request failed');
    } finally {
      setStreaming(false);
      abortRef.current = null;
    }
  };

  const field = { background: C.deep, border: `1px solid ${C.line}`, color: C.text, font: `12px ${MONO}`, padding: 8 } as const;
  const canSend = !!model && !!input.trim();
  return (
    <Section eyebrow="LLAMA-SWAP / PLAYGROUND" title="Playground" right={
      <select aria-label="Model" value={model} onChange={(e) => setModel(e.target.value)} style={{ ...field, maxWidth: 220 }}>
        {options.length === 0 && <option value="">no models</option>}
        {options.map((m) => <option key={m.id} value={m.id}>{m.name || m.id}{isUp(m.state) ? ' · loaded' : ''}</option>)}
      </select>
    }>
      <div ref={scrollRef} style={{ maxHeight: '52vh', overflow: 'auto', display: 'grid', gap: 10, marginBottom: 12 }}>
        {messages.length === 0 && (
          <div style={{ color: C.muted, font: `12px ${MONO}` }}>Pick a model and send a prompt. A stopped model is loaded on first send — that can take a few seconds.</div>
        )}
        {messages.map((m, i) => (
          <div key={i} style={{ border: `1px solid ${C.line}`, background: m.role === 'user' ? C.card : C.deep, padding: '8px 10px' }}>
            <div style={{ color: m.role === 'user' ? C.accent : C.ok, font: `400 10px ${MONO}`, letterSpacing: 1, textTransform: 'uppercase', marginBottom: 4 }}>{m.role}</div>
            <div style={{ color: C.text, font: `12px/1.55 ${MONO}`, whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
              {m.content || (streaming && i === messages.length - 1 ? '…' : '')}
            </div>
          </div>
        ))}
      </div>
      {error && <div style={{ color: C.bad, font: `11px ${MONO}`, marginBottom: 8 }}>Error: {error}</div>}
      {stats && (
        <div style={{ color: C.muted, font: `10px ${MONO}`, marginBottom: 8 }}>
          {stats.tokens ? `${stats.tokens} tok` : 'done'}{stats.tps ? ` · ${stats.tps.toFixed(1)} tok/s` : ''}{stats.firstMs ? ` · first token ${Math.round(stats.firstMs)} ms` : ''}
        </div>
      )}
      <div style={{ display: 'flex', gap: 8, alignItems: 'flex-end' }}>
        <textarea value={input} onChange={(e) => setInput(e.target.value)} rows={2}
          placeholder="Message… (Enter to send, Shift+Enter for newline)"
          onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); void send(); } }}
          style={{ ...field, flex: 1, resize: 'vertical', minHeight: 44 }} />
        {streaming ? (
          <button onClick={stop} style={{ background: '#1c0d0d', border: `1px solid ${C.bad}`, color: C.bad, font: `11px ${MONO}`, padding: '0 14px', height: 44, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 6 }}><Square size={13} aria-hidden="true" /> Stop</button>
        ) : (
          <button onClick={() => void send()} disabled={!canSend} style={{ background: C.accentStrong, border: `1px solid ${C.accentStrong}`, color: '#fff', font: `11px ${MONO}`, padding: '0 14px', height: 44, cursor: canSend ? 'pointer' : 'default', opacity: canSend ? 1 : 0.5, display: 'flex', alignItems: 'center', gap: 6 }}><Send size={13} aria-hidden="true" /> Send</button>
        )}
        {messages.length > 0 && !streaming && (
          <button onClick={() => { setMessages([]); setStats(null); setError(''); }} style={{ background: C.card, border: `1px solid ${C.line}`, color: C.muted, font: `11px ${MONO}`, padding: '0 12px', height: 44, cursor: 'pointer' }}>Clear</button>
        )}
      </div>
    </Section>
  );
}

export default function App({ onOpenChat }: { onOpenChat?: (conversationId: string, runId?: string) => void } = {}) {
  const data = useLlamaSwap();
  const [tab, setTab] = useState<Tab>('models');
  return (
    <div style={{ height: '100%', display: 'flex', background: C.bg, color: C.text, fontFamily: MONO }}>
      <aside style={{ width: 210, flex: 'none', background: C.side, borderRight: `1px solid ${C.line}`, display: 'flex', flexDirection: 'column', padding: '16px 12px' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 20, padding: '0 4px' }}>
          <span style={{ width: 9, height: 9, borderRadius: '50%', background: data.online ? C.ok : C.bad, flex: 'none' }} />
          <strong style={{ color: C.text, font: `600 13px ${MONO}`, letterSpacing: 1 }}>LLAMA-SWAP</strong>
        </div>
        {TABS.map((t) => {
          const active = tab === t.id;
          const Icon = t.icon;
          return (
            <button key={t.id} onClick={() => setTab(t.id)} aria-current={active ? 'page' : undefined}
              style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '9px 10px', marginBottom: 4, cursor: 'pointer', textAlign: 'left',
                background: active ? '#2a1a3d' : 'transparent', border: `1px solid ${active ? C.accent : 'transparent'}`,
                color: active ? C.text : C.muted, font: `400 12px ${MONO}`, letterSpacing: 0.5 }}>
              <Icon size={15} aria-hidden="true" /> {t.label}
            </button>
          );
        })}
        <span style={{ flex: 1 }} />
        <div style={{ color: data.online ? C.muted : C.bad, font: `10px ${MONO}`, letterSpacing: 0.5, padding: '0 4px' }}>
          {data.online ? '127.0.0.1:8080' : 'offline · 127.0.0.1:8080'}
        </div>
      </aside>
      <main style={{ flex: 1, minWidth: 0, overflow: 'auto', padding: '20px 24px' }}>
        <div style={{ maxWidth: 1100, margin: '0 auto' }}>
          {!data.online && tab !== 'swarm' && (
            <div style={{ border: `1px solid ${C.bad}`, background: '#1c0d0d', color: C.bad, font: `12px ${MONO}`, padding: '10px 12px', marginBottom: 16 }}>
              llama-swap is not answering on 127.0.0.1:8080. Start Atlas inference, then this page fills in.
            </div>
          )}
          {tab === 'models' && <ModelsPanel models={data.models} />}
          {tab === 'playground' && <PlaygroundPanel models={data.models} />}
          {tab === 'swarm' && <SwarmBoardPanel onOpenChat={(id, run) => onOpenChat?.(id, run)} />}
          {tab === 'activity' && <ActivityPanel data={data} />}
          {tab === 'hardware' && <HardwarePanel data={data} />}
          {tab === 'logs' && <LogsPanel refreshLogs={data.refreshLogs} />}
        </div>
      </main>
    </div>
  );
}
