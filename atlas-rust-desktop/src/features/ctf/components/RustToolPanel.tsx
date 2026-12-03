import React, { useState } from 'react';
import { runRustTool, type RustToolName } from '../data/rustToolsApi';

/** One text field this demo's compiled binary takes (its clap flag, e.g. "--host"). */
export interface RustToolField {
  flag: string;
  label: string;
  placeholder?: string;
}

/**
 * One generic panel for every `rust-tools/` demo placeholder: optional input fields, a Run
 * button, and the binary's own stdout/stderr shown verbatim. Each entry in clientTools.tsx
 * gives this component its tool name and field list; nothing else needs its own UI.
 */
export function RustToolPanel({ tool, fields = [] }: { tool: RustToolName; fields?: RustToolField[] }) {
  const [values, setValues] = useState<Record<string, string>>({});
  const [running, setRunning] = useState(false);
  const [output, setOutput] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const run = async () => {
    setRunning(true);
    setError(null);
    setOutput(null);
    const args = fields.flatMap((f) => {
      const v = (values[f.flag] || '').trim();
      return v ? [f.flag, v] : [];
    });
    try {
      setOutput(await runRustTool(tool, args));
    } catch (e) {
      setError(String(e));
    } finally {
      setRunning(false);
    }
  };

  const missing = fields.some((f) => !(values[f.flag] || '').trim());

  return (
    <div className="hx-op">
      <p className="hx-sub">
        A compiled demo from <code>rust-tools/</code>. It prints placeholder output and exits — it
        does not scan, exploit, or connect to anything real.
      </p>
      {fields.map((f) => (
        <label key={f.flag} className="hx-field">
          {f.label}
          <input
            type="text"
            value={values[f.flag] || ''}
            placeholder={f.placeholder}
            onChange={(e) => setValues((v) => ({ ...v, [f.flag]: e.target.value }))}
          />
        </label>
      ))}
      <div className="hx-modal-actions">
        <button type="button" className="hx-btn primary" disabled={running || missing} onClick={() => void run()}>
          {running ? 'Running…' : 'Run'}
        </button>
      </div>
      {error && <pre className="hx-result err">{error}</pre>}
      {output != null && <pre className="hx-result">{output || '(no output)'}</pre>}
    </div>
  );
}
