import { useCallback, useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { ATLAS_API_BASE, LiveDocContent } from './types';

function renderSimpleMarkdown(md: string) {
  const lines = md.split('\n');
  const blocks: Array<{ kind: 'h1' | 'h2' | 'h3' | 'code' | 'li' | 'p'; text: string }> = [];
  let inCode = false;
  let codeBuf: string[] = [];

  for (const line of lines) {
    if (line.trim().startsWith('```')) {
      if (inCode) {
        blocks.push({ kind: 'code', text: codeBuf.join('\n') });
        codeBuf = [];
        inCode = false;
      } else {
        inCode = true;
      }
      continue;
    }
    if (inCode) {
      codeBuf.push(line);
      continue;
    }
    if (line.startsWith('### ')) blocks.push({ kind: 'h3', text: line.slice(4) });
    else if (line.startsWith('## ')) blocks.push({ kind: 'h2', text: line.slice(3) });
    else if (line.startsWith('# ')) blocks.push({ kind: 'h1', text: line.slice(2) });
    else if (/^\s*[-*]\s+/.test(line)) blocks.push({ kind: 'li', text: line.replace(/^\s*[-*]\s+/, '') });
    else if (line.trim()) blocks.push({ kind: 'p', text: line });
  }
  if (inCode && codeBuf.length) {
    blocks.push({ kind: 'code', text: codeBuf.join('\n') });
  }
  return blocks;
}

type Props = {
  path: string;
  reloadVersion: number;
};

export function LiveDocTab({ path, reloadVersion }: Props) {
  const [doc, setDoc] = useState<LiveDocContent | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [rawMode, setRawMode] = useState(() => !path.toLowerCase().endsWith('.md'));

  useEffect(() => {
    setRawMode(!path.toLowerCase().endsWith('.md'));
  }, [path]);

  const loadDoc = useCallback(async () => {
    if (!path) return;
    setLoading(true);
    try {
      const res = await fetch(`${ATLAS_API_BASE}/api/live/doc?path=${encodeURIComponent(path)}`);
      const data = await res.json();
      if (!res.ok || !data.ok) {
        setError(data.error || `HTTP ${res.status}`);
      } else {
        setDoc(data);
        setError('');
      }
    } catch (e) {
      setError(String(e));
    } finally {
      setLoading(false);
    }
  }, [path]);

  useEffect(() => {
    void loadDoc();
  }, [loadDoc, reloadVersion]);

  const blocks = !rawMode && doc ? renderSimpleMarkdown(doc.content) : [];

  return (
    <div className="ls-doc-wrap">
      <div className="ls-doc-bar">
        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={path}>
          {path}
        </span>
        <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexShrink: 0 }}>
          {doc?.mtime ? (
            <span style={{ color: '#34d399' }}>
              LIVE · {new Date(doc.mtime * 1000).toLocaleTimeString()}
            </span>
          ) : null}
          {path.toLowerCase().endsWith('.md') && (
            <button
              type="button"
              className="ls-mini-btn"
              onClick={() => setRawMode((v) => !v)}
            >
              {rawMode ? 'PREVIEW' : 'RAW'}
            </button>
          )}
          <button
            type="button"
            className="ls-mini-btn"
            onClick={() => void loadDoc()}
            disabled={loading}
            title="Reload file"
          >
            <RefreshCw size={10} style={{ display: 'inline', verticalAlign: '-1px' }} />
          </button>
        </div>
      </div>

      {error ? (
        <div className="ls-scroll">
          <div className="ls-empty" style={{ borderColor: 'rgba(251,113,133,.45)', color: '#fda4af' }}>
            Could not open <b>{path}</b>: {error}
          </div>
        </div>
      ) : !doc ? (
        <div className="ls-scroll">
          <div className="ls-empty">Loading {path}…</div>
        </div>
      ) : rawMode ? (
        <pre className="ls-doc-pre">{doc.content}</pre>
      ) : (
        <div className="ls-doc-md">
          {blocks.map((b, i) => {
            if (b.kind === 'h1') return <h1 key={i}>{b.text}</h1>;
            if (b.kind === 'h2') return <h2 key={i}>{b.text}</h2>;
            if (b.kind === 'h3') return <h3 key={i}>{b.text}</h3>;
            if (b.kind === 'code') return <pre key={i}>{b.text}</pre>;
            if (b.kind === 'li') return <div key={i} style={{ paddingLeft: 12, margin: '2px 0' }}>• {b.text}</div>;
            return <p key={i} style={{ margin: '5px 0' }}>{b.text}</p>;
          })}
          {doc.truncated && (
            <p style={{ color: '#f5b041', fontSize: 11 }}>File truncated at 512 KB for live sidebar preview.</p>
          )}
        </div>
      )}
    </div>
  );
}
