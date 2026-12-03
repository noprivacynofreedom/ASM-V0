import React, { useEffect, useMemo, useState } from 'react';
import { Copy, Check, ExternalLink, Plus, X, ShieldAlert } from 'lucide-react';
import {
  analyzeUrl,
  crc32,
  expandCidr,
  identifyHash,
  md5,
  msfvenomCommand,
  OPSEC_NOTES,
  parseCidr,
  passiveRecon,
  PAYLOAD_LIBRARY,
  reverseShell,
  runRecipe,
  sha,
  type Codec,
  type ShellKind,
  type UrlAnalysis,
} from '../utils/opsTools';

// Small shared helpers --------------------------------------------------------------------

function CopyButton({ value, label = 'Copy' }: { value: string; label?: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      className="hx-link"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(value);
          setDone(true);
          window.setTimeout(() => setDone(false), 1400);
        } catch { /* clipboard unavailable */ }
      }}
      aria-label={`Copy ${label}`}
    >
      {done ? <Check size={12} /> : <Copy size={12} />} {done ? 'Copied' : label}
    </button>
  );
}

function tryRun<T>(fn: () => T): { ok: true; value: T } | { ok: false; error: string } {
  try {
    return { ok: true, value: fn() };
  } catch (e) {
    return { ok: false, error: (e as Error).message };
  }
}

// A · Recipe transformer ------------------------------------------------------------------

const CODECS: Codec[] = [
  'base64-encode', 'base64-decode', 'hex-encode', 'hex-decode', 'url-encode', 'url-decode',
  'binary-encode', 'binary-decode', 'rot13', 'reverse', 'xor-hex',
];

export function RecipeBench() {
  const [input, setInput] = useState('');
  const [steps, setSteps] = useState<Array<{ codec: Codec; arg?: string }>>([
    { codec: 'base64-encode' },
  ]);
  const result = useMemo(() => tryRun(() => runRecipe(input, steps)), [input, steps]);

  return (
    <div className="hx-op">
      <p className="hx-sub">Chain encoders and decoders left to right. The output of each step feeds the next.</p>
      <div className="hx-field">
        <label htmlFor="rb-in">Input</label>
        <textarea id="rb-in" rows={3} spellCheck={false} value={input} onChange={(e) => setInput(e.target.value)} />
      </div>
      <div className="hx-op-steps">
        {steps.map((s, i) => (
          <div className="hx-op-step" key={i}>
            <span className="hx-op-stepn">{i + 1}</span>
            <select
              value={s.codec}
              aria-label={`Step ${i + 1} codec`}
              onChange={(e) => setSteps((st) => st.map((x, j) => (j === i ? { ...x, codec: e.target.value as Codec } : x)))}
            >
              {CODECS.map((c) => <option key={c} value={c}>{c}</option>)}
            </select>
            {s.codec === 'xor-hex' && (
              <input
                className="hx-op-arg"
                placeholder="key (hex)"
                value={s.arg ?? ''}
                aria-label={`Step ${i + 1} xor key`}
                onChange={(e) => setSteps((st) => st.map((x, j) => (j === i ? { ...x, arg: e.target.value } : x)))}
              />
            )}
            <button type="button" className="hx-link" onClick={() => setSteps((st) => st.filter((_, j) => j !== i))} aria-label={`Remove step ${i + 1}`}>
              <X size={12} />
            </button>
          </div>
        ))}
        <button type="button" className="hx-btn ghost small" onClick={() => setSteps((st) => [...st, { codec: 'base64-encode' }])}>
          <Plus size={12} /> Add step
        </button>
      </div>
      <div className="hx-op-outhead">
        <span>Output</span>
        {result.ok && result.value && <CopyButton value={result.value} />}
      </div>
      <pre className={`hx-result${result.ok ? '' : ' err'}`}>
        {result.ok ? (result.value || '(empty)') : result.error}
      </pre>
    </div>
  );
}

// A · Hash toolkit ------------------------------------------------------------------------

export function HashToolkit() {
  const [input, setInput] = useState('');
  const [digests, setDigests] = useState<Record<string, string>>({});
  const candidates = useMemo(() => (input ? identifyHash(input) : []), [input]);

  useEffect(() => {
    let live = true;
    (async () => {
      if (!input) { setDigests({}); return; }
      const next: Record<string, string> = { MD5: md5(input), 'CRC-32': crc32(input) };
      for (const a of ['SHA-1', 'SHA-256', 'SHA-512'] as const) {
        try { next[a] = await sha(a, input); } catch { /* unsupported */ }
      }
      if (live) setDigests(next);
    })();
    return () => { live = false; };
  }, [input]);

  return (
    <div className="hx-op">
      <p className="hx-sub">Identify a hash by shape, or compute digests of any text.</p>
      <div className="hx-field">
        <label htmlFor="ht-in">Text or hash</label>
        <textarea id="ht-in" rows={2} spellCheck={false} value={input} onChange={(e) => setInput(e.target.value)} />
      </div>
      {input && (
        <>
          <div className="hx-op-outhead"><span>Looks like</span></div>
          <div className="hx-chips-row">
            {candidates.map((c) => <span className="hx-find-chip" key={c}>{c}</span>)}
          </div>
          <div className="hx-op-outhead"><span>Digests of this text</span></div>
          <table className="hx-kv">
            <tbody>
              {Object.entries(digests).map(([algo, hex]) => (
                <tr key={algo}>
                  <td className="hx-kv-k">{algo}</td>
                  <td className="hx-kv-v">{hex}</td>
                  <td><CopyButton value={hex} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </div>
  );
}

// C · Passive OSINT recon -----------------------------------------------------------------

async function openExternal(url: string) {
  try {
    const mod = await import('@tauri-apps/plugin-opener');
    await mod.openUrl(url);
  } catch {
    window.open(url, '_blank', 'noopener');
  }
}

export function PassiveRecon() {
  const [domain, setDomain] = useState('');
  const result = useMemo(() => (domain.trim() ? tryRun(() => passiveRecon(domain)) : null), [domain]);

  return (
    <div className="hx-op">
      <div className="hx-banner">
        <ShieldAlert size={14} />
        <span>Passive reconnaissance — every link queries a third party, never the target.</span>
      </div>
      <div className="hx-field">
        <label htmlFor="pr-in">Domain</label>
        <input id="pr-in" spellCheck={false} placeholder="example.com" value={domain} onChange={(e) => setDomain(e.target.value)} />
      </div>
      {result && !result.ok && <pre className="hx-result err">{result.error}</pre>}
      {result && result.ok && (
        <>
          <ul className="hx-op-links">
            {result.value.map((q) => (
              <li key={q.source}>
                <div className="hx-op-link-main">
                  <span className="hx-op-link-src">{q.source}</span>
                  <span className="hx-note">{q.note}</span>
                </div>
                <div className="hx-op-link-acts">
                  <button type="button" className="hx-link" onClick={() => void openExternal(q.url)}>
                    <ExternalLink size={12} /> Open
                  </button>
                  <CopyButton value={q.url} label="URL" />
                </div>
              </li>
            ))}
          </ul>
          <div className="hx-op-opsec">
            <span className="hx-op-opsec-title">OPSEC</span>
            <ul>{OPSEC_NOTES.map((n) => <li key={n}>{n}</li>)}</ul>
          </div>
        </>
      )}
    </div>
  );
}

// C · URL & parameter analyzer ------------------------------------------------------------

export function UrlAnalyzer() {
  const [url, setUrl] = useState('');
  const result = useMemo<ReturnType<typeof tryRun<UrlAnalysis>> | null>(
    () => (url.trim() ? tryRun(() => analyzeUrl(url)) : null),
    [url]
  );

  return (
    <div className="hx-op">
      <p className="hx-sub">Break a URL into parts, decode its parameters and flag likely injection points.</p>
      <div className="hx-field">
        <label htmlFor="ua-in">URL</label>
        <input id="ua-in" spellCheck={false} placeholder="https://site.test/app?id=1&next=/home" value={url} onChange={(e) => setUrl(e.target.value)} />
      </div>
      {result && !result.ok && <pre className="hx-result err">{result.error}</pre>}
      {result && result.ok && (
        <>
          <table className="hx-kv">
            <tbody>
              <tr><td className="hx-kv-k">scheme</td><td className="hx-kv-v">{result.value.scheme}</td></tr>
              <tr><td className="hx-kv-k">host</td><td className="hx-kv-v">{result.value.host}</td></tr>
              <tr><td className="hx-kv-k">port</td><td className="hx-kv-v">{result.value.port}</td></tr>
              <tr><td className="hx-kv-k">path</td><td className="hx-kv-v">{result.value.path}</td></tr>
            </tbody>
          </table>
          {result.value.params.length > 0 && (
            <>
              <div className="hx-op-outhead"><span>Parameters ({result.value.params.length})</span></div>
              <ul className="hx-find-list">
                {result.value.params.map((p, i) => (
                  <li key={i} className="hx-op-param">
                    <code className="hx-find-id">{p.key}={p.decoded}</code>
                    {p.sinks.map((s) => <span className="hx-sev medium" key={s}>{s}</span>)}
                  </li>
                ))}
              </ul>
            </>
          )}
          {result.value.notes.map((n) => <p className="hx-job-note" key={n}>{n}</p>)}
        </>
      )}
    </div>
  );
}

// C · CIDR / scope builder ----------------------------------------------------------------

export function CidrTool() {
  const [cidr, setCidr] = useState('192.0.2.0/24');
  const info = useMemo(() => (cidr.trim() ? tryRun(() => parseCidr(cidr)) : null), [cidr]);
  const [list, setList] = useState<{ addresses: string[]; truncated: boolean } | null>(null);

  return (
    <div className="hx-op">
      <p className="hx-sub">Subnet math, and a clean address list you can paste into a scan scope.</p>
      <div className="hx-field">
        <label htmlFor="cd-in">CIDR</label>
        <input id="cd-in" spellCheck={false} value={cidr} onChange={(e) => { setCidr(e.target.value); setList(null); }} />
      </div>
      {info && !info.ok && <pre className="hx-result err">{info.error}</pre>}
      {info && info.ok && (
        <>
          <table className="hx-kv">
            <tbody>
              <tr><td className="hx-kv-k">network</td><td className="hx-kv-v">{info.value.network}/{info.value.prefix}</td></tr>
              <tr><td className="hx-kv-k">netmask</td><td className="hx-kv-v">{info.value.mask}</td></tr>
              <tr><td className="hx-kv-k">hosts</td><td className="hx-kv-v">{info.value.first} – {info.value.last}</td></tr>
              <tr><td className="hx-kv-k">broadcast</td><td className="hx-kv-v">{info.value.broadcast}</td></tr>
              <tr><td className="hx-kv-k">addresses</td><td className="hx-kv-v">{info.value.count.toLocaleString()}</td></tr>
            </tbody>
          </table>
          <div className="hx-op-outhead">
            <button type="button" className="hx-btn ghost small" onClick={() => setList(tryRun(() => expandCidr(cidr)).ok ? expandCidr(cidr) : null)}>
              Expand addresses
            </button>
            {list && <CopyButton value={list.addresses.join('\n')} label="list" />}
          </div>
          {list && (
            <pre className="hx-result">
              {list.addresses.join('\n')}
              {list.truncated ? `\n… capped at ${list.addresses.length}` : ''}
            </pre>
          )}
        </>
      )}
    </div>
  );
}

// E · Reverse shell + msfvenom builder ----------------------------------------------------

const SHELLS: ShellKind[] = ['bash', 'bash-i', 'python3', 'nc-mkfifo', 'php', 'powershell', 'perl'];
const MSF_PAYLOADS = [
  'linux/x64/shell_reverse_tcp', 'linux/x86/meterpreter/reverse_tcp',
  'windows/x64/meterpreter/reverse_tcp', 'php/meterpreter_reverse_tcp',
  'python/meterpreter_reverse_tcp', 'java/jsp_shell_reverse_tcp',
];
const MSF_FORMATS = ['elf', 'exe', 'raw', 'php', 'war', 'py'];

export function RevShellBuilder() {
  const [lhost, setLhost] = useState('');
  const [lport, setLport] = useState('4444');
  const [kind, setKind] = useState<ShellKind>('bash');
  const [mpayload, setMpayload] = useState(MSF_PAYLOADS[0]);
  const [mformat, setMformat] = useState('elf');
  const shell = reverseShell(kind, lhost, lport);
  const msf = msfvenomCommand({ payload: mpayload, lhost, lport, format: mformat });

  return (
    <div className="hx-op">
      <p className="hx-sub">Build a listener callback for an authorized box. Nothing runs here — copy and use on your own host.</p>
      <div className="hx-op-row">
        <div className="hx-field"><label htmlFor="rs-h">LHOST</label><input id="rs-h" spellCheck={false} placeholder="192.0.2.5" value={lhost} onChange={(e) => setLhost(e.target.value)} /></div>
        <div className="hx-field"><label htmlFor="rs-p">LPORT</label><input id="rs-p" spellCheck={false} value={lport} onChange={(e) => setLport(e.target.value)} /></div>
      </div>
      <div className="hx-field">
        <label htmlFor="rs-k">Shell</label>
        <select id="rs-k" value={kind} onChange={(e) => setKind(e.target.value as ShellKind)}>
          {SHELLS.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
      </div>
      <div className="hx-op-outhead"><span>Reverse shell</span><CopyButton value={shell} /></div>
      <pre className="hx-result">{shell}</pre>

      <div className="hx-op-outhead"><span>msfvenom command</span><CopyButton value={msf} /></div>
      <div className="hx-op-row">
        <div className="hx-field"><label htmlFor="mf-p">Payload</label>
          <select id="mf-p" value={mpayload} onChange={(e) => setMpayload(e.target.value)}>
            {MSF_PAYLOADS.map((p) => <option key={p} value={p}>{p}</option>)}
          </select>
        </div>
        <div className="hx-field"><label htmlFor="mf-f">Format</label>
          <select id="mf-f" value={mformat} onChange={(e) => setMformat(e.target.value)}>
            {MSF_FORMATS.map((f) => <option key={f} value={f}>{f}</option>)}
          </select>
        </div>
      </div>
      <pre className="hx-result">{msf}</pre>
    </div>
  );
}

// E · Payload polyglot library ------------------------------------------------------------

export function PayloadLibrary() {
  return (
    <div className="hx-op">
      <p className="hx-sub">Classic detector payloads for authorized testing. Copy one into a parameter to probe.</p>
      {PAYLOAD_LIBRARY.map((group) => (
        <div className="hx-op-pl-group" key={group.category}>
          <div className="hx-op-outhead"><span>{group.category}</span><span className="hx-note">{group.note}</span></div>
          <ul className="hx-find-list">
            {group.payloads.map((p) => (
              <li key={p} className="hx-op-param">
                <code className="hx-find-id">{p}</code>
                <CopyButton value={p} />
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}
