import { useState } from 'react';
import { Check, Copy, Download } from 'lucide-react';
import { InlineText } from './InlineText';

interface MarkdownViewerProps {
  filePath: string;
  content: string;
  mode: 'formatted' | 'raw';
}

export function MarkdownViewer({ filePath, content, mode }: MarkdownViewerProps) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(content);
      }
    } catch {
      // Clipboard fallback
    }
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1800);
  };

  const handleDownload = () => {
    const fileName = filePath.split('/').pop() || 'skill.md';
    const blob = new Blob([content], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = fileName;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  };

  const lines = content.replace(/^---\n[\s\S]*?\n---\n?/, '').split('\n');

  return (
    <section className="rounded-xl border border-[#2d2248] bg-[#0e0a18] overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#2d2248] bg-[#0e0a18] px-5 py-3">
        <span className="font-mono text-xs text-[#c4c7df]">{filePath}</span>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={handleCopy}
            className="inline-flex items-center gap-1.5 rounded-md border border-[#2d2248] bg-[#0e0a18] px-3 py-1.5 text-xs font-medium text-[#c4c7df] hover:border-[#493675] hover:text-white whitespace-nowrap shrink-0 focus-visible:outline-2 focus-visible:outline-[#9d6bff]"
          >
            {copied ? (
              <>
                <Check className="h-3.5 w-3.5 text-[#34d399]" aria-hidden="true" />
                Copied File
              </>
            ) : (
              <>
                <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                Copy Markdown
              </>
            )}
          </button>
          <button
            type="button"
            onClick={handleDownload}
            className="inline-flex items-center gap-1.5 rounded-md border border-[#2d2248] bg-[#0e0a18] px-3 py-1.5 text-xs font-medium text-[#c4c7df] hover:border-[#493675] hover:text-white whitespace-nowrap shrink-0 focus-visible:outline-2 focus-visible:outline-[#9d6bff]"
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" />
            Download .md
          </button>
        </div>
      </div>

      {mode === 'raw' ? (
        <pre className="overflow-x-auto p-6 text-xs leading-relaxed text-[#c4c7df] bg-[#07050d]">
          <code>{content}</code>
        </pre>
      ) : (
        <article className="p-6 max-w-3xl space-y-3 text-sm leading-relaxed text-[#c4c7df]">
          {lines.map((line, index) => {
            const trimmed = line.trim();
            if (!trimmed || trimmed === '---') {
              return <div key={index} className="h-1" />;
            }
            if (trimmed.startsWith('```')) {
              return null;
            }
            if (trimmed.startsWith('# ')) {
              return (
                <h2 key={index} className="text-xl font-bold text-[#eef0fa] pt-1">
                  <InlineText text={trimmed.slice(2)} />
                </h2>
              );
            }
            if (trimmed.startsWith('## ')) {
              return (
                <h3 key={index} className="text-base font-semibold text-[#eef0fa] pt-4">
                  <InlineText text={trimmed.slice(3)} />
                </h3>
              );
            }
            if (trimmed.startsWith('### ')) {
              return (
                <h4 key={index} className="text-sm font-semibold text-[#eef0fa] pt-2">
                  <InlineText text={trimmed.slice(4)} />
                </h4>
              );
            }
            if (trimmed.startsWith('|')) {
              return (
                <div key={index} className="font-mono text-xs text-[#c4c7df] overflow-x-auto">
                  {trimmed}
                </div>
              );
            }
            if (trimmed.startsWith('- ')) {
              return (
                <p key={index} className="pl-4 text-[#c4c7df]">
                  <span className="text-[#7d799c] mr-2" aria-hidden="true">
                    &bull;
                  </span>
                  <InlineText text={trimmed.slice(2).replace(/\*\*/g, '')} />
                </p>
              );
            }
            return (
              <p key={index} className="text-[#c4c7df]">
                <InlineText text={trimmed.replace(/\*\*/g, '')} />
              </p>
            );
          })}
        </article>
      )}
    </section>
  );
}
