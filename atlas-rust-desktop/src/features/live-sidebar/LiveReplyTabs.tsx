import { useEffect, useMemo, useRef, useState } from 'react';
import { LiveStep, LiveTask, formatDuration } from './types';

export type ReplyTabId = 'thinking' | 'why' | 'next';

type Props = {
  tab: ReplyTabId;
  /** Tasks already filtered by the sidebar scope switch (All chats / This chat). */
  tasks: LiveTask[];
  /** Ticks once a second while something runs. */
  nowSec: number;
  onOpenChat: (conversationId: string) => void;
};

function isRunning(t: LiveTask): boolean {
  return t.status === 'running' || t.status === 'queued' || t.status === 'waiting_approval';
}

/** Chat replies only, newest first. Tool, swarm and script tasks have no reasoning or summary. */
export function replyTasks(tasks: LiveTask[]): LiveTask[] {
  return tasks
    .filter((t) => t.kind === 'chat' && !t.hidden)
    .slice()
    .sort((a, b) => b.started_at - a.started_at);
}

/** The reply a tab shows: the one the user picked, else the newest (the list is newest first). */
export function pickReply(replies: LiveTask[], pickedId: string | null): LiveTask | null {
  if (pickedId) {
    const picked = replies.find((t) => t.id === pickedId);
    if (picked) return picked;
  }
  return replies[0] || null;
}

function replyLabel(t: LiveTask): string {
  const time = new Date(t.started_at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  const state = isRunning(t) ? 'running' : t.status;
  return `${time} · ${state} · ${t.title}`;
}

const FAILED_STEPS = ['FAILED', 'ERROR', 'TIMEOUT', 'DENIED'];

function stepState(step: LiveStep): 'run' | 'wait' | 'error' | 'ok' {
  if (step.status === 'RUNNING') return 'run';
  if (step.status === 'WAITING_APPROVAL') return 'wait';
  return FAILED_STEPS.includes(step.status) ? 'error' : 'ok';
}

const STEP_WORD = { run: 'running', wait: 'needs approval', error: 'failed', ok: 'done' } as const;

/** The command of a chat task is "[model]" or "[model @ machine]", then what you asked. */
export function parseCommand(command: string): { model: string; machine: string; asked: string } {
  const [first = '', ...rest] = (command || '').split('\n');
  const match = first.match(/^\[(.*?)(?: @ (.*))?\]$/);
  return match
    ? { model: match[1], machine: match[2] || '', asked: rest.join('\n').trim() }
    : { model: '', machine: '', asked: (command || '').trim() };
}

/** What a running reply is doing at this moment, from what has arrived so far. */
export function nowLine(t: LiveTask): string {
  const steps = t.steps || [];
  const waiting = steps.find((s) => stepState(s) === 'wait');
  if (waiting) return `Waiting for your approval: ${waiting.tool}`;
  const running = steps.find((s) => stepState(s) === 'run');
  if (running) return `Running tool: ${running.tool}`;
  if (t.output) return 'Writing the answer';
  if (t.reasoning) return 'Thinking';
  if (steps.length) return 'Reading the tool results';
  return 'Waiting for the first words from the model';
}

function StepList({ steps }: { steps: LiveStep[] }) {
  return (
    <ol className="ls-steps">
      {steps.map((s, i) => {
        const state = stepState(s);
        return (
          <li key={i} className={state}>
            <span className="name" title={s.args || s.tool}>
              {s.tool}
              {s.args ? <em> {s.args}</em> : null}
            </span>
            <span className="state">
              {STEP_WORD[state]}
              {state !== 'run' && s.duration_ms != null ? ` ${Math.round(s.duration_ms)} ms` : ''}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

export function LiveReplyTabs({ tab, tasks, nowSec, onOpenChat }: Props) {
  const replies = useMemo(() => replyTasks(tasks), [tasks]);
  const [pickedId, setPickedId] = useState<string | null>(null);
  const reply = pickReply(replies, pickedId);
  const boxRef = useRef<HTMLPreElement | null>(null);
  const stickRef = useRef(true);

  // A picked reply that is gone (cleared) falls back to "follow the newest".
  useEffect(() => {
    if (pickedId && !replies.some((t) => t.id === pickedId)) setPickedId(null);
  }, [pickedId, replies]);

  // Follow new reasoning text only while the reader is at the bottom of the box. Never moves focus.
  const reasoning = reply?.reasoning || '';
  useEffect(() => {
    const box = boxRef.current;
    if (box && stickRef.current) box.scrollTop = box.scrollHeight;
  }, [reasoning, reply?.id, tab]);

  if (!reply) {
    return (
      <div className="ls-scroll" role="tabpanel" aria-label="Reply details">
        <div className="ls-empty">
          <strong style={{ color: '#ebe6fa' }}>No reply yet.</strong>
          <div style={{ marginTop: 4 }}>Send a message with HARNESS on. The reply then shows here.</div>
        </div>
      </div>
    );
  }

  const running = isRunning(reply);
  const why = reply.why || null;
  const next = reply.next_time || null;
  const steps = reply.steps || [];
  const sent = parseCommand(reply.command);
  const elapsed = formatDuration(running ? Math.max(reply.duration_s, nowSec - reply.started_at) : reply.duration_s);
  const errorLine = (reply.output.match(/\[error\] [^\n]*/g) || []).pop()?.slice(8) || '';
  const problems = [...(next?.failures || [])];
  if (!next?.failures?.length) {
    for (const s of steps) if (stepState(s) === 'error') problems.push(`${s.tool} failed${s.error ? `: ${s.error}` : ''}`);
  }
  if (errorLine) problems.push(errorLine);
  const result = running
    ? `Still running (${elapsed}). ${nowLine(reply)}.`
    : `${reply.status === 'done' ? 'Finished' : reply.status === 'stopped' ? 'Stopped' : 'Failed'} after ${elapsed}.`;

  return (
    <div className="ls-reply" role="tabpanel" aria-label={`${tab === 'next' ? 'Next time' : tab} for the selected reply`}>
      <div className="ls-reply-head">
        <label className="ls-reply-pick">
          <span className="ls-sr-only">Reply to show</span>
          <select
            value={pickedId && replies.some((t) => t.id === pickedId) ? pickedId : ''}
            onChange={(e) => setPickedId(e.target.value || null)}
          >
            <option value="">Newest reply (follow)</option>
            {replies.map((t) => (
              <option key={t.id} value={t.id}>
                {replyLabel(t)}
              </option>
            ))}
          </select>
        </label>
        <div className="ls-reply-meta">
          <span className={`ls-reply-state ${running ? 'run' : reply.status}`}>
            {running ? 'RUNNING' : reply.status.toUpperCase()}
          </span>
          <span>{reply.model || 'model'}</span>
          <span>{elapsed}</span>
          {reply.conversation_id && (
            <button type="button" className="ls-reply-link" onClick={() => onOpenChat(reply.conversation_id)}>
              {reply.chat_title || 'Open chat'}
            </button>
          )}
        </div>
      </div>

      {tab === 'thinking' && (running || steps.length > 0) && (
        <div className="ls-reply-now">
          {running && (
            <div className="ls-reply-activity" role="status">
              {nowLine(reply)}
            </div>
          )}
          {steps.length > 0 && <StepList steps={steps} />}
        </div>
      )}

      {tab === 'thinking' &&
        (reasoning ? (
          <pre
            ref={boxRef}
            className="ls-reply-thinking"
            tabIndex={0}
            aria-label="Model reasoning for this reply"
            onScroll={(e) => {
              const el = e.currentTarget;
              stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
            }}
          >
            {reasoning}
          </pre>
        ) : (
          <div className="ls-reply-body">
            <div className="ls-empty">
              {running
                ? 'No reasoning text yet. It shows here as soon as the model sends it. Some models send none.'
                : 'This model sent no reasoning text for this reply.'}
            </div>
          </div>
        ))}

      {tab === 'thinking' && reasoning && (
        <div className="ls-reply-note">Shown here only. Not saved in the chat. Not sent back to a model.</div>
      )}

      {tab === 'why' && (
        <div className="ls-reply-body">
          <dl className="ls-reply-facts">
            <dt>Asked</dt>
            <dd>{sent.asked || reply.title}</dd>
            <dt>Answered by</dt>
            <dd>
              {reply.responder
                ? reply.responder
                : reply.route === 'cloud'
                  ? `Not known ${running ? 'yet' : 'for this reply'}. You asked for ${sent.model || reply.model || 'a model'}.`
                  : `${sent.model || reply.model || 'model'}${sent.machine ? ` on ${sent.machine}` : ''}`}
            </dd>
            <dt>Tool steps</dt>
            <dd>{steps.length ? <StepList steps={steps} /> : running ? 'None so far.' : 'No tool was used.'}</dd>
            {why?.goal && (
              <>
                <dt>Goal</dt>
                <dd>{why.goal}</dd>
              </>
            )}
            {why?.approach && (
              <>
                <dt>Approach</dt>
                <dd>{why.approach}</dd>
              </>
            )}
            {why?.decisions && (
              <>
                <dt>Decisions</dt>
                <dd>{why.decisions}</dd>
              </>
            )}
          </dl>
          {!why && !running && (
            <div className="ls-reply-hint">The model wrote no goal or approach of its own for this reply.</div>
          )}
        </div>
      )}

      {tab === 'next' && (
        <div className="ls-reply-body">
          <dl className="ls-reply-facts">
            <dt>Result</dt>
            <dd>{result}</dd>
            <dt className={problems.length ? 'warn' : undefined}>Problems</dt>
            <dd>
              {problems.length ? (
                <ul>
                  {problems.map((line, i) => (
                    <li key={i}>{line}</li>
                  ))}
                </ul>
              ) : (
                `None recorded${steps.length ? ` in ${steps.length} tool ${steps.length === 1 ? 'step' : 'steps'}` : ''}.`
              )}
            </dd>
            {next?.checks && (
              <>
                <dt>Checks / evidence</dt>
                <dd>{next.checks}</dd>
              </>
            )}
          </dl>
        </div>
      )}
    </div>
  );
}
