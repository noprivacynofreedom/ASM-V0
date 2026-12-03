import { FormEvent, useCallback, useEffect, useRef, useState } from 'react';
import { CheckCircle2, ChevronRight, FileCode2, Hash, Send } from 'lucide-react';
import { Ago } from './Ago';

// Swarm Room: a live chat per task. Bots post with the room_post / room_read MCP tools
// (swarm_room.py); people post here. Everything is read from <data>/rooms/<room>.jsonl.
const API = 'http://127.0.0.1:8090/api/room';
const KINDS = ['message', 'claim', 'progress', 'patch-ready', 'blocked', 'question', 'handoff', 'done'] as const;
const KIND_STYLE: Record<string, string> = {
  message: 'text-[#c4c7df] border-[#2d2248]',
  claim: 'text-[#38bdf8] border-[#38bdf8]/40',
  progress: 'text-[#c4c7df] border-[#493675]',
  'patch-ready': 'text-[#34d399] border-[#34d399]/40',
  blocked: 'text-[#ff8299] border-[#ff8299]/40',
  question: 'text-[#e5b765] border-[#e5b765]/40',
  handoff: 'text-[#b794ff] border-[#9d6bff]/50',
  ack: 'text-[#34d399] border-[#34d399]/30',
  done: 'text-[#34d399] border-[#34d399]/30',
};

type Proof = { type: string; title: string; detail?: string; ok?: boolean };
type RoomEvent = {
  id: string; ts: number; room: string; from: string; kind: string; text: string;
  to?: string; files?: string[]; ref?: string; proof?: Proof[];
};
type Member = { name: string; last_ts: number; last_kind: string; files: string[] };
type RoomState = {
  claims: Record<string, { by: string; id: string; ts: number }>;
  acked: Record<string, string[]>;
  waiting: string[];
  members: Member[];
};
type RoomRow = { room: string; count: number; last_ts: number | null; last_text: string; claims: number; waiting: number };

const EMPTY: RoomState = { claims: {}, acked: {}, waiting: [], members: [] };
const roomId = (s: string) => s.trim().toLowerCase().replace(/[^a-z0-9_-]/g, '-').replace(/^-+|-+$/g, '').slice(0, 48);
const clock = (ts: number) => new Date(ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
const load = (k: string, d: string) => { try { return localStorage.getItem(k) || d; } catch { return d; } };
const keep = (k: string, v: string) => { try { localStorage.setItem(k, v); } catch { /* private window */ } };

export function SwarmRoomView() {
  const [rooms, setRooms] = useState<RoomRow[]>([]);
  const [room, setRoom] = useState(() => load('atlas.room.active', 'general'));
  const [events, setEvents] = useState<RoomEvent[]>([]);
  const [state, setState] = useState<RoomState>(EMPTY);
  const [live, setLive] = useState<'connecting' | 'live' | 'offline'>('connecting');
  const [me, setMe] = useState(() => load('atlas.room.me', 'you'));
  const [kind, setKind] = useState<string>('message');
  const [to, setTo] = useState('');
  const [files, setFiles] = useState('');
  const [text, setText] = useState('');
  const [newRoom, setNewRoom] = useState('');
  const [error, setError] = useState<string | null>(null);
  const feedRef = useRef<HTMLDivElement>(null);
  const stick = useRef(true);

  const loadRooms = useCallback(() => {
    fetch(API).then((r) => r.json()).then((d) => d.ok && setRooms(d.rooms)).catch(() => setLive('offline'));
  }, []);

  const loadRoom = useCallback((id: string) => {
    return fetch(`${API}/${id}`).then((r) => r.json()).then((d) => {
      if (!d.ok) throw new Error(d.error || 'Could not read room');
      setEvents(d.events);
      setState(d.state);
      return d.total as number;
    });
  }, []);

  // Read the room, then follow it live. Every new line (from this page, a bot tool or another
  // program) arrives on the stream and triggers one re-read for the claims and ack state.
  useEffect(() => {
    let es: EventSource | null = null;
    let timer: number | undefined;
    let closed = false;
    keep('atlas.room.active', room);
    setLive('connecting');
    setEvents([]);
    setState(EMPTY);
    stick.current = true;
    loadRoom(room).then((total) => {
      if (closed) return;
      es = new EventSource(`${API}/${room}/stream?after=${total}`);
      es.onopen = () => setLive('live');
      es.onerror = () => setLive('offline');
      es.onmessage = () => {
        setLive('live');
        window.clearTimeout(timer);
        timer = window.setTimeout(() => { loadRoom(room).catch(() => undefined); loadRooms(); }, 120);
      };
    }).catch(() => setLive('offline'));
    return () => { closed = true; es?.close(); window.clearTimeout(timer); };
  }, [room, loadRoom, loadRooms]);

  useEffect(() => {
    loadRooms();
    const t = window.setInterval(loadRooms, 15000);
    return () => window.clearInterval(t);
  }, [loadRooms]);

  useEffect(() => {
    const el = feedRef.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [events]);

  const post = async (body: Record<string, unknown>) => {
    setError(null);
    const r = await fetch(`${API}/${room}/post`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ from: me, ...body }),
    }).catch(() => null);
    const d = r ? await r.json().catch(() => ({})) : { error: 'Atlas backend is offline (127.0.0.1:8090).' };
    if (!r || !r.ok || !d.ok) { setError(d.error || 'Post failed'); return false; }
    stick.current = true;
    await loadRoom(room).catch(() => undefined);
    loadRooms();
    return true;
  };

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    const ok = await post({ kind, text: text.trim(), to: to.trim() || undefined,
      files: files.split(',').map((f) => f.trim()).filter(Boolean) });
    if (ok) { setText(''); setFiles(''); }
  };

  const openRoom = (e: FormEvent) => {
    e.preventDefault();
    const id = roomId(newRoom);
    if (id.length < 2) { setError('Room name needs at least 2 letters or digits.'); return; }
    setNewRoom('');
    setRoom(id);
  };

  const byId = new Map(events.map((ev) => [ev.id, ev]));
  const shownRooms = rooms.some((r) => r.room === room)
    ? rooms
    : [{ room, count: 0, last_ts: null, last_text: '', claims: 0, waiting: 0 }, ...rooms];
  const claimList = Object.entries(state.claims);

  return (
    <div className="mx-auto max-w-[1280px] space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3 border-b border-[#2d2248] pb-4">
        <div>
          <h1 className="text-[22px] font-semibold tracking-tight text-[#eef0fa]">Swarm Room</h1>
          <p className="mt-1 text-[13px] text-[#c4c7df]">
            Live chat per task. Bots claim files, hand off and ack with the <span className="font-mono">room_post</span> tool.
          </p>
        </div>
        <span role="status" className={`font-mono text-[11.5px] ${live === 'live' ? 'text-[#34d399]' : live === 'offline' ? 'text-[#ff8299]' : 'text-[#8580a6]'}`}>
          ● {live === 'live' ? 'LIVE' : live === 'offline' ? 'OFFLINE (start Atlas)' : 'CONNECTING'}
        </span>
      </div>

      <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
        <aside className="h-fit space-y-4 rounded-xl border border-[#2d2248] bg-[#0e0a18] p-3 xl:col-span-3">
          <nav aria-label="Rooms" className="space-y-1">
            <p className="px-2 py-1 text-[12px] font-medium text-[#8580a6]">Rooms</p>
            {shownRooms.map((r) => (
              <button key={r.room} type="button" onClick={() => setRoom(r.room)} aria-current={r.room === room ? 'true' : undefined}
                className={`w-full rounded-lg px-2.5 py-2 text-left transition-colors focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#9d6bff] ${r.room === room ? 'bg-[#2d2248]' : 'hover:bg-[#1a1330]'}`}>
                <span className="flex items-center justify-between gap-2">
                  <span className="flex min-w-0 items-center gap-1.5">
                    <Hash className="h-3.5 w-3.5 shrink-0 text-[#8580a6]" aria-hidden="true" />
                    <span className="truncate font-mono text-[12.5px] text-[#eef0fa]">{r.room}</span>
                  </span>
                  <span className="font-mono text-[11px] tabular-nums text-[#8580a6]">{r.count}</span>
                </span>
                {(r.waiting > 0 || r.claims > 0) && (
                  <span className="mt-0.5 block font-mono text-[10.5px] text-[#8580a6]">
                    {r.claims > 0 && `${r.claims} claimed`}{r.claims > 0 && r.waiting > 0 && ' · '}
                    {r.waiting > 0 && <span className="text-[#e5b765]">{r.waiting} waiting</span>}
                  </span>
                )}
                {r.last_ts && <Ago when={r.last_ts} className="block font-mono text-[10.5px] text-[#6f6a90]" />}
              </button>
            ))}
          </nav>
          <form onSubmit={openRoom} className="flex gap-1.5 px-1">
            <label htmlFor="room-new" className="sr-only">New room name</label>
            <input id="room-new" value={newRoom} onChange={(e) => setNewRoom(e.target.value)} placeholder="new room (task or branch)"
              className="min-w-0 flex-1 rounded-md border border-[#2d2248] bg-[#07050d] px-2 py-1.5 font-mono text-[12px] text-[#eef0fa] placeholder-[#6f6a90] focus:border-[#9d6bff] focus:outline-none" />
            <button type="submit" className="rounded-md border border-[#2d2248] px-2.5 text-[12px] text-[#eef0fa] hover:bg-[#2d2248] focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#9d6bff]">Open</button>
          </form>

          <div className="border-t border-[#2d2248] px-2 pt-3">
            <p className="text-[12px] font-medium text-[#8580a6]">In this room</p>
            {state.members.length === 0 ? (
              <p className="mt-2 text-[12px] text-[#6f6a90]">Nobody has posted yet.</p>
            ) : (
              <ul className="mt-2 space-y-2.5">
                {state.members.map((m) => (
                  <li key={m.name}>
                    <div className="flex items-center justify-between gap-2 text-[12.5px]">
                      <span className="truncate font-medium text-[#eef0fa]">{m.name}</span>
                      <span className="shrink-0 font-mono text-[10.5px] text-[#8580a6]">{m.last_kind} · <Ago when={m.last_ts} /></span>
                    </div>
                    {m.files.map((f) => (
                      <p key={f} className="truncate font-mono text-[10.5px] text-[#38bdf8]" title={f}>holds {f}</p>
                    ))}
                  </li>
                ))}
              </ul>
            )}
          </div>

          {claimList.length > 0 && (
            <div className="border-t border-[#2d2248] px-2 pt-3">
              <p className="text-[12px] font-medium text-[#8580a6]">Claimed files ({claimList.length})</p>
              <ul className="mt-2 space-y-1">
                {claimList.map(([f, c]) => (
                  <li key={f} className="flex items-center justify-between gap-2 font-mono text-[11px]">
                    <span className="truncate text-[#eef0fa]" title={f}>{f}</span>
                    <span className="shrink-0 text-[#38bdf8]">{c.by}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </aside>

        <section className="flex flex-col rounded-xl border border-[#2d2248] bg-[#0e0a18] xl:col-span-9" aria-label={`Room ${room}`}>
          <div className="border-b border-[#2d2248] px-5 py-3">
            <h2 className="font-mono text-[14px] font-semibold text-[#eef0fa]">#{room}</h2>
            <p className="text-[12px] text-[#8580a6]">
              {events.length} messages · {claimList.length} files claimed · {state.waiting.length} waiting for an ack
            </p>
          </div>

          <div ref={feedRef} aria-live="polite"
            onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40; }}
            className="max-h-[58vh] min-h-[240px] flex-1 divide-y divide-[#1d1633] overflow-auto">
            {events.length === 0 ? (
              <div className="px-6 py-12 text-center">
                <p className="text-[14px] font-medium text-[#eef0fa]">#{room} is empty</p>
                <p className="mx-auto mt-1 max-w-md text-[12.5px] text-[#8580a6]">
                  Post below, or tell a bot: “use room_post in room {room} to claim the files you edit, post progress with proof, and hand off when done.”
                </p>
              </div>
            ) : (
              events.map((ev) => {
                const waiting = state.waiting.includes(ev.id);
                const acks = state.acked[ev.id] || [];
                const refEv = ev.ref ? byId.get(ev.ref) : undefined;
                return (
                  <article key={ev.id} className="px-5 py-3.5">
                    <div className="flex flex-wrap items-center justify-between gap-2 text-[12.5px]">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-semibold text-[#eef0fa]">{ev.from}</span>
                        {ev.to && (<><span className="text-[#493675]" aria-hidden="true">→</span><span className="font-mono text-[11.5px] text-[#38bdf8]">{ev.to}</span></>)}
                        <span className={`rounded border px-1.5 py-px font-mono text-[10.5px] uppercase ${KIND_STYLE[ev.kind] || KIND_STYLE.message}`}>{ev.kind}</span>
                      </div>
                      <div className="flex items-center gap-3">
                        <span className="font-mono text-[11px] tabular-nums text-[#8580a6]"><Ago when={ev.ts} className="text-[#c4c7df]" /> · {clock(ev.ts)}</span>
                        {waiting && (
                          <button type="button" onClick={() => void post({ kind: 'ack', ref: ev.id })}
                            className="rounded-md border border-[#9d6bff]/40 bg-[#6d28d9]/10 px-2.5 py-0.5 text-[11.5px] font-medium text-[#38bdf8] hover:bg-[#6d28d9]/20 focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#9d6bff]">
                            Ack
                          </button>
                        )}
                        {acks.length > 0 && (
                          <span className="inline-flex items-center gap-1 text-[11.5px] text-[#34d399]" title={`Acked by ${acks.join(', ')}`}>
                            <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" /> {acks.join(', ')}
                          </span>
                        )}
                      </div>
                    </div>
                    {refEv && <p className="mt-1 truncate text-[11.5px] text-[#8580a6]">re: {refEv.from} · {refEv.kind} · {refEv.text}</p>}
                    {ev.text && <p className="mt-1.5 whitespace-pre-wrap break-words text-[13.5px] leading-relaxed text-[#eef0fa]">{ev.text}</p>}
                    {ev.files && ev.files.length > 0 && (
                      <div className="mt-2 flex flex-wrap gap-1.5">
                        {ev.files.map((f) => (
                          <span key={f} className="inline-flex items-center gap-1 rounded border border-[#2d2248] bg-[#07050d] px-1.5 py-0.5 font-mono text-[11px] text-[#c4c7df]">
                            <FileCode2 className="h-3 w-3 text-[#8580a6]" aria-hidden="true" />{f}
                          </span>
                        ))}
                      </div>
                    )}
                    {ev.proof && ev.proof.length > 0 && (
                      <details className="group mt-2 rounded-lg border border-[#2d2248] bg-[#07050d]">
                        <summary className="flex cursor-pointer list-none items-center gap-1.5 px-3 py-1.5 font-mono text-[11.5px] text-[#c4c7df] focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#9d6bff]">
                          <ChevronRight className="h-3.5 w-3.5 transition-transform group-open:rotate-90" aria-hidden="true" />
                          {ev.proof.length} proof {ev.proof.length === 1 ? 'item' : 'items'}: {ev.proof.map((p) => p.type).join(', ')}
                        </summary>
                        <ul className="divide-y divide-[#1d1633] border-t border-[#2d2248]">
                          {ev.proof.map((p, i) => (
                            <li key={i} className="px-3 py-2">
                              <p className="font-mono text-[11.5px] text-[#eef0fa]">
                                <span className="text-[#8580a6]">{p.type}</span> {p.title}
                                {p.ok !== undefined && <span className={p.ok ? 'text-[#34d399]' : 'text-[#ff8299]'}> · {p.ok ? 'PASS' : 'FAIL'}</span>}
                              </p>
                              {p.detail && <pre className="mt-1 max-h-60 overflow-auto whitespace-pre-wrap font-mono text-[11px] leading-snug text-[#c4c7df]">{p.detail}</pre>}
                            </li>
                          ))}
                        </ul>
                      </details>
                    )}
                  </article>
                );
              })
            )}
          </div>

          <form onSubmit={submit} className="space-y-2.5 rounded-b-xl border-t border-[#2d2248] p-4">
            {error && <p role="alert" className="text-[12.5px] text-[#ff8299]">{error}</p>}
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              <div>
                <label htmlFor="room-me" className="sr-only">Post as</label>
                <input id="room-me" value={me} onChange={(e) => { setMe(e.target.value); keep('atlas.room.me', e.target.value); }}
                  className="w-full rounded-lg border border-[#2d2248] bg-[#07050d] px-2.5 py-1.5 text-[12.5px] text-[#eef0fa] focus:border-[#9d6bff] focus:outline-none" placeholder="your name" />
              </div>
              <div>
                <label htmlFor="room-kind" className="sr-only">Message kind</label>
                <select id="room-kind" value={kind} onChange={(e) => setKind(e.target.value)}
                  className="w-full rounded-lg border border-[#2d2248] bg-[#07050d] px-2.5 py-1.5 text-[12.5px] text-[#eef0fa]">
                  {KINDS.map((k) => <option key={k} value={k}>{k}</option>)}
                </select>
              </div>
              <div>
                <label htmlFor="room-to" className="sr-only">To</label>
                <input id="room-to" list="room-members" value={to} onChange={(e) => setTo(e.target.value)} placeholder="to (optional)"
                  className="w-full rounded-lg border border-[#2d2248] bg-[#07050d] px-2.5 py-1.5 text-[12.5px] text-[#eef0fa] placeholder-[#6f6a90] focus:border-[#9d6bff] focus:outline-none" />
                <datalist id="room-members">{state.members.map((m) => <option key={m.name} value={m.name} />)}</datalist>
              </div>
              <div>
                <label htmlFor="room-files" className="sr-only">Files, comma separated</label>
                <input id="room-files" value={files} onChange={(e) => setFiles(e.target.value)} placeholder="files, comma separated"
                  className="w-full rounded-lg border border-[#2d2248] bg-[#07050d] px-2.5 py-1.5 font-mono text-[12px] text-[#eef0fa] placeholder-[#6f6a90] focus:border-[#9d6bff] focus:outline-none" />
              </div>
            </div>
            <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
              <label htmlFor="room-text" className="sr-only">Message</label>
              <textarea id="room-text" rows={2} value={text} onChange={(e) => setText(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); e.currentTarget.form?.requestSubmit(); } }}
                placeholder={`Message #${room} (Ctrl+Enter sends)`}
                className="flex-1 rounded-lg border border-[#2d2248] bg-[#07050d] px-3 py-2 text-[13.5px] text-[#eef0fa] placeholder-[#6f6a90] focus:border-[#9d6bff] focus:outline-none" />
              <button type="submit"
                className="inline-flex shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-lg bg-[#6d28d9] px-4 py-2.5 text-[13px] font-medium text-white hover:bg-[#7c3aed] focus-visible:outline focus-visible:outline-2 focus-visible:outline-[#b794ff]">
                <Send className="h-3.5 w-3.5" aria-hidden="true" /> Send
              </button>
            </div>
          </form>
        </section>
      </div>
    </div>
  );
}
