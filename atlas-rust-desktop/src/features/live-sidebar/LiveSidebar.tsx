import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Brain,
  ChevronDown,
  ChevronRight,
  FileText,
  Layers,
  Lightbulb,
  ListChecks,
  Maximize2,
  Minimize2,
  Plus,
  Trash2,
  X,
} from 'lucide-react';
import { LiveDocTab } from './LiveDocTab';
import { LiveReplyTabs, ReplyTabId } from './LiveReplyTabs';
import { LiveTaskCard } from './LiveTaskCard';
import { ATLAS_API_BASE, LiveDocMeta, LiveSnapshot, LiveTask } from './types';

type Props = {
  open: boolean;
  activeChatId: string | null;
  activeChatTitle: string;
  requestedDoc: { path: string; nonce: number } | null;
  onClose: () => void;
  onRunningCountChange: (count: number) => void;
  onOpenChat: (conversationId: string) => void;
  onHarnessSync: (enabled: boolean) => void;
};

const WIDTH_KEY = 'atlas.liveSidebar.width';
const MIN_WIDTH = 290;
const MAX_WIDTH = 680;
const KEY_STEP = 24;

/** A task belongs to a chat only when it carries that chat's id. A run with no chat (a terminal wrapper) belongs to none. */
export function taskInChat(task: LiveTask, chatId: string | null): boolean {
  return !!chatId && task.conversation_id === chatId;
}

const REPLY_TABS: { id: ReplyTabId; label: string; hint: string; Icon: typeof Brain }[] = [
  { id: 'thinking', label: 'Thinking', hint: 'The model reasoning of the reply, live', Icon: Brain },
  { id: 'why', label: 'Why', hint: 'Goal, approach and decisions of the reply', Icon: Lightbulb },
  { id: 'next', label: 'Next time', hint: 'Checks of the reply and what went wrong in it', Icon: ListChecks },
];
const REASONING_KEEP = 65536;
// Finished cards shown before "Show all".
const FINISHED_PREVIEW = 12;

function isRunningTask(t: LiveTask): boolean {
  return t.status === 'running' || t.status === 'queued' || t.status === 'waiting_approval';
}

function upsertTaskList(prev: LiveTask[], task: LiveTask): LiveTask[] {
  const next = prev.filter((item) => item.id !== task.id);
  next.unshift(task);
  return next.slice(0, 120);
}

export function LiveSidebar({
  open,
  activeChatId,
  activeChatTitle,
  requestedDoc,
  onClose,
  onRunningCountChange,
  onOpenChat,
  onHarnessSync,
}: Props) {
  const [width, setWidth] = useState<number>(() => {
    const saved = Number(localStorage.getItem(WIDTH_KEY));
    return Number.isFinite(saved) && saved >= MIN_WIDTH && saved <= MAX_WIDTH ? saved : 380;
  });
  const [dragging, setDragging] = useState(false);
  const [wide, setWide] = useState(false);

  const [tasks, setTasks] = useState<LiveTask[]>([]);
  const [availableDocs, setAvailableDocs] = useState<LiveDocMeta[]>([]);
  const [openDocTabs, setOpenDocTabs] = useState<string[]>([]);
  const [activeTab, setActiveTab] = useState<string>('background');
  const [docReloadMap, setDocReloadMap] = useState<Record<string, number>>({});
  const [finishedOpen, setFinishedOpen] = useState(true);
  const [allFinished, setAllFinished] = useState(false);
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});
  const [scope, setScope] = useState<'all' | 'chat'>('all');
  const [harnessEnabled, setHarnessEnabled] = useState(true);
  const [streamState, setStreamState] = useState<'connecting' | 'live' | 'offline'>('connecting');
  const [pickerOpen, setPickerOpen] = useState(false);
  const [customPath, setCustomPath] = useState('');
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);

  const widthRef = useRef(width);
  widthRef.current = width;
  const seqRef = useRef(0);
  const actionsRef = useRef<HTMLDivElement | null>(null);

  const hydrate = useCallback(async () => {
    try {
      const res = await fetch(`${ATLAS_API_BASE}/api/live/tasks?limit=100`);
      if (!res.ok) return;
      const snap: LiveSnapshot = await res.json();
      if (!snap || !snap.ok) return;
      seqRef.current = snap.seq || 0;
      const merged = [...(snap.running || []), ...(snap.finished || [])];
      setTasks(merged);
      setAvailableDocs(snap.docs || []);
      if (typeof snap.harness_enabled === 'boolean') {
        setHarnessEnabled(snap.harness_enabled);
      }
    } catch {
      setStreamState('offline');
    }
  }, []);

  // Keep SSE connected while app is mounted so badge counts stay accurate even when rail is closed
  useEffect(() => {
    let es: EventSource | null = null;
    let retryTimer: number | null = null;
    let disposed = false;

    const connect = async () => {
      await hydrate();
      if (disposed) return;
      const docsQuery = openDocTabs.length ? `&docs=${encodeURIComponent(openDocTabs.join(','))}` : '';
      const url = `${ATLAS_API_BASE}/api/live/stream?after=${seqRef.current}${docsQuery}`;
      es = new EventSource(url);
      es.onopen = () => {
        if (!disposed) setStreamState('live');
      };
      es.onerror = () => {
        if (disposed) return;
        setStreamState('offline');
        es?.close();
        es = null;
        retryTimer = window.setTimeout(() => {
          if (!disposed) void connect();
        }, 2500);
      };

      const onUpsert = (ev: MessageEvent) => {
        try {
          const parsed = JSON.parse(ev.data);
          if (typeof parsed.seq === 'number') seqRef.current = Math.max(seqRef.current, parsed.seq);
          const task: LiveTask | undefined = parsed?.data?.task;
          if (!task) return;
          setTasks((prev) => upsertTaskList(prev, task));
        } catch {
          /* ignore malformed frames */
        }
      };

      const onChunk = (ev: MessageEvent) => {
        try {
          const parsed = JSON.parse(ev.data);
          if (typeof parsed.seq === 'number') seqRef.current = Math.max(seqRef.current, parsed.seq);
          const d = parsed?.data;
          if (!d?.id) return;
          setTasks((prev) =>
            prev.map((t) => {
              if (t.id !== d.id) return t;
              const combined = (t.output || '') + String(d.chunk || '');
              const trimmed = combined.length > 131072 ? combined.slice(-131072) : combined;
              return {
                ...t,
                output: trimmed,
                status: d.status || t.status,
                title: d.title || t.title,
                updated_at: d.updated_at || t.updated_at,
                duration_s: typeof d.duration_s === 'number' ? d.duration_s : t.duration_s,
              };
            }),
          );
        } catch {
          /* ignore */
        }
      };

      // Raw reasoning arrives on its own event. It is never mixed into the answer text.
      const onReasoning = (ev: MessageEvent) => {
        try {
          const parsed = JSON.parse(ev.data);
          if (typeof parsed.seq === 'number') seqRef.current = Math.max(seqRef.current, parsed.seq);
          const d = parsed?.data;
          if (!d?.id) return;
          setTasks((prev) =>
            prev.map((t) => {
              if (t.id !== d.id) return t;
              const combined = (t.reasoning || '') + String(d.chunk || '');
              return {
                ...t,
                reasoning: combined.length > REASONING_KEEP ? combined.slice(-REASONING_KEEP) : combined,
                updated_at: d.updated_at || t.updated_at,
              };
            }),
          );
        } catch {
          /* ignore */
        }
      };

      const onSteps = (ev: MessageEvent) => {
        try {
          const parsed = JSON.parse(ev.data);
          if (typeof parsed.seq === 'number') seqRef.current = Math.max(seqRef.current, parsed.seq);
          const d = parsed?.data;
          if (!d?.id || !Array.isArray(d.steps)) return;
          setTasks((prev) =>
            prev.map((t) => (t.id === d.id ? { ...t, steps: d.steps, updated_at: d.updated_at || t.updated_at } : t)),
          );
        } catch {
          /* ignore */
        }
      };

      const onCleared = (ev: MessageEvent) => {
        try {
          const parsed = JSON.parse(ev.data);
          if (typeof parsed.seq === 'number') seqRef.current = Math.max(seqRef.current, parsed.seq);
          setTasks((prev) => prev.filter((t) => isRunningTask(t)));
        } catch {
          /* ignore */
        }
      };

      const onDocChanged = (ev: MessageEvent) => {
        try {
          const parsed = JSON.parse(ev.data);
          if (typeof parsed.seq === 'number') seqRef.current = Math.max(seqRef.current, parsed.seq);
          const p = String(parsed?.data?.path || '');
          if (!p) return;
          setDocReloadMap((prev) => ({ ...prev, [p]: (prev[p] || 0) + 1 }));
        } catch {
          /* ignore */
        }
      };

      es.addEventListener('task.upsert', onUpsert as EventListener);
      es.addEventListener('task.done', onUpsert as EventListener);
      es.addEventListener('task.chunk', onChunk as EventListener);
      es.addEventListener('task.reasoning', onReasoning as EventListener);
      es.addEventListener('task.steps', onSteps as EventListener);
      es.addEventListener('tasks.cleared', onCleared as EventListener);
      es.addEventListener('doc.changed', onDocChanged as EventListener);
    };

    void connect();
    return () => {
      disposed = true;
      es?.close();
      if (retryTimer !== null) window.clearTimeout(retryTimer);
    };
  }, [hydrate, openDocTabs.join(',')]);

  // Open a specific file tab when requested from an inline chat Git Diff card
  useEffect(() => {
    if (!requestedDoc?.path) return;
    const target = requestedDoc.path;
    setOpenDocTabs((prev) => (prev.includes(target) ? prev : [...prev, target]));
    setActiveTab(`doc:${target}`);
    setDocReloadMap((prev) => ({ ...prev, [target]: (prev[target] || 0) + 1 }));
  }, [requestedDoc]);

  // Hidden (cleared) tasks never count. THIS CHAT keeps only the tasks of the open chat.
  const shownTasks = useMemo(() => tasks.filter((t) => !t.hidden || isRunningTask(t)), [tasks]);
  const chatTasks = useMemo(() => shownTasks.filter((t) => taskInChat(t, activeChatId)), [shownTasks, activeChatId]);
  const visibleTasks = scope === 'chat' ? chatTasks : tasks;

  const runningTasks = useMemo(() => visibleTasks.filter(isRunningTask), [visibleTasks]);
  const finishedTasks = useMemo(
    () => visibleTasks.filter((t) => !isRunningTask(t) && !t.hidden),
    [visibleTasks],
  );

  const totalRunningAll = useMemo(() => tasks.filter(isRunningTask).length, [tasks]);
  useEffect(() => {
    onRunningCountChange(totalRunningAll);
  }, [totalRunningAll, onRunningCountChange]);

  // 1-second duration ticker only while at least one task is running and sidebar is visible
  useEffect(() => {
    if (!open || runningTasks.length === 0) return;
    const t = window.setInterval(() => setNowSec(Date.now() / 1000), 1000);
    return () => window.clearInterval(t);
  }, [open, runningTasks.length]);

  // Drag resize. The chat is a frame of its own: a plain mousemove stops arriving once the pointer is
  // over it, so the edge captures the pointer (and a shield covers the frame as a second guard).
  const saveWidth = useCallback(() => {
    try {
      localStorage.setItem(WIDTH_KEY, String(widthRef.current));
    } catch {
      /* storage may be blocked */
    }
  }, []);
  const resizeTo = useCallback((next: number) => {
    setWidth(Math.min(MAX_WIDTH, Math.max(MIN_WIDTH, Math.round(next))));
    setWide(false);
  }, []);
  const onEdgeDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      /* the shield still covers the frame */
    }
    setDragging(true);
  };
  const onEdgeMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!dragging) return;
    if (e.buttons === 0) {
      setDragging(false); // the button went up outside the window: stop following the pointer
      saveWidth();
      return;
    }
    resizeTo(window.innerWidth - e.clientX);
  };
  const onEdgeUp = () => {
    if (!dragging) return;
    setDragging(false);
    saveWidth();
  };
  const onEdgeKey = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const cur = widthRef.current;
    const next =
      e.key === 'ArrowLeft' ? cur + KEY_STEP : e.key === 'ArrowRight' ? cur - KEY_STEP : e.key === 'Home' ? MIN_WIDTH : e.key === 'End' ? MAX_WIDTH : null;
    if (next === null) return;
    e.preventDefault();
    widthRef.current = Math.min(MAX_WIDTH, Math.max(MIN_WIDTH, next));
    resizeTo(next);
    saveWidth();
  };

  // A card is open while its task runs and closes itself when it ends, unless you opened or closed it.
  const toggleCard = (task: LiveTask) => {
    setExpandedIds((prev) => ({ ...prev, [task.id]: !(prev[task.id] ?? isRunningTask(task)) }));
  };

  // The file search closes on a click outside it, on a click into the chat, and on Escape.
  useEffect(() => {
    if (!pickerOpen) return;
    const close = () => setPickerOpen(false);
    const onPointer = (e: PointerEvent) => {
      if (!actionsRef.current?.contains(e.target as Node)) close();
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') close();
    };
    document.addEventListener('pointerdown', onPointer);
    document.addEventListener('keydown', onKey);
    window.addEventListener('blur', close); // a click in the chat goes to its frame, not to this document
    return () => {
      document.removeEventListener('pointerdown', onPointer);
      document.removeEventListener('keydown', onKey);
      window.removeEventListener('blur', close);
    };
  }, [pickerOpen]);

  const stopTask = useCallback(async (id: string) => {
    try {
      await fetch(`${ATLAS_API_BASE}/api/live/tasks/${encodeURIComponent(id)}/stop`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
    } catch {
      /* ignore */
    }
  }, []);

  // Approve or deny a write tool straight from its LIVE card, without opening the chat.
  // The approval row carries its conversation_id, so match the task's chat; if none matches
  // (older build, or a tool with no chat), fall back to the single pending approval.
  const approveTask = useCallback(async (conversationId: string, approve: boolean) => {
    try {
      const res = await fetch(`${ATLAS_API_BASE}/api/approvals`);
      const data = await res.json();
      const pending: Array<{ id: string; conversation_id?: string }> = (data && data.pending) || [];
      if (!pending.length) return;
      const row =
        pending.find((p) => conversationId && p.conversation_id === conversationId) ||
        (pending.length === 1 ? pending[0] : null);
      if (!row) return;
      await fetch(`${ATLAS_API_BASE}/api/approvals/${encodeURIComponent(row.id)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ decision: approve ? 'approve' : 'deny' }),
      });
    } catch {
      /* ignore */
    }
  }, []);

  const clearFinished = useCallback(async () => {
    try {
      await fetch(`${ATLAS_API_BASE}/api/live/tasks/clear`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      setTasks((prev) => prev.filter(isRunningTask));
    } catch {
      /* ignore */
    }
  }, []);

  const toggleHarness = useCallback(async () => {
    const next = !harnessEnabled;
    setHarnessEnabled(next);
    onHarnessSync(next);
    try {
      await fetch(`${ATLAS_API_BASE}/api/live/harness`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: next }),
      });
    } catch {
      /* ignore */
    }
  }, [harnessEnabled, onHarnessSync]);

  const openDoc = useCallback((path: string) => {
    const clean = path.trim();
    if (!clean) return;
    setOpenDocTabs((prev) => (prev.includes(clean) ? prev : [...prev, clean]));
    setActiveTab(`doc:${clean}`);
    setPickerOpen(false);
    setCustomPath('');
  }, []);

  const closeDocTab = (path: string) => {
    setOpenDocTabs((prev) => prev.filter((p) => p !== path));
    if (activeTab === `doc:${path}`) setActiveTab('background');
  };

  if (!open) return null;

  const activeDocPath = activeTab.startsWith('doc:') ? activeTab.slice(4) : null;
  const activeReplyTab = REPLY_TABS.find((t) => t.id === activeTab)?.id || null;
  const effectiveWidth = wide ? Math.max(width, 540) : width;

  return (
    <>
      {dragging && <div className="ls-drag-shield" aria-hidden="true" />}
      <div
        className={`ls-resizer${dragging ? ' dragging' : ''}`}
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize live inspector sidebar"
        aria-valuemin={MIN_WIDTH}
        aria-valuemax={MAX_WIDTH}
        aria-valuenow={effectiveWidth}
        tabIndex={0}
        title="Drag, or use the left and right arrow keys, to change the width"
        onPointerDown={onEdgeDown}
        onPointerMove={onEdgeMove}
        onPointerUp={onEdgeUp}
        onPointerCancel={onEdgeUp}
        onLostPointerCapture={onEdgeUp}
        onKeyDown={onEdgeKey}
      />
      <aside
        className="ls-rail"
        style={{ width: effectiveWidth }}
        aria-label="Atlas live background tasks and documents"
      >
        <div className="ls-topbar">
          <div className="ls-tabs" role="tablist" aria-label="Live inspector tabs">
            {openDocTabs.map((docPath) => {
              const name = docPath.split('/').pop() || docPath;
              const sel = activeTab === `doc:${docPath}`;
              return (
                <button
                  key={docPath}
                  type="button"
                  role="tab"
                  aria-selected={sel}
                  className={`ls-tab${sel ? ' active' : ''}`}
                  title={docPath}
                  onClick={() => setActiveTab(`doc:${docPath}`)}
                >
                  <FileText size={13} style={{ color: '#34d399', flexShrink: 0 }} />
                  <span className="ls-tab-label">{name}</span>
                  <span
                    className="ls-tab-close"
                    role="button"
                    aria-label={`Close ${name}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      closeDocTab(docPath);
                    }}
                  >
                    <X size={11} />
                  </span>
                </button>
              );
            })}

            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'background'}
              className={`ls-tab${activeTab === 'background' ? ' active' : ''}`}
              onClick={() => setActiveTab('background')}
            >
              <Layers size={13} style={{ flexShrink: 0 }} />
              <span className="ls-tab-label">Background</span>
              {runningTasks.length > 0 && (
                <span style={{ color: '#34d399', fontWeight: 700, fontSize: 10.5 }}>
                  {runningTasks.length}
                </span>
              )}
            </button>

            {REPLY_TABS.map(({ id, label, hint, Icon }) => (
              <button
                key={id}
                type="button"
                role="tab"
                aria-selected={activeTab === id}
                className={`ls-tab${activeTab === id ? ' active' : ''}`}
                title={hint}
                onClick={() => setActiveTab(id)}
              >
                <Icon size={13} style={{ flexShrink: 0 }} />
                <span className="ls-tab-label">{label}</span>
              </button>
            ))}
          </div>

          <div className="ls-actions" ref={actionsRef}>
            <button
              type="button"
              className="ls-icon-btn"
              title="Open live markdown / workspace file"
              aria-label="Open file tab"
              onClick={() => {
                setPickerOpen((v) => !v);
                void hydrate();
              }}
            >
              <Plus size={14} />
            </button>
            <button
              type="button"
              className="ls-icon-btn"
              title="Clear finished tasks"
              aria-label="Clear finished tasks"
              onClick={() => void clearFinished()}
            >
              <Trash2 size={13} />
            </button>
            <button
              type="button"
              className="ls-icon-btn"
              title={wide ? 'Restore sidebar width' : 'Expand sidebar'}
              aria-label={wide ? 'Restore sidebar width' : 'Expand sidebar'}
              onClick={() => setWide((v) => !v)}
            >
              {wide ? <Minimize2 size={13} /> : <Maximize2 size={13} />}
            </button>
            <button
              type="button"
              className="ls-icon-btn"
              title="Hide live sidebar (Ctrl+Shift+L)"
              aria-label="Close live sidebar"
              onClick={onClose}
            >
              <X size={14} />
            </button>

            {pickerOpen && (
              <div className="ls-picker" role="dialog" aria-label="Pin live document">
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    openDoc(customPath);
                  }}
                >
                  <input
                    className="ls-picker-input"
                    value={customPath}
                    onChange={(e) => setCustomPath(e.target.value)}
                    placeholder="Relative path (e.g. progress.md)"
                    autoFocus
                  />
                </form>
                {availableDocs.map((d) => (
                  <button
                    key={d.path}
                    type="button"
                    className="ls-picker-item"
                    onClick={() => openDoc(d.path)}
                  >
                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {d.path}
                    </span>
                    <span style={{ fontSize: 10, color: '#847ca0' }}>
                      {Math.max(1, Math.round(d.size / 1024))}KB
                    </span>
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>

        <div className="ls-subbar">
          <div className="ls-subbar-group">
            <button
              type="button"
              className={`ls-pill-btn${harnessEnabled ? ' on' : ' off'}`}
              title="Toggle Live Sidebar & Inline Diff Harness across all chats"
              onClick={() => void toggleHarness()}
            >
              HARNESS: {harnessEnabled ? 'ON' : 'OFF'}
            </button>
            <div className="ls-scope" role="group" aria-label="Show tasks of">
              <button
                type="button"
                className={`ls-pill-btn${scope === 'chat' ? ' sel' : ''}`}
                aria-pressed={scope === 'chat'}
                title={activeChatId ? `Only the tasks of ${activeChatTitle || 'the open chat'}` : 'Open a chat to see its tasks'}
                onClick={() => setScope('chat')}
              >
                THIS CHAT <span className="ls-count">{chatTasks.length}</span>
              </button>
              <button
                type="button"
                className={`ls-pill-btn${scope === 'all' ? ' sel' : ''}`}
                aria-pressed={scope === 'all'}
                title="Tasks of every chat, and runs started outside a chat"
                onClick={() => setScope('all')}
              >
                ALL CHATS <span className="ls-count">{shownTasks.length}</span>
              </button>
            </div>
          </div>
          <span
            style={{
              color: streamState === 'live' ? '#34d399' : streamState === 'offline' ? '#fb7185' : '#f5b041',
            }}
          >
            ● {streamState === 'live' ? 'LIVE' : streamState === 'offline' ? 'OFFLINE' : 'SYNC…'}
          </span>
        </div>

        {activeDocPath ? (
          <LiveDocTab path={activeDocPath} reloadVersion={docReloadMap[activeDocPath] || 0} />
        ) : activeReplyTab ? (
          <LiveReplyTabs tab={activeReplyTab} tasks={visibleTasks} nowSec={nowSec} onOpenChat={onOpenChat} />
        ) : (
          <div className="ls-scroll">
            {runningTasks.length > 0 && (
              <>
                <div className="ls-section-toggle" style={{ cursor: 'default', color: '#34d399' }}>
                  <span>Running {runningTasks.length}</span>
                </div>
                {runningTasks.map((task) => (
                  <LiveTaskCard
                    key={task.id}
                    task={task}
                    expanded={expandedIds[task.id] ?? isRunningTask(task)}
                    nowSec={nowSec}
                    onToggle={() => toggleCard(task)}
                    onStop={(id) => void stopTask(id)}
                    onApprove={(approve) => void approveTask(task.conversation_id, approve)}
                    onOpenChat={onOpenChat}
                    onOpenDoc={openDoc}
                  />
                ))}
              </>
            )}

            <button
              type="button"
              className="ls-section-toggle"
              aria-expanded={finishedOpen}
              onClick={() => setFinishedOpen((v) => !v)}
            >
              {finishedOpen ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
              <span>Finished {finishedTasks.length}</span>
            </button>

            {finishedOpen &&
              (allFinished ? finishedTasks : finishedTasks.slice(0, FINISHED_PREVIEW)).map((task) => (
                <LiveTaskCard
                  key={task.id}
                  task={task}
                  expanded={expandedIds[task.id] ?? isRunningTask(task)}
                  nowSec={nowSec}
                  onToggle={() => toggleCard(task)}
                  onStop={(id) => void stopTask(id)}
                  onApprove={(approve) => void approveTask(task.conversation_id, approve)}
                  onOpenChat={onOpenChat}
                  onOpenDoc={openDoc}
                />
              ))}

            {finishedOpen && finishedTasks.length > FINISHED_PREVIEW && (
              <button type="button" className="ls-section-toggle" onClick={() => setAllFinished((v) => !v)}>
                {allFinished ? 'Show fewer' : `Show all ${finishedTasks.length}`}
              </button>
            )}

            {runningTasks.length === 0 && finishedTasks.length === 0 && scope === 'chat' && (
              <div className="ls-empty">
                <strong style={{ color: '#ebe6fa' }}>
                  {activeChatId ? 'No tasks for this chat yet.' : 'No chat is open.'}
                </strong>
                <div style={{ marginTop: 4 }}>
                  {activeChatId
                    ? 'Tool runs and replies of this chat show here. Click ALL CHATS to see every task.'
                    : 'Open a chat to see its tasks, or click ALL CHATS.'}
                </div>
              </div>
            )}

            {runningTasks.length === 0 && finishedTasks.length === 0 && scope === 'all' && (
              <div className="ls-empty">
                <strong style={{ color: '#ebe6fa' }}>No live background tasks yet.</strong>
                <div style={{ marginTop: 4 }}>
                  Chat turns, MCP tool writes/diffs, and external PowerShell or Cloud Burst runners stream here in real time.
                </div>
                <code>
                  python tools/atlas_live_wrap.py --title "T4 runner" -- powershell -File rerun_t4.ps1
                </code>
              </div>
            )}
          </div>
        )}
      </aside>
    </>
  );
}
