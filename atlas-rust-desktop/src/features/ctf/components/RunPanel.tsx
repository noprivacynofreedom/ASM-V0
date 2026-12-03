import React, { useEffect, useRef, useState } from 'react';
import {
  hexstrike,
  type AtlasTool,
  type DriverAnalysis,
  type FeedEvent,
  type Finding,
  type JobDetail,
  type Suggestion,
  type Target,
  type ToolInput,
} from '../data/hexstrikeApi';

const LONG_TEXT = new Set(['command', 'script', 'content', 'code', 'data', 'payload']);

function initialText(spec: ToolInput): string | boolean {
  if (spec.type === 'boolean') return spec.default === true;
  if (spec.default == null) return '';
  return typeof spec.default === 'object' ? JSON.stringify(spec.default) : String(spec.default);
}

/** Form state for a tool, with any pre-filled args (from a driver suggestion) laid over the defaults. */
function valuesFrom(tool: AtlasTool, prefill: Record<string, unknown> = {}) {
  return Object.fromEntries(
    Object.entries(tool.input.properties).map(([name, spec]) => {
      if (name in prefill) {
        const given = prefill[name];
        if (typeof given === 'boolean') return [name, given];
        return [name, typeof given === 'object' ? JSON.stringify(given) : String(given)];
      }
      return [name, initialText(spec)];
    })
  );
}

// Only required inputs and changed ones are sent, so HexStrike keeps its own defaults.
function readArgs(tool: AtlasTool, values: Record<string, string | boolean>) {
  const args: Record<string, unknown> = {};
  for (const [name, spec] of Object.entries(tool.input.properties)) {
    const value = values[name];
    const required = tool.input.required.includes(name);
    if (!required && value === initialText(spec)) continue;
    if (typeof value === 'boolean') args[name] = value;
    else if (value.trim() === '') continue;
    else if (spec.type === 'integer' || spec.type === 'number') args[name] = Number(value);
    else if (spec.type === 'object' || spec.type === 'array') {
      try {
        args[name] = JSON.parse(value);
      } catch {
        throw new Error(`${name} must be valid JSON.`);
      }
    } else args[name] = value;
  }
  return args;
}

export function formatElapsed(seconds: number): string {
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  return `${Math.floor(seconds / 60)}m ${Math.floor(seconds % 60)}s`;
}

function prettyTool(name: string): string {
  return name.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

const EVENT_LABEL: Record<FeedEvent['kind'], string> = {
  run: 'start',
  command: 'cmd',
  target: 'net',
  found: 'found',
  process: 'proc',
  scope: 'scope',
  end: 'end',
};

function Console({ events }: { events: FeedEvent[] }) {
  const box = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  useEffect(() => {
    if (follow.current && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [events]);
  return (
    <div
      ref={box}
      className="hx-console"
      role="log"
      aria-label="Live activity"
      tabIndex={0}
      onScroll={(e) => {
        const el = e.currentTarget;
        follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 8;
      }}
    >
      {events.map((e) => (
        <div key={e.seq} className={`hx-line ${e.kind}`}>
          <span className="hx-line-kind">{EVENT_LABEL[e.kind]}</span>
          <span className="hx-line-text">{e.text}</span>
        </div>
      ))}
    </div>
  );
}

function TargetsTable({ targets, hidden }: { targets: Target[]; hidden: number }) {
  if (targets.length === 0) return null;
  return (
    <div className="hx-targets">
      <table>
        <thead>
          <tr>
            <th>Address</th>
            <th>Scope</th>
            <th>Ports</th>
            <th>Sent</th>
            <th>Back</th>
          </tr>
        </thead>
        <tbody>
          {targets.map((t) => (
            <tr key={t.ip} className={t.status === 'out' ? 'out' : ''}>
              <td>
                <span className="hx-ip">{t.ip}</span>
                <span className="hx-note">{t.name || t.note}</span>
              </td>
              <td>
                <span className={`hx-scope-tag ${t.status}`}>
                  {t.status === 'in'
                    ? 'in scope'
                    : t.status === 'out'
                      ? 'OUTSIDE'
                      : t.status === 'infra'
                        ? 'infrastructure'
                        : 'no scope set'}
                </span>
              </td>
              <td className="hx-ports" title={t.ports.join(' ')}>
                {t.ports.slice(0, 6).join(' ') || '—'}
                {t.port_count > 6 ? ` +${t.port_count - 6}` : ''}
              </td>
              <td>{t.sent}</td>
              <td>{t.received}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {hidden > 0 && <p className="hx-job-note">+{hidden} more addresses not shown.</p>}
    </div>
  );
}

// ---- guided driver: what the run found, rendered natively, and the next steps -------------

function FindingsPanel({ findings }: { findings: Finding[] }) {
  const ports = findings.filter((f) => f.kind === 'open_port');
  const vulns = findings.filter((f) => f.kind === 'vuln');
  const paths = findings.filter((f) => f.kind === 'path');
  const hosts = findings.filter((f) => f.kind === 'host');
  const urls = findings.filter((f) => f.kind === 'url');
  const loose = findings.filter((f) => ['email', 'hash', 'ip'].includes(f.kind));
  if (findings.length === 0) return null;

  return (
    <div className="hx-findings">
      {ports.length > 0 && (
        <div className="hx-find-group">
          <h5>Open ports ({ports.length})</h5>
          <table className="hx-find-ports">
            <tbody>
              {ports.map((f, i) => (
                <tr key={i}>
                  <td className="hx-port">{f.port}/{f.proto}</td>
                  <td className="hx-svc">{f.service}</td>
                  <td className="hx-note">{f.host}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {vulns.length > 0 && (
        <div className="hx-find-group">
          <h5>Findings ({vulns.length})</h5>
          <ul className="hx-find-list">
            {vulns.map((f, i) => (
              <li key={i}>
                <span className={`hx-sev ${f.severity}`}>{f.severity}</span>
                <span className="hx-find-id">{f.id}</span>
                <span className="hx-note">{f.url}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
      {paths.length > 0 && (
        <div className="hx-find-group">
          <h5>Discovered paths ({paths.length})</h5>
          <ul className="hx-find-list">
            {paths.slice(0, 40).map((f, i) => (
              <li key={i}>
                <span className={`hx-status s${Math.floor((f.status ?? 0) / 100)}`}>{f.status}</span>
                <span className="hx-find-id">{f.url || f.path}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
      {hosts.length > 0 && (
        <div className="hx-find-group">
          <h5>Hosts ({hosts.length})</h5>
          <div className="hx-chips-row">
            {hosts.slice(0, 40).map((f, i) => (
              <span className="hx-find-chip" key={i}>{f.host}</span>
            ))}
          </div>
        </div>
      )}
      {urls.length > 0 && (
        <div className="hx-find-group">
          <h5>URLs ({urls.length})</h5>
          <ul className="hx-find-list">
            {urls.slice(0, 20).map((f, i) => (
              <li key={i}><span className="hx-find-id">{f.url}</span></li>
            ))}
          </ul>
        </div>
      )}
      {loose.length > 0 && (
        <div className="hx-find-group">
          <div className="hx-chips-row">
            {loose.slice(0, 30).map((f, i) => (
              <span className="hx-find-chip subtle" key={i}>{f.label}</span>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

function AnalysisPanel({
  analysis,
  onPick,
  canRun,
}: {
  analysis: DriverAnalysis;
  onPick: (s: Suggestion) => void;
  canRun: boolean;
}) {
  return (
    <div className="hx-analysis">
      <div className="hx-analysis-head">
        <span className="hx-analysis-title">Analysis</span>
        <span className="hx-analysis-sum">{analysis.summary}</span>
      </div>
      <FindingsPanel findings={analysis.findings} />
      {analysis.suggestions.length > 0 && (
        <div className="hx-suggest">
          <h5>Next steps</h5>
          <p className="hx-job-note">
            Pick one to continue the chain — it opens pre-filled, you accept or edit the inputs,
            then run.
          </p>
          <div className="hx-suggest-grid">
            {analysis.suggestions.map((s, i) => (
              <div className="hx-suggest-card" key={i}>
                <div className="hx-suggest-top">
                  <span className="hx-suggest-tool">{prettyTool(s.tool)}</span>
                  <span className={`hx-conf ${s.confidence}`}>{s.confidence}</span>
                </div>
                <p className="hx-suggest-reason">{s.reason}</p>
                <code className="hx-suggest-on" title={s.on}>{s.on}</code>
                <button
                  type="button"
                  className="hx-btn primary small"
                  onClick={() => onPick(s)}
                  disabled={!canRun}
                  title={canRun ? 'Open this step pre-filled' : 'Backend offline'}
                >
                  Use this →
                </button>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

function JobView({ job }: { job: JobDetail }) {
  const running = job.state === 'running';
  const box = useRef<HTMLPreElement>(null);
  const follow = useRef(true);
  useEffect(() => {
    if (follow.current && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [job.output]);

  const percent = job.state === 'succeeded' && job.percent != null ? 100 : job.percent;
  const text = job.output || (running ? '' : job.result || '');
  const act = job.activity;

  return (
    <div className="hx-job">
      <div className="hx-job-line" role="status">
        <span className={`hx-state ${job.state}`}>
          {running && job.cancel_requested ? 'cancelling' : job.state}
        </span>
        <span>{formatElapsed(job.elapsed)}</span>
        {!running && job.exit_code != null && <span>exit {job.exit_code}</span>}
        {job.timed_out && <span>hit HexStrike’s 300s limit</span>}
        {job.commands_run > 1 && <span>{job.commands_run} commands</span>}
      </div>

      {running && (
        <>
          <div
            className={`hx-bar${percent == null ? ' unknown' : ''}`}
            role="progressbar"
            aria-label="Progress"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={percent ?? undefined}
          >
            <i style={percent == null ? undefined : { width: `${percent}%` }} />
          </div>
          <span className="hx-job-note">
            {percent != null
              ? `${percent}% (reported by the program)`
              : 'This program reports no percentage.'}{' '}
            {job.output_lines} output lines so far.
          </span>
        </>
      )}

      {/* What is being touched, in real time. */}
      <div className="hx-watch">
        <div className="hx-watch-head">
          <span className="hx-watch-title">Live activity</span>
          <span className="hx-watch-counts">
            {act.touched} address{act.touched === 1 ? '' : 'es'} touched
            {act.outside_scope > 0 && (
              <strong className="hx-out"> · {act.outside_scope} outside scope</strong>
            )}
          </span>
        </div>
        <Console events={job.events} />
        <TargetsTable targets={act.targets} hidden={act.targets_hidden} />
        <span className="hx-job-note" title={act.source_detail}>
          {act.source === 'packets'
            ? 'Full packet capture (Kali container).'
            : 'Sampled connections — short connections or raw scans can be missed. Use --docker for full capture.'}
          {act.unresolved.length > 0 && ` Scope names that did not resolve: ${act.unresolved.join(', ')}.`}
        </span>
      </div>

      {job.command && <code className="hx-job-cmd">$ {job.command}</code>}
      {job.error && <pre className="hx-result err">{job.error}</pre>}
      {job.output_truncated && <span className="hx-job-note">Showing the newest output only.</span>}
      <details open={!running && !job.analysis?.findings.length}>
        <summary>Raw output ({job.output_lines} lines)</summary>
        {text ? (
          <pre
            ref={box}
            className="hx-result"
            tabIndex={0}
            aria-label="Raw output"
            onScroll={(e) => {
              const el = e.currentTarget;
              follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 8;
            }}
          >
            {text}
          </pre>
        ) : (
          <span className="hx-job-note">
            {running ? 'No output yet. Some tools print nothing until they finish.' : 'No output.'}
          </span>
        )}
      </details>
      {!running && job.output && job.result && (
        <details>
          <summary>Structured result from HexStrike</summary>
          <pre className="hx-result">{job.result}</pre>
        </details>
      )}
    </div>
  );
}

interface RunPanelProps {
  /** The tool's inputs. null when an old run's tool is no longer listed. */
  tool: AtlasTool | null;
  title: string;
  /** Set to open an existing run instead of the empty form. */
  jobId: string | null;
  /** Look up any catalogue tool by its MCP name — used to chain to a suggested next step. */
  lookupTool: (name: string) => AtlasTool | null;
  onClose: () => void;
  onChange: () => void;
}

const SCANNING_TOOLS = /nmap|masscan|rustscan|scan|recon|amass|subfinder|fierce|nuclei|nikto|ffuf|gobuster|feroxbuster|dirsearch|sqlmap|hydra|enum|arp|dns|sweep|probe|crawl|spider|wpscan|bruteforce|dalfox|katana/i;

// Graphical apps. Every tool offers the sandbox-desktop view; these get the "GUI mode" wording
// because the operator drives the app directly in it (the Atlas noVNC sandbox desktop, :6080).
const GUI_TOOLS = /burp|zap|ghidra|wireshark|browser_agent/i;
const VNC_URL = 'http://127.0.0.1:6080/';

function VncPane({ isGuiApp }: { isGuiApp: boolean }) {
  return (
    <div className="hx-vnc">
      <span className="hx-job-note">
        {isGuiApp
          ? 'This is the Atlas sandbox desktop (noVNC). A GUI tool opens here — drive it directly on the desktop.'
          : 'This is the Atlas sandbox desktop (noVNC). GUI tools open here; a command-line tool’s output stays in its CLI inputs view, not on the desktop.'}{' '}
        If it is blank, start the sandbox from the Operations panel (CONTROL // LIVE → Docker / VNC),
        then reopen this view.
      </span>
      <iframe
        className="hx-vnc-frame"
        src={VNC_URL}
        title="Atlas sandbox desktop (noVNC)"
        allow="clipboard-read; clipboard-write"
      />
      <span className="hx-job-note">Desktop served locally at {VNC_URL} — this PC only.</span>
    </div>
  );
}

export function RunPanel({ tool, title, jobId: openJobId, lookupTool, onClose, onChange }: RunPanelProps) {
  // The tool currently in the panel. It changes when the operator chains to a suggested step.
  const [activeTool, setActiveTool] = useState<AtlasTool | null>(tool);
  const [activeTitle, setActiveTitle] = useState(title);
  const [chain, setChain] = useState<string[]>([]);
  const [values, setValues] = useState<Record<string, string | boolean>>(() =>
    Object.fromEntries(
      Object.entries(tool?.input.properties ?? {}).map(([name, spec]) => [name, initialText(spec)])
    )
  );
  const [scopeText, setScopeText] = useState('');
  const [stopOutOfScope, setStopOutOfScope] = useState(true);
  const [scopeAck, setScopeAck] = useState(false);
  const [jobId, setJobId] = useState(openJobId);
  const [job, setJob] = useState<JobDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [view, setView] = useState<'inputs' | 'gui'>('inputs');
  const jobIdRef = useRef(openJobId);
  const dialogRef = useRef<HTMLDivElement>(null);
  const running = job?.state === 'running';
  const touchesNetwork = activeTool
    ? SCANNING_TOOLS.test(activeTool.name) || activeTool.programs.length > 0
    : false;
  // The sandbox-desktop (noVNC) view is offered on every tool: a GUI tool runs on the desktop, and for
  // a CLI tool the desktop is still there to launch a GUI app in. Graphical apps get the "GUI mode"
  // label; the rest get "Desktop". A CLI tool's output stays in the inputs view, not on the desktop.
  const isGuiApp = activeTool ? GUI_TOOLS.test(activeTool.name) : false;
  const showDesktop = !!activeTool;

  // Follow the run every second until it ends.
  useEffect(() => {
    if (!jobId) return;
    let stopped = false;
    let timer = 0;
    const tick = async () => {
      try {
        const next = await hexstrike.job(jobId);
        if (stopped) return;
        setJob(next);
        setError(null);
        if (next.state !== 'running') {
          onChange();
          return;
        }
      } catch (e) {
        if (stopped) return;
        setError(`Lost contact with HexStrike, retrying. ${String(e)}`);
      }
      timer = window.setTimeout(tick, 1000);
    };
    void tick();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [jobId, onChange]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose();
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  // Keep a ref in step with the active job id so a late async response can tell if the panel moved on.
  useEffect(() => {
    jobIdRef.current = jobId;
  }, [jobId]);

  // Move focus into the dialog on open and restore it to the opener on close.
  useEffect(() => {
    const prev = document.activeElement as HTMLElement | null;
    dialogRef.current?.focus();
    return () => prev?.focus?.();
  }, []);

  // aria-modal promises that Tab stays in the dialog, so wrap it at both ends.
  const trapTab = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== 'Tab' || !dialogRef.current) return;
    const items = Array.from(
      dialogRef.current.querySelectorAll<HTMLElement>(
        'a[href], button, input, select, textarea, summary, iframe, [tabindex]:not([tabindex="-1"])'
      )
    ).filter((el) => !el.matches(':disabled') && el.getClientRects().length > 0);
    if (items.length === 0) {
      e.preventDefault();
      return;
    }
    const first = items[0];
    const last = items[items.length - 1];
    const at = document.activeElement;
    if (e.shiftKey && (at === first || at === dialogRef.current)) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && at === last) {
      e.preventDefault();
      first.focus();
    }
  };

  const missingRequired = (activeTool?.input.required ?? []).filter(
    (name) => String(values[name] ?? '').trim() === ''
  );
  const scopeList = scopeText
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean);

  const start = async () => {
    if (!activeTool || !scopeAck) return;
    setError(null);
    setStarting(true);
    try {
      const started = await hexstrike.startJob(
        activeTool.name,
        readArgs(activeTool, values),
        scopeList,
        stopOutOfScope
      );
      setJob(started);
      setJobId(started.id);
      onChange();
    } catch (e) {
      setError(String(e));
    } finally {
      setStarting(false);
    }
  };

  const cancel = async () => {
    if (!jobId) return;
    const cancelId = jobId;
    setCancelling(true);
    try {
      const detail = await hexstrike.cancelJob(cancelId);
      // Ignore a late cancel response if the user has since reset the form or switched runs.
      if (jobIdRef.current === cancelId) setJob(detail);
    } catch (e) {
      if (jobIdRef.current === cancelId) setError(String(e));
    } finally {
      setCancelling(false);
    }
    onChange();
  };

  // Chain to a suggested next tool: open it pre-filled on a fresh form, keep scope and a trail.
  const pivot = (s: Suggestion) => {
    const next = lookupTool(s.tool);
    if (!next) {
      setError(`Suggested tool "${s.tool}" is not in the catalogue right now.`);
      return;
    }
    setChain((c) => [...c, activeTitle]);
    setActiveTool(next);
    setActiveTitle(prettyTool(next.name));
    setValues(valuesFrom(next, s.args));
    setJob(null);
    setJobId(null);
    setScopeAck(false);
    setError(null);
  };

  const editInputs = () => {
    setJob(null);
    setJobId(null);
  };

  return (
    <div
      ref={dialogRef}
      tabIndex={-1}
      className="hx-modal"
      role="dialog"
      aria-modal="true"
      aria-label={`Run ${activeTitle}`}
      onKeyDown={trapTab}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="hx-modal-panel wide">
        <h3>Dispatch · {activeTitle}</h3>
        {chain.length > 0 && (
          <p className="hx-chain" aria-label="Tool chain">
            {chain.map((step, i) => (
              <span key={i}>
                {step} <span className="hx-chain-arrow">→</span>{' '}
              </span>
            ))}
            <span className="hx-chain-now">{activeTitle}</span>
          </p>
        )}
        {activeTool && <p className="hx-sub">{activeTool.description}</p>}

        {showDesktop && (
          <div className="hx-gui-toggle" role="tablist" aria-label="View mode">
            <button
              type="button"
              role="tab"
              aria-selected={view === 'inputs'}
              className={view === 'inputs' ? 'on' : ''}
              onClick={() => setView('inputs')}
            >
              CLI inputs
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={view === 'gui'}
              className={view === 'gui' ? 'on' : ''}
              onClick={() => setView('gui')}
            >
              {isGuiApp ? 'GUI mode' : 'Desktop'}
            </button>
          </div>
        )}

        {view === 'gui' && <VncPane isGuiApp={isGuiApp} />}

        {view === 'inputs' && !job && !openJobId && activeTool && (
          <>
            {activeTool.missing.length > 0 && (
              <p className="hx-job-note">Not installed on the server: {activeTool.missing.join(', ')}.</p>
            )}
            {Object.entries(activeTool.input.properties).map(([name, spec], index) => {
              const id = `hx-in-${name}`;
              const required = activeTool.input.required.includes(name);
              const set = (value: string | boolean) => setValues((v) => ({ ...v, [name]: value }));
              if (spec.type === 'boolean') {
                return (
                  <label className="hx-check" key={name}>
                    <input
                      type="checkbox"
                      checked={values[name] === true}
                      onChange={(e) => set(e.target.checked)}
                    />
                    {name}
                  </label>
                );
              }
              const long = LONG_TEXT.has(name) || spec.type === 'object' || spec.type === 'array';
              const shared = {
                id,
                value: String(values[name] ?? ''),
                required,
                autoFocus: index === 0,
                spellCheck: false,
              };
              return (
                <div className="hx-field" key={name}>
                  <label htmlFor={id}>
                    {name}
                    {required ? ' (required)' : ''}
                  </label>
                  {long ? (
                    <textarea {...shared} rows={2} onChange={(e) => set(e.target.value)} />
                  ) : (
                    <input
                      {...shared}
                      type={spec.type === 'integer' || spec.type === 'number' ? 'number' : 'text'}
                      onChange={(e) => set(e.target.value)}
                    />
                  )}
                </div>
              );
            })}

            {touchesNetwork && (
              <div className="hx-field">
                <label htmlFor="hx-scope">
                  Scope — the hosts, addresses, ranges or URLs you are allowed to test
                </label>
                <textarea
                  id="hx-scope"
                  rows={2}
                  value={scopeText}
                  spellCheck={false}
                  placeholder="e.g. 192.0.2.0/24  target.example.com  203.0.113.5"
                  onChange={(e) => setScopeText(e.target.value)}
                />
                <label className="hx-check">
                  <input
                    type="checkbox"
                    checked={stopOutOfScope}
                    onChange={(e) => setStopOutOfScope(e.target.checked)}
                  />
                  Try to stop the run when it is seen contacting something outside this scope
                  (best effort — the stop happens after first contact, and sampled monitoring can miss it)
                </label>
                {scopeList.length === 0 && (
                  <span className="hx-job-note">
                    No scope set: every address will be shown, none judged in or out.
                  </span>
                )}
              </div>
            )}

            <label className="hx-scope">
              <input
                type="checkbox"
                checked={scopeAck}
                onChange={(e) => setScopeAck(e.target.checked)}
              />
              <span>
                I am authorized to run this against the target in scope and accept responsibility
                for the action. This executes a real command on the HexStrike host.
              </span>
            </label>
          </>
        )}

        {view === 'inputs' && job && <JobView job={job} />}
        {view === 'inputs' && job && !running && job.analysis && (
          <AnalysisPanel analysis={job.analysis} onPick={pivot} canRun={openJobId == null} />
        )}
        {error && <pre className="hx-result err">{error}</pre>}

        <div className="hx-modal-actions">
          <button type="button" className="hx-btn ghost" onClick={onClose}>
            {running ? 'Close (keeps running)' : 'Close'}
          </button>
          {running && (
            <button
              type="button"
              className="hx-btn danger"
              onClick={() => void cancel()}
              disabled={cancelling}
            >
              {job.cancel_requested ? 'Retry cancel' : 'Cancel run'}
            </button>
          )}
          {view === 'inputs' && job && !running && activeTool && openJobId == null && (
            <button type="button" className="hx-btn primary" onClick={editInputs}>
              Edit inputs
            </button>
          )}
          {view === 'inputs' && !job && !openJobId && (
            <button
              type="button"
              className="hx-btn primary"
              onClick={() => void start()}
              disabled={starting || !scopeAck || missingRequired.length > 0}
            >
              {starting ? 'Starting…' : 'Confirm & Run'}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
