import JSZip from 'jszip';
import type { Writeup } from '../types';

export interface PortfolioAuthor {
  handle: string;
  displayName: string;
}

export interface PortfolioFile {
  path: string;
  content: string;
}

/** Title → URL/file-safe slug. Bounded so it is always a valid Firestore id fragment. */
export function slugify(title: string): string {
  const s = (title || '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 60)
    .replace(/-+$/g, '');
  return s || 'writeup';
}

/** Firestore doc id `<uid>__<slug>`, sanitized to the rules' isValidId charset, <= 128 chars. */
export function makeWriteupId(uid: string, slug: string, suffix = ''): string {
  // The slug is cut before the suffix is added, so a long id never loses the part that makes it unique.
  const head = `${uid}__${slug}`.replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 128 - suffix.length);
  return head + suffix;
}

/**
 * A writeup id that does not collide with the owner's existing writeups. Titles that differ only
 * in punctuation (e.g. "C++" vs "C#") slugify to the same base, which would make the second save an
 * update of the first and be rejected by the Firestore rules. Append a numeric suffix until unique.
 */
export function uniqueWriteupId(
  uid: string,
  slug: string,
  existing: ReadonlyArray<{ id: string }>,
): string {
  const taken = new Set(existing.map((w) => w.id));
  const base = makeWriteupId(uid, slug);
  if (!taken.has(base)) return base;
  for (let i = 2; i < 1000; i++) {
    const candidate = makeWriteupId(uid, slug, `-${i}`);
    if (!taken.has(candidate)) return candidate;
  }
  return makeWriteupId(uid, slug, `-${Date.now()}`);
}

function sourceLine(w: Writeup): string {
  if (w.sourceType === 'external') {
    const name = w.platform.trim();
    if (w.refUrl.trim()) return `**Source:** [${name || 'External'}](${w.refUrl.trim()})`;
    return name ? `**Source:** ${name}` : '';
  }
  return w.challengeId ? `**Source:** Atlas CTF challenge \`${w.challengeId}\`` : '';
}

/** One writeup → a clean, portfolio-ready Markdown document (no PII). */
export function writeupToMarkdown(w: Writeup): string {
  const tags = w.tags
    .split(',')
    .map((t) => t.trim())
    .filter(Boolean);

  const meta: string[] = [];
  if (w.category.trim()) meta.push(`**Category:** ${w.category.trim()}`);
  if (w.difficulty.trim()) meta.push(`**Difficulty:** ${w.difficulty.trim()}`);
  const src = sourceLine(w);
  if (src) meta.push(src);

  const header = [
    `# ${w.title.trim()}`,
    '',
    meta.join('  \n'),
    tags.length ? `\n*Tags: ${tags.map((t) => `\`${t}\``).join(', ')}*` : '',
    '',
    '---',
    '',
  ]
    .filter((l) => l !== null && l !== undefined)
    .join('\n');

  const body = (w.body || '').trim();
  const footer = `\n\n---\n\n*Writeup by ${w.handle} — exported from Atlas CTF.*\n`;
  return `${header}${body}${footer}`;
}

/** Build the full set of portfolio files for the published writeups: one .md each + a README index. */
export function buildPortfolioFiles(writeups: Writeup[], author: PortfolioAuthor): PortfolioFile[] {
  const published = writeups
    .filter((w) => w.published)
    .slice()
    .sort((a, b) => a.title.localeCompare(b.title));

  const files: PortfolioFile[] = [];
  const usedNames = new Set<string>();

  for (const w of published) {
    let base = slugify(w.title);
    let name = base;
    let n = 2;
    while (usedNames.has(name)) {
      name = `${base}-${n++}`;
    }
    usedNames.add(name);
    files.push({ path: `writeups/${name}.md`, content: writeupToMarkdown(w) });
  }

  const indexLines: string[] = [
    `# ${author.displayName || author.handle} — CTF & Security Writeups`,
    '',
    `Security writeups by **${author.displayName || author.handle}** (\`${author.handle}\`).`,
    'Exported from Atlas CTF. Each file documents a challenge, CVE, or bug-bounty finding.',
    '',
    `**${published.length}** ${published.length === 1 ? 'writeup' : 'writeups'}.`,
    '',
    '## Index',
    '',
  ];

  let idx = 0;
  for (const w of published) {
    const file = files[idx++];
    const name = file.path.replace(/^writeups\//, '');
    const tagBits = [w.category.trim(), w.difficulty.trim()].filter(Boolean).join(' · ');
    indexLines.push(`- [${w.title.trim()}](writeups/${name})${tagBits ? ` — ${tagBits}` : ''}`);
  }

  files.unshift({ path: 'README.md', content: indexLines.join('\n') + '\n' });
  return files;
}

/** Package the portfolio files into a .zip Blob ready to commit to a GitHub repo. */
export async function buildPortfolioZipBlob(
  writeups: Writeup[],
  author: PortfolioAuthor
): Promise<Blob> {
  const files = buildPortfolioFiles(writeups, author);
  const zip = new JSZip();
  for (const f of files) zip.file(f.path, f.content);
  return zip.generateAsync({ type: 'blob' });
}
