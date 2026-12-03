import { useEffect, useRef } from 'react';
import { Check, ChevronDown, ChevronRight, Copy, ExternalLink, FileCode2, Square, X } from 'lucide-react';
import { FileDiff, LiveTask, formatDuration } from './types';

function renderUnifiedDiffLines(fileDiff: FileDiff) {
  const raw = String(fileDiff.unified_diff || '');
  const lines = raw ? raw.split('\n') : [];
  let oldLn = 0;
  let newLn = 0;
  const rows: Array<{ cls: string; ln: string; text: string }> = [];

  for (const ln of lines) {
    if (ln.startsWith('--- ') || ln.startsWith('+++ ') || ln.startsWith('diff --git')) continue;
    const m = ln.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
    if (m) {
      oldLn = parseInt(m[1], 10) || 1;
      newLn = parseInt(m[2], 10) || 1;
      rows.push({ cls: 'hunk', ln: '@@', text: ln });
      continue;
    }
    if (ln.startsWith('+')) {
      rows.push({ cls: 'add', ln: newLn > 0 ? String(newLn++) : '+', text: ln.slice(1) });
    } else if (ln.startsWith('-')) {
      rows.push({ cls: 'del', ln: oldLn > 0 ? String(oldLn++) : '-', text: ln.slice(1) });
    } else {
      const displayLn = newLn > 0 ? String(newLn++) : oldLn > 0 ? String(oldLn) : '';
      if (oldLn > 0) oldLn++;
      rows.push({ cls: 'ctx', ln: displayLn, text: ln.startsWith(' ') ? ln.slice(1) : ln });
    }
  }
  return rows;
}

type Props = {
  task: LiveTask;
  expanded: boolean;
  nowSec: number;
  onToggle: (id: string) => void;
  onStop: (id: string) => void;
  onApprove?: (approve: boolean) => void;
  onOpenChat: (conversationId: string) => void;
  onOpenDoc: (path: string) => void;
};

export function LiveTaskCard({
  task,
  expanded,
  nowSec,
  onToggle,
  onStop,
  onApprove,
  onOpenChat,
  onOpenDoc,
}: Props) {
  const outRef = useRef<HTMLPreElement | null>(null);
  const pinnedBottomRef = useRef(true);

  const isRunning =
    task.status === 'running' || task.status === 'queued' || task.status === 'waiting_approval';
  const liveSec = isRunning
    ? Math.max(task.duration_s, nowSec - task.started_at)
    : task.duration_s;

  const statusLabel =
    task.status === 'stopped'
      ? 'Stopped'
      : task.status === 'error'
        ? `Err ${formatDuration(liveSec)}`
        : task.status === 'waiting_approval'
          ? 'Approval'
          : formatDuration(liveSec);

  const durClass = isRunning
    ? 'ls-card-dur live'
    : task.status === 'error'
      ? 'ls-card-dur err'
      : task.status === 'stopped'
        ? 'ls-card-dur stopped'
        : 'ls-card-dur';

  useEffect(() => {
    const el = outRef.current;
    if (!el || !expanded || !pinnedBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [task.output, expanded]);

  const handleOutputScroll = () => {
    const el = outRef.current;
    if (!el) return;
    pinnedBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 28;
  };

  const copyText = (value: string) => {
    void navigator.clipboard?.writeText(value).catch(() => {});
  };

  const diffRows = task.file_diff ? renderUnifiedDiffLines(task.file_diff) : [];

  return (
    <article
      className={`ls-card${isRunning ? ' running' : task.status === 'error' ? ' error' : ''}`}
      data-task-id={task.id}
    >
      <button
        type="button"
        className="ls-card-head"
        aria-expanded={expanded}
        onClick={() => onToggle(task.id)}
      >
        {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
        <span className="ls-card-title" title={task.title}>
          {task.title}
        </span>
        <span className={durClass}>{statusLabel}</span>
      </button>

      {expanded && (
        <div className="ls-card-body">
          <div className="ls-meta-strip">
            <span className={`ls-kind-pill ${task.kind}`}>{task.kind}</span>
            {task.pid != null && <span>pid {task.pid}</span>}
            {task.exit_code != null && <span>rc {task.exit_code}</span>}
            {task.model && <span>{task.model}</span>}
            {task.route && <span>{task.route}</span>}
            <span style={{ flex: 1 }} />
            {task.command && (
              <button
                type="button"
                className="ls-mini-btn"
                title="Copy command"
                onClick={() => copyText(task.command)}
              >
                <Copy size={10} style={{ display: 'inline', verticalAlign: '-1px', marginRight: 3 }} />
                CMD
              </button>
            )}
            {task.conversation_id && (
              <button
                type="button"
                className="ls-mini-btn"
                title="Jump to this chat"
                onClick={() => onOpenChat(task.conversation_id)}
              >
                <ExternalLink size={10} style={{ display: 'inline', verticalAlign: '-1px', marginRight: 3 }} />
                CHAT
              </button>
            )}
            {task.file_diff?.path && (
              <button
                type="button"
                className="ls-mini-btn"
                title="Open live file tab"
                onClick={() => onOpenDoc(task.file_diff!.path)}
              >
                <FileCode2 size={10} style={{ display: 'inline', verticalAlign: '-1px', marginRight: 3 }} />
                FILE
              </button>
            )}
            {task.status === 'waiting_approval' && onApprove && (
              <>
                <button
                  type="button"
                  className="ls-mini-btn"
                  title="Approve this tool call"
                  onClick={() => onApprove(true)}
                >
                  <Check size={10} style={{ display: 'inline', verticalAlign: '-1px', marginRight: 3 }} />
                  APPROVE
                </button>
                <button
                  type="button"
                  className="ls-mini-btn danger"
                  title="Deny this tool call"
                  onClick={() => onApprove(false)}
                >
                  <X size={10} style={{ display: 'inline', verticalAlign: '-1px', marginRight: 3 }} />
                  DENY
                </button>
              </>
            )}
            {isRunning && task.stoppable && (
              <button
                type="button"
                className="ls-mini-btn danger"
                title="Request stop"
                onClick={() => onStop(task.id)}
              >
                <Square size={9} style={{ display: 'inline', verticalAlign: '-1px', marginRight: 3 }} />
                {task.stop_requested ? 'STOPPING…' : 'STOP'}
              </button>
            )}
          </div>

          {task.file_diff ? (
            <div className="ls-diff-box">
              <div className="ls-diff-head">
                <span style={{ flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {task.file_diff.path}
                </span>
                {task.file_diff.added > 0 && (
                  <span style={{ color: '#34d399', fontWeight: 700 }}>+{task.file_diff.added}</span>
                )}
                {task.file_diff.removed > 0 && (
                  <span style={{ color: '#fb7185', fontWeight: 700 }}>-{task.file_diff.removed}</span>
                )}
              </div>
              <div className="ls-diff-scroll">
                {diffRows.map((r, i) => (
                  <div className={`ls-diff-line ${r.cls}`} key={i}>
                    <span className="ln">{r.ln}</span>
                    <span className="tx">{r.text}</span>
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <div className="ls-split">
              {task.command && <pre className="ls-pane cmd">{task.command}</pre>}
              <pre
                ref={outRef}
                onScroll={handleOutputScroll}
                className="ls-pane out"
              >
                {task.output || (isRunning ? 'Waiting for output…' : '(no output)')}
              </pre>
            </div>
          )}
        </div>
      )}
    </article>
  );
}
