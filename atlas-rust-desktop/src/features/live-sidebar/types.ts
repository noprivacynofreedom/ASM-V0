export type FileDiff = {
  path: string;
  display_path: string;
  action: 'created' | 'edited' | 'deleted';
  added: number;
  removed: number;
  unified_diff: string;
  truncated?: boolean;
};

export type LiveTaskStatus =
  | 'queued'
  | 'running'
  | 'waiting_approval'
  | 'done'
  | 'stopped'
  | 'error';

export type LiveTaskKind =
  | 'chat'
  | 'mcp'
  | 'swarm'
  | 'scheduler'
  | 'shell'
  | 'external';

/** One tool call of a chat reply, as it runs. No tool output. */
export type LiveStep = {
  tool: string;
  server: string;
  status: string;
  duration_ms: number | null;
  args: string;
  error: string;
};

export type LiveTask = {
  id: string;
  kind: LiveTaskKind;
  title: string;
  command: string;
  output: string;
  status: LiveTaskStatus;
  exit_code: number | null;
  pid: number | null;
  model: string;
  route: string;
  conversation_id: string;
  chat_title: string;
  started_at: number;
  updated_at: number;
  finished_at: number | null;
  duration_s: number;
  stoppable: boolean;
  stop_requested: boolean;
  file_diff: FileDiff | null;
  tags: string[];
  hidden?: boolean;
  /** Raw model reasoning of a chat reply. Memory of the Live hub only; never saved in the chat. */
  reasoning?: string;
  why?: { goal?: string; approach?: string; decisions?: string } | null;
  next_time?: { checks?: string; failures?: string[] } | null;
  steps?: LiveStep[];
  /** Who really answered. Differs from `model` after a fallback. Known when the reply ends. */
  responder?: string;
};

export type LiveDocMeta = {
  path: string;
  name: string;
  mtime: number;
  size: number;
  pinned?: boolean;
};

export type LiveDocContent = {
  ok: boolean;
  path: string;
  name: string;
  content: string;
  mtime: number;
  size: number;
  truncated?: boolean;
};

export type LiveSnapshot = {
  ok: boolean;
  seq: number;
  running: LiveTask[];
  finished: LiveTask[];
  counts: { running: number; finished: number; total: number };
  docs: LiveDocMeta[];
  harness_enabled?: boolean;
  timestamp: number;
};

export const ATLAS_API_BASE = 'http://127.0.0.1:8090';

export function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (m < 60) return rem > 0 ? `${m}m ${rem}s` : `${m}m`;
  const h = Math.floor(m / 60);
  const remM = m % 60;
  return `${h}h ${remM}m`;
}
