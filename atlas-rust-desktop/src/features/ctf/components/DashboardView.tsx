import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  ArrowLeft,
  Check,
  Copy,
  Play,
  RefreshCw,
  Search,
  ShieldAlert,
  Square,
  Terminal,
  Wrench,
} from 'lucide-react';
import './dashboard.css';
import { HEXSTRIKE_MCP_TOOLS } from '../data/hexstrikeTools';
import { CLIENT_TOOLS, type ClientTool } from '../data/clientTools';
import {
  hexstrike,
  toolStatus,
  type AtlasTool,
  type HexstrikeHealth,
  type JobSummary,
} from '../data/hexstrikeApi';
import { RunPanel, formatElapsed } from './RunPanel';
import type { HexstrikeToolMeta } from '../types';

const ALL = 'All';

export function DashboardView() {
  const [queryText, setQueryText] = useState('');
  const [activeCategory, setActiveCategory] = useState<string>(ALL);
  const [openTool, setOpenTool] = useState<ClientTool | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);

  // Live backend state (via the Rust hexstrike_proxy command).
  const [health, setHealth] = useState<HexstrikeHealth | null>(null);
  const [online, setOnline] = useState<boolean | null>(null);
  const [tools, setTools] = useState<Map<string, AtlasTool> | null>(null);
  const [jobs, setJobs] = useState<JobSummary[]>([]);
  const [jobsStale, setJobsStale] = useState(false); // the last runs poll failed

  // The run window: a new run of `name`, or an existing run when `jobId` is set.
  const [dialog, setDialog] = useState<{ name: string; title: string; jobId: string | null } | null>(
    null
  );
  const closeDialog = useCallback(() => setDialog(null), []);
  const [cancelError, setCancelError] = useState<string | null>(null);

  // Starting the backend from the GUI: Docker (sandboxed) or this PC (no sandbox).
  const [starting, setStarting] = useState(false);
  const [startMsg, setStartMsg] = useState<string | null>(null);
  const [dockerMode, setDockerMode] = useState(true);

  // Per-poller request sequence: a slow response from an earlier poll must not overwrite the
  // state a newer poll already applied.
  const serverSeq = useRef(0);
  const jobsSeq = useRef(0);

  const pollServer = useCallback(async () => {
    const seq = ++serverSeq.current;
    try {
      const h = await hexstrike.health();
      if (seq !== serverSeq.current) return;
      setHealth(h);
      setOnline(true);
    } catch {
      if (seq !== serverSeq.current) return;
      setOnline(false);
      setHealth(null);
      setTools(null);
      return;
    }
    try {
      const list = await hexstrike.tools();
      if (seq !== serverSeq.current) return;
      setTools(new Map(list.tools.map((t) => [t.name, t])));
    } catch {
      // A server not started by Atlas has no /atlas routes.
      if (seq !== serverSeq.current) return;
      setTools(null);
    }
  }, []);

  const pollJobs = useCallback(async () => {
    const seq = ++jobsSeq.current;
    try {
      const list = (await hexstrike.jobs()).jobs;
      if (seq !== jobsSeq.current) return;
      setJobs(list);
      setJobsStale(false);
    } catch {
      // Keep the last successful list on a transient failure; the next good poll replaces it.
      if (seq === jobsSeq.current) setJobsStale(true);
    }
  }, []);

  const activeCount = jobs.filter((j) => j.state === 'running').length;

  // Poll while the page is visible: the server slowly, the runs faster while one is active.
  useEffect(() => {
    void pollServer();
    const t = window.setInterval(() => {
      if (!document.hidden) void pollServer();
    }, 10000);
    return () => window.clearInterval(t);
  }, [pollServer]);

  useEffect(() => {
    void pollJobs();
    const t = window.setInterval(() => {
      if (!document.hidden) void pollJobs();
    }, activeCount ? 1500 : 6000);
    return () => window.clearInterval(t);
  }, [pollJobs, activeCount]);

  const refresh = () => {
    void pollServer();
    void pollJobs();
  };

  // Start the HexStrike server from the GUI, then poll until it answers (Docker can take minutes).
  // The Rust command watches the child ~2s and rejects with the real reason on an immediate crash.
  const startServer = async (docker: boolean) => {
    setStarting(true);
    setStartMsg(null);
    try {
      setStartMsg(await hexstrike.startServer(docker));
    } catch (e) {
      setStartMsg(String(e));
      setStarting(false);
      return;
    }
    const until = Date.now() + 5 * 60_000;
    const tick = async () => {
      try {
        await hexstrike.health();
        setStarting(false);
        setStartMsg(null);
        refresh();
      } catch {
        if (Date.now() < until) window.setTimeout(tick, 3000);
        else {
          setStarting(false);
          setStartMsg('HexStrike did not answer within 5 minutes. Read the log named above.');
        }
      }
    };
    window.setTimeout(tick, 3000);
  };

  const categories = useMemo(() => {
    const set = new Set<string>();
    for (const t of CLIENT_TOOLS) set.add(t.category);
    for (const t of HEXSTRIKE_MCP_TOOLS) set.add(t.category);
    return [
      ALL,
      ...Array.from(set).sort((a, b) =>
        a === 'Interactive' ? -1 : b === 'Interactive' ? 1 : a.localeCompare(b)
      ),
    ];
  }, []);

  const needle = queryText.trim().toLowerCase();

  const clientMatches = useMemo(
    () =>
      CLIENT_TOOLS.filter((t) => {
        if (activeCategory !== ALL && activeCategory !== t.category) return false;
        if (!needle) return true;
        return (
          t.name.toLowerCase().includes(needle) ||
          t.description.toLowerCase().includes(needle) ||
          t.category.toLowerCase().includes(needle)
        );
      }),
    [activeCategory, needle]
  );

  const mcpMatches = useMemo(
    () =>
      HEXSTRIKE_MCP_TOOLS.filter((t) => {
        if (activeCategory !== ALL && activeCategory !== t.category) return false;
        if (!needle) return true;
        return (
          t.name.toLowerCase().includes(needle) ||
          t.description.toLowerCase().includes(needle) ||
          t.mcpTool.toLowerCase().includes(needle) ||
          t.category.toLowerCase().includes(needle)
        );
      }),
    [activeCategory, needle]
  );

  const copy = async (id: string, value: string) => {
    try {
      await navigator.clipboard.writeText(value);
      setCopiedId(id);
      window.setTimeout(() => setCopiedId((c) => (c === id ? null : c)), 1500);
    } catch {
      /* clipboard unavailable */
    }
  };

  const cancel = async (id: string) => {
    try {
      await hexstrike.cancelJob(id);
      setCancelError(null);
    } catch (err) {
      setCancelError(
        'Could not stop the run — ' +
          (err instanceof Error ? err.message : 'try again.') +
          ' The list below shows its latest state.'
      );
    }
    void pollJobs();
  };

  const readyCount = tools
    ? HEXSTRIKE_MCP_TOOLS.filter((t) => {
        const info = tools.get(t.mcpTool);
        return info && toolStatus(info).kind === 'ready';
      }).length
    : null;

  const totalShown = clientMatches.length + mcpMatches.length;

  // Interactive client-tool panel.
  if (openTool) {
    return (
      <div className="hx-dash">
        <button type="button" className="hx-link" onClick={() => setOpenTool(null)}>
          <ArrowLeft size={13} /> Back to arsenal
        </button>
        <div className="hx-panel-title">
          <h2>
            <Wrench size={14} /> {openTool.name}
          </h2>
        </div>
        {openTool.render()}
      </div>
    );
  }

  return (
    <div className="hx-dash">
      {/* Header */}
      <div className="hx-head">
        <div>
          <div className="hx-eyebrow">HexStrike AI · Offensive Tooling</div>
          <h1 className="hx-h1">HexStrike Arsenal</h1>
          <p className="hx-sub">
            {HEXSTRIKE_MCP_TOOLS.length} tools · {CLIENT_TOOLS.length} interactive · showing {totalShown}
          </p>
        </div>
        <div className={`hx-banner${online === false ? ' warn' : ''}`}>
          <ShieldAlert size={14} />
          <span>
            {online === false
              ? starting
                ? 'Starting HexStrike…'
                : 'HexStrike backend offline. Catalog is read-only.'
              : online && !tools
                ? 'Loading the tool list. If this stays, restart HexStrike with the Atlas launcher.'
                : 'Authorized vulnerability analysts only. Live dispatch requires scope approval.'}
          </span>
          {online === false && (
            <span className="hx-start">
              <span className="hx-toggle" role="group" aria-label="HexStrike sandbox mode">
                <button
                  type="button"
                  className={`hx-seg${dockerMode ? ' on' : ''}`}
                  aria-pressed={dockerMode}
                  disabled={starting}
                  onClick={() => setDockerMode(true)}
                  title="Run the tools in a sandboxed Kali container (safer; needs Docker Desktop)"
                >
                  Docker
                </button>
                <button
                  type="button"
                  className={`hx-seg${!dockerMode ? ' on' : ''}`}
                  aria-pressed={!dockerMode}
                  disabled={starting}
                  onClick={() => setDockerMode(false)}
                  title="Run the tools installed on this PC (no sandbox)"
                >
                  This PC
                </button>
              </span>
              <button
                type="button"
                className="hx-btn primary"
                disabled={starting}
                onClick={() => void startServer(dockerMode)}
                title={
                  dockerMode
                    ? 'Start the sandboxed Kali backend'
                    : "Start the backend with this PC's tools (no sandbox)"
                }
              >
                {starting ? 'Starting…' : 'Start backend'}
              </button>
            </span>
          )}
          {startMsg && (
            <span className="hx-start-msg" role="status">
              {startMsg}
            </span>
          )}
        </div>
      </div>

      {/* Service health & telemetry */}
      <div className="hx-summary">
        <div className="hx-tile">
          <small>Backend</small>
          <strong>
            <span className={`hx-dot ${online ? 'on' : online === false ? '' : 'warn'}`} />
            {online == null ? 'Checking…' : online ? 'ONLINE' : 'OFFLINE'}
          </strong>
          <span>{health ? `v${health.version}` : 'HexStrike AI · :8888'}</span>
        </div>
        <div className="hx-tile">
          <small>Tools ready</small>
          <strong className="cy">
            {readyCount != null ? `${readyCount}/${HEXSTRIKE_MCP_TOOLS.length}` : '—'}
          </strong>
          <span>all programs installed</span>
        </div>
        <div className="hx-tile">
          <small>Running now</small>
          <strong className="cy">{online ? activeCount : '—'}</strong>
          <span>live runs</span>
        </div>
        <div className="hx-tile">
          <small>Uptime</small>
          <strong>{health?.uptime != null ? `${Math.floor(health.uptime / 60)}m` : '—'}</strong>
          <span>since server start</span>
        </div>
      </div>

      {/* Controls */}
      <div className="hx-controls">
        <div className="hx-search">
          <Search size={15} />
          <input
            type="text"
            value={queryText}
            onChange={(e) => setQueryText(e.target.value)}
            placeholder="Search tools by name, purpose, or MCP id…"
            aria-label="Search hexstrike tools"
          />
        </div>
      </div>
      <div className="hx-chips" role="group" aria-label="Filter by category">
        {categories.map((cat) => (
          <button
            key={cat}
            type="button"
            aria-pressed={activeCategory === cat}
            className={`hx-chip${activeCategory === cat ? ' on' : ''}`}
            onClick={() => setActiveCategory(cat)}
          >
            {cat}
          </button>
        ))}
      </div>

      {/* Catalog */}
      {totalShown === 0 ? (
        <p className="hx-empty">No tools match “{queryText}”.</p>
      ) : (
        <div className="hx-grid">
          {clientMatches.map((tool) => (
            <button
              key={tool.id}
              type="button"
              className="hx-card interactive"
              onClick={() => setOpenTool(tool)}
            >
              <div className="hx-card-top">
                <span className="hx-card-name">
                  <Wrench size={12} /> {tool.name}
                </span>
                <span className="hx-cat">Interactive</span>
              </div>
              <p className="hx-desc">{tool.description}</p>
              <span className="hx-open">Open tool →</span>
            </button>
          ))}

          {mcpMatches.map((tool: HexstrikeToolMeta) => {
            const info = tools?.get(tool.mcpTool);
            const status = info ? toolStatus(info) : null;
            return (
              <article key={tool.id} className="hx-card">
                <div className="hx-card-top">
                  <span className="hx-card-name">{tool.name}</span>
                  <span className="hx-cat">{tool.category}</span>
                </div>
                <p className="hx-desc">{tool.description}</p>
                {status && (
                  <span className={`hx-avail ${status.kind}`}>
                    <span
                      className={`hx-dot ${status.kind === 'ready' ? 'on' : status.kind === 'partial' ? 'warn' : ''}`}
                    />
                    {status.label}
                  </span>
                )}
                <div className="hx-card-foot">
                  <code className="hx-mcpid">
                    <Terminal size={11} /> {tool.mcpTool}
                  </code>
                  <div style={{ display: 'flex', gap: 10, flex: 'none' }}>
                    <button
                      type="button"
                      className="hx-link"
                      onClick={() => void copy(tool.id, tool.mcpTool)}
                      aria-label={`Copy MCP id ${tool.mcpTool}`}
                    >
                      {copiedId === tool.id ? <Check size={12} /> : <Copy size={12} />}
                      {copiedId === tool.id ? 'Copied' : 'Copy'}
                    </button>
                    <button
                      type="button"
                      className="hx-run"
                      onClick={() =>
                        setDialog({ name: tool.mcpTool, title: tool.name, jobId: null })
                      }
                      disabled={!status || status.kind === 'blocked'}
                      title={
                        status
                          ? status.kind === 'blocked'
                            ? status.label
                            : 'Dispatch with scope approval'
                          : 'Backend offline'
                      }
                    >
                      <Play size={11} /> Run
                    </button>
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}

      {/* Runs */}
      <div className="hx-panel">
        <div className="hx-panel-title">
          <h2>
            <Activity size={14} /> Runs {online ? `(${activeCount} running)` : ''}
          </h2>
          <button type="button" className="hx-link" onClick={refresh}>
            <RefreshCw size={12} /> Refresh
          </button>
        </div>
        {cancelError && (
          <p className="hx-empty" role="alert" style={{ color: '#ff8299' }}>{cancelError}</p>
        )}
        {online && jobsStale && (
          <p className="hx-empty" role="status">
            {jobs.length === 0
              ? 'Could not load the runs. Trying again.'
              : 'Could not refresh. This list may be out of date.'}
          </p>
        )}
        {!online ? (
          <p className="hx-empty">Backend offline — start the HexStrike server to see runs.</p>
        ) : jobs.length === 0 ? (
          !jobsStale && <p className="hx-empty">No runs since the server started.</p>
        ) : (
          <div>
            {jobs.map((job) => (
              <div className="hx-proc" key={job.id}>
                <span className={`hx-state ${job.state}`}>{job.state}</span>
                <button
                  type="button"
                  className="hx-link cmd"
                  title={job.command || job.tool}
                  onClick={() => setDialog({ name: job.tool, title: job.tool, jobId: job.id })}
                >
                  {job.tool}
                  {job.command ? ` · ${job.command}` : ''}
                </button>
                <span className="st">{formatElapsed(job.elapsed)}</span>
                <span className="st">
                  {job.state !== 'running' && job.exit_code != null ? `exit ${job.exit_code}` : ''}
                </span>
                {job.state === 'running' ? (
                  <button type="button" className="hx-kill" onClick={() => void cancel(job.id)}>
                    <Square size={9} /> Cancel
                  </button>
                ) : (
                  <span />
                )}
              </div>
            ))}
          </div>
        )}
      </div>

      {dialog && (
        <RunPanel
          key={dialog.jobId ?? dialog.name}
          tool={tools?.get(dialog.name) ?? null}
          title={dialog.title}
          jobId={dialog.jobId}
          lookupTool={(name) => tools?.get(name) ?? null}
          onClose={closeDialog}
          onChange={pollJobs}
        />
      )}
    </div>
  );
}
