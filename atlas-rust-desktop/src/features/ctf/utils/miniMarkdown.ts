/**
 * Minimal, dependency-free Markdown → HTML renderer for CTF writeups.
 *
 * Safety: the entire input is HTML-escaped FIRST, then a small, fixed set of block and
 * inline transforms is applied. Because every `<`, `>`, `&`, `"` is already an entity before
 * any tag is emitted, author text can never inject markup. Links are additionally restricted to
 * http(s) / relative schemes, so `javascript:` and `data:` URLs are dropped.
 *
 * Supported: #/##/### headings, **bold**, *italic*, `inline code`, ``` fenced code ```,
 * - and 1. lists, > blockquote, [text](url) links, horizontal rule (---), paragraphs.
 * This is intentionally small — writeups are prose + code, not arbitrary HTML.
 */

function escapeHtml(input: string): string {
  return input
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function unescapeHtml(input: string): string {
  // Reverse escapeHtml exactly (&amp; last) to recover the raw text, e.g. for a URL whose
  // characters were already turned into entities by the caller.
  return input
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, '&');
}

function isSafeUrl(url: string): boolean {
  const trimmed = url.trim();
  if (/^(https?:)?\/\//i.test(trimmed)) return true; // http(s) or protocol-relative
  if (/^[./#?]/.test(trimmed)) return true; // relative or in-page anchor
  if (/^mailto:/i.test(trimmed)) return true;
  return false;
}

// Inline transforms run on already-escaped text.
function renderInline(escaped: string): string {
  // Protect inline code spans first: pull them out as placeholders so the later bold/italic/link
  // transforms cannot alter their literal contents, then restore them at the end.
  const codeSpans: string[] = [];
  let out = escaped.replace(/`([^`]+)`/g, (_m, code) => {
    codeSpans.push(code);
    return `${codeSpans.length - 1}`;
  });

  // Links: [text](url) — the url arrives HTML-escaped; fully unescape it to validate the scheme,
  // then escape it exactly once for the attribute (no double-encoding of & or ').
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_m, text, rawUrl) => {
    const url = unescapeHtml(String(rawUrl));
    if (!isSafeUrl(url)) return `${text}`;
    return `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${text}</a>`;
  });

  // Bold then italic.
  out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  out = out.replace(/(^|[^*])\*([^*]+)\*/g, '$1<em>$2</em>');

  // Restore protected code spans.
  out = out.replace(/(\d+)/g, (_m, i) => `<code>${codeSpans[Number(i)]}</code>`);

  return out;
}

export function renderMarkdown(markdown: string): string {
  const src = (markdown ?? '').replace(/\r\n/g, '\n');
  const lines = src.split('\n');
  const html: string[] = [];

  let inCodeBlock = false;
  let fenceLen = 0;
  let codeBuffer: string[] = [];
  let listType: 'ul' | 'ol' | null = null;
  let paragraph: string[] = [];

  const flushParagraph = () => {
    if (paragraph.length) {
      html.push(`<p>${renderInline(escapeHtml(paragraph.join(' ')))}</p>`);
      paragraph = [];
    }
  };
  const closeList = () => {
    if (listType) {
      html.push(`</${listType}>`);
      listType = null;
    }
  };

  for (const rawLine of lines) {
    const line = rawLine;

    // Fenced code blocks. A closing fence must be at least as long as the opening one, so a
    // shorter run of backticks inside a longer fence is treated as content, not a terminator.
    const fence = line.trim().match(/^(`{3,})/);
    if (fence) {
      if (!inCodeBlock) {
        flushParagraph();
        closeList();
        inCodeBlock = true;
        fenceLen = fence[1].length;
        continue;
      }
      // A closing fence needs at least as many backticks AND only whitespace after them
      // (CommonMark); a fence-like line with trailing text stays code content.
      const close = line.trim().match(/^(`{3,})[ \t]*$/);
      if (close && close[1].length >= fenceLen) {
        html.push(`<pre><code>${escapeHtml(codeBuffer.join('\n'))}</code></pre>`);
        codeBuffer = [];
        inCodeBlock = false;
        fenceLen = 0;
        continue;
      }
      // Shorter fence, or a fence followed by text: fall through and keep it as code content.
    }
    if (inCodeBlock) {
      codeBuffer.push(line);
      continue;
    }

    const trimmed = line.trim();

    if (trimmed === '') {
      flushParagraph();
      closeList();
      continue;
    }

    // Horizontal rule.
    if (/^---+$/.test(trimmed)) {
      flushParagraph();
      closeList();
      html.push('<hr />');
      continue;
    }

    // Headings.
    const heading = /^(#{1,6})\s+(.*)$/.exec(trimmed);
    if (heading) {
      flushParagraph();
      closeList();
      const level = heading[1].length;
      html.push(`<h${level}>${renderInline(escapeHtml(heading[2]))}</h${level}>`);
      continue;
    }

    // Blockquote.
    if (/^>\s?/.test(trimmed)) {
      flushParagraph();
      closeList();
      html.push(`<blockquote>${renderInline(escapeHtml(trimmed.replace(/^>\s?/, '')))}</blockquote>`);
      continue;
    }

    // Unordered list.
    const ul = /^[-*]\s+(.*)$/.exec(trimmed);
    if (ul) {
      flushParagraph();
      if (listType !== 'ul') {
        closeList();
        html.push('<ul>');
        listType = 'ul';
      }
      html.push(`<li>${renderInline(escapeHtml(ul[1]))}</li>`);
      continue;
    }

    // Ordered list.
    const ol = /^\d+\.\s+(.*)$/.exec(trimmed);
    if (ol) {
      flushParagraph();
      if (listType !== 'ol') {
        closeList();
        html.push('<ol>');
        listType = 'ol';
      }
      html.push(`<li>${renderInline(escapeHtml(ol[1]))}</li>`);
      continue;
    }

    // Default: accumulate into a paragraph.
    closeList();
    paragraph.push(trimmed);
  }

  if (inCodeBlock) {
    // Unterminated fence — emit what we have so content is never lost.
    html.push(`<pre><code>${escapeHtml(codeBuffer.join('\n'))}</code></pre>`);
  }
  flushParagraph();
  closeList();

  return html.join('\n');
}
