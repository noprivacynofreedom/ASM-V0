import { invoke } from '@tauri-apps/api/core';

// Client for the local HexStrike AI server (default 127.0.0.1:8888). The server sends
// no CORS headers, so the WebView cannot call it directly — every request is routed
// through the Rust `hexstrike_proxy` command (server-side fetch). If that command is
// not present (older build) or the server is down, calls reject and the UI shows offline.
// The /atlas/* routes come from tools/hexstrike/atlas_jobs.py.

export interface HexstrikeHealth {
  status: string;
  version: string;
  uptime?: number;
}

export interface ToolInput {
  type?: string;
  default?: unknown;
}

export interface AtlasTool {
  name: string;
  description: string;
  input: { properties: Record<string, ToolInput>; required: string[] };
  programs: string[];
  missing: string[];
  broken: string | null;
}

export type JobState = 'running' | 'succeeded' | 'failed' | 'cancelled';

export interface JobSummary {
  id: string;
  tool: string;
  state: JobState;
  cancel_requested: boolean;
  elapsed: number;
  started: number;
  command: string | null;
  commands_run: number;
  exit_code: number | null;
  timed_out: boolean;
  /** How many distinct addresses this run's traffic reached. */
  touched: number;
  outside_scope: number;
}

/** One line in the live console. */
export interface FeedEvent {
  seq: number;
  at: number;
  kind: 'run' | 'command' | 'target' | 'found' | 'process' | 'scope' | 'end';
  text: string;
}

/** One address a run's traffic reached. */
export interface Target {
  ip: string;
  name: string | null;
  note: string;
  status: 'in' | 'out' | 'unscoped' | 'infra';
  ports: string[];
  port_count: number;
  sent: number;
  received: number;
  bytes_sent: number;
  first: number;
  last: number;
}

export interface ActivityView {
  touched: number;
  outside_scope: number;
  answered: number;
  /** "packets" (full capture, container) or "sockets" (sampled, bare PC). */
  source: 'packets' | 'sockets';
  source_detail: string;
  scope: string[];
  unresolved: string[];
  targets_hidden: number;
  targets: Target[];
}

/** One thing the driver pulled out of a run's output. Shape depends on `kind`. */
export interface Finding {
  kind: 'open_port' | 'vuln' | 'path' | 'url' | 'host' | 'ip' | 'email' | 'hash';
  label: string;
  host?: string;
  port?: number;
  proto?: string;
  service?: string;
  id?: string;
  severity?: 'info' | 'low' | 'medium' | 'high' | 'critical';
  url?: string;
  path?: string;
  status?: number;
  value?: string;
}

/** A next tool to run, already filled in from a finding. */
export interface Suggestion {
  tool: string;
  args: Record<string, unknown>;
  reason: string;
  confidence: 'high' | 'medium' | 'low';
  /** The value (url/host) this step acts on. */
  on: string;
}

/** The guided-driver payload a finished run carries. */
export interface DriverAnalysis {
  summary: string;
  findings: Finding[];
  suggestions: Suggestion[];
}

export interface JobDetail extends JobSummary {
  /** Only what the running program printed itself. null = it reports no progress. */
  percent: number | null;
  output: string;
  output_lines: number;
  output_truncated: boolean;
  result: string | null;
  error: string | null;
  scope: string[];
  activity: ActivityView;
  events: FeedEvent[];
  /** Present only once the run has finished. */
  analysis?: DriverAnalysis;
}


async function proxy<T>(method: 'GET' | 'POST', path: string, body?: unknown): Promise<T> {
  return invoke<T>('hexstrike_proxy', { method, path, body: body ?? null });
}

export const hexstrike = {
  health: () => proxy<HexstrikeHealth>('GET', '/health'),
  tools: () => proxy<{ tools: AtlasTool[] }>('GET', '/atlas/tools'),
  jobs: () => proxy<{ jobs: JobSummary[] }>('GET', '/atlas/jobs'),
  job: (id: string) => proxy<JobDetail>('GET', `/atlas/jobs/${id}`),
  startJob: (
    tool: string,
    args: Record<string, unknown>,
    scope: string[] = [],
    stopOutOfScope = false
  ) =>
    proxy<JobDetail>('POST', '/atlas/jobs', {
      tool,
      args,
      scope,
      stop_out_of_scope: stopOutOfScope,
    }),
  cancelJob: (id: string) => proxy<JobDetail>('POST', `/atlas/jobs/${id}/cancel`, {}),
  /** Start tools/hexstrike/hexstrike_serve.py in the background (Rust `hexstrike_start`). */
  startServer: (docker: boolean) => invoke<string>('hexstrike_start', { docker }),
};

export type ToolStatus = { kind: 'ready' | 'partial' | 'blocked'; label: string };

export function toolStatus(tool: AtlasTool): ToolStatus {
  if (tool.broken) return { kind: 'blocked', label: tool.broken };
  if (tool.missing.length === 0) return { kind: 'ready', label: 'ready' };
  const label = `not installed: ${tool.missing.join(', ')}`;
  // With several programs, some inputs may still work without the missing one.
  return { kind: tool.missing.length === tool.programs.length ? 'blocked' : 'partial', label };
}
