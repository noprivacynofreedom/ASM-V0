import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  Download,
  Edit3,
  Eye,
  FileText,
  Plus,
  Save,
  Trash2,
  X,
} from 'lucide-react';
import type { Challenge, Writeup, WriteupSeed, WriteupSourceType } from '../types';
import { renderMarkdown } from '../utils/miniMarkdown';
import { slugify, uniqueWriteupId } from '../utils/writeupExport';
import './writeups.css';

interface WriteupsViewProps {
  uid: string;
  handle: string;
  displayName: string;
  writeups: Writeup[];
  challenges: Challenge[];
  onSave: (writeup: Writeup, isUpdate: boolean) => Promise<void> | void;
  onDelete: (id: string) => Promise<void> | void;
  onExportPortfolio: () => Promise<void> | void;
  // Optional prefill for a new external writeup (from the Practice view). Consumed once.
  seed?: WriteupSeed | null;
  onSeedConsumed?: () => void;
}

interface DraftState {
  localKey: string; // stable per-draft identity for the save lifecycle (not persisted)
  id: string | null; // null = new
  title: string;
  sourceType: WriteupSourceType;
  challengeId: string;
  platform: string;
  refUrl: string;
  category: string;
  difficulty: string;
  tags: string;
  body: string;
  published: boolean;
}

let draftKeyCounter = 0;
const nextDraftKey = () => String(++draftKeyCounter);

const EMPTY_DRAFT: DraftState = {
  localKey: '',
  id: null,
  title: '',
  sourceType: 'internal',
  challengeId: '',
  platform: '',
  refUrl: '',
  category: '',
  difficulty: 'Beginner',
  tags: '',
  body:
    '## Recon\n\n## Exploitation\n\n```\n# commands / payload\n```\n\n## Flag\n\n## Lessons learned\n',
  published: false,
};

const inputCls =
  'w-full rounded-md border border-slate-300 dark:border-slate-700 bg-white dark:bg-[#1b1424] px-3 py-2 text-sm text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-amber-500/50';
const labelCls = 'block text-xs font-medium text-slate-500 dark:text-slate-400 mb-1';

export function WriteupsView({
  uid,
  handle,
  displayName,
  writeups,
  challenges,
  onSave,
  onDelete,
  onExportPortfolio,
  seed,
  onSeedConsumed,
}: WriteupsViewProps) {
  const [draft, setDraft] = useState<DraftState | null>(null);
  const [showPreview, setShowPreview] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const savingRef = useRef(false); // guards against a second create while the first save is in flight

  // A practice target asked to be written up: open a prefilled external draft once.
  useEffect(() => {
    if (!seed) return;
    setDraft({
      ...EMPTY_DRAFT,
      localKey: nextDraftKey(),
      sourceType: 'external',
      title: seed.title.slice(0, 120),
      platform: seed.platform.slice(0, 64),
      refUrl: seed.refUrl.slice(0, 256),
      category: seed.category.slice(0, 40),
      difficulty: seed.difficulty.slice(0, 24) || 'Beginner',
    });
    setShowPreview(true);
    onSeedConsumed?.();
  }, [seed, onSeedConsumed]);

  const publishedCount = useMemo(
    () => writeups.filter((w) => w.published).length,
    [writeups]
  );

  const sortedWriteups = useMemo(
    () =>
      writeups
        .slice()
        .sort((a, b) => a.title.localeCompare(b.title)),
    [writeups]
  );

  const startNew = () => {
    setSaveError(null);
    setDraft({ ...EMPTY_DRAFT, localKey: nextDraftKey() });
    setShowPreview(true);
  };

  const startEdit = (w: Writeup) => {
    setSaveError(null);
    setDraft({
      localKey: nextDraftKey(),
      id: w.id,
      title: w.title,
      sourceType: w.sourceType,
      challengeId: w.challengeId,
      platform: w.platform,
      refUrl: w.refUrl,
      category: w.category,
      difficulty: w.difficulty,
      tags: w.tags,
      body: w.body,
      published: w.published,
    });
    setShowPreview(true);
  };

  const handleSave = async () => {
    if (!draft || savingRef.current) return;
    // The button stays clickable: a greyed-out button did not say that a title was missing.
    if (draft.title.trim().length < 2) {
      setSaveError(`Add a title (at least 2 characters), then click ${draft.id ? 'Save changes' : 'Create writeup'}.`);
      document.getElementById('wu-title')?.focus();
      return;
    }
    if (draft.body.length > 40000) {
      setSaveError('This writeup is over 40,000 characters. Shorten it before saving — nothing was saved.');
      return;
    }
    const isUpdate = !!draft.id;
    const id = draft.id || uniqueWriteupId(uid, slugify(draft.title), writeups);
    const writeup: Writeup = {
      id,
      uid,
      handle,
      title: draft.title.trim().slice(0, 120),
      sourceType: draft.sourceType,
      challengeId: draft.sourceType === 'internal' ? draft.challengeId.slice(0, 128) : '',
      platform: draft.sourceType === 'external' ? draft.platform.trim().slice(0, 64) : '',
      refUrl: draft.sourceType === 'external' ? draft.refUrl.trim().slice(0, 256) : '',
      category: draft.category.trim().slice(0, 40),
      difficulty: draft.difficulty.trim().slice(0, 24),
      tags: draft.tags.trim().slice(0, 200),
      body: draft.body,
      published: draft.published,
    };
    const submitted = draft;
    savingRef.current = true;
    setSaving(true);
    try {
      await onSave(writeup, isUpdate);
      setSaveError(null);
      // Close only when the draft is unchanged. If the user kept editing the same (new) draft during
      // the save, keep their edits but adopt the saved id so the next save updates instead of duplicating.
      setDraft((cur) => {
        if (cur === submitted) return null;
        if (cur && !cur.id && cur.localKey === submitted.localKey) return { ...cur, id };
        return cur;
      });
    } catch (err) {
      setSaveError('Could not save this writeup — your draft is kept. ' + (err instanceof Error ? err.message : 'Please try again.'));
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  };

  const handleExport = async () => {
    setExporting(true);
    try {
      await onExportPortfolio();
    } finally {
      setExporting(false);
    }
  };

  const previewHtml = useMemo(
    () => (draft ? renderMarkdown(draft.body) : ''),
    [draft]
  );

  return (
    <div className="grid grid-cols-1 lg:grid-cols-[320px_1fr] gap-6">
      {/* Left: list + actions */}
      <aside className="space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100">
            My Writeups
          </h2>
          <span className="text-xs text-slate-500 dark:text-slate-400">
            {writeups.length} total · {publishedCount} published
          </span>
        </div>

        <button
          type="button"
          onClick={startNew}
          className="w-full inline-flex items-center justify-center gap-2 px-3 py-2 text-xs font-semibold rounded-md bg-amber-500 text-slate-950 hover:bg-amber-400 transition-colors cursor-pointer"
        >
          <Plus className="w-3.5 h-3.5" />
          New writeup
        </button>

        <button
          type="button"
          onClick={handleExport}
          disabled={publishedCount === 0 || exporting}
          className="w-full inline-flex items-center justify-center gap-2 px-3 py-2 text-xs font-semibold rounded-md border border-slate-300 dark:border-slate-700 text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          title={
            publishedCount === 0
              ? 'Publish at least one writeup to export your portfolio'
              : 'Download a .zip of your published writeups, ready to commit to GitHub'
          }
        >
          <Download className="w-3.5 h-3.5" />
          {exporting ? 'Exporting…' : 'Export portfolio (.zip)'}
        </button>

        <div className="space-y-1.5 pt-1">
          {sortedWriteups.length === 0 && (
            <p className="text-xs text-slate-500 dark:text-slate-400 py-6 text-center">
              No writeups yet. Start one after you solve a challenge — publish it, then export a
              portfolio folder for your GitHub.
            </p>
          )}
          {sortedWriteups.map((w) => {
            const active = draft?.id === w.id;
            return (
              <button
                key={w.id}
                type="button"
                className={`group w-full text-left rounded-md border px-3 py-2 cursor-pointer transition-colors ${
                  active
                    ? 'border-amber-500 bg-amber-500/5'
                    : 'border-slate-200 dark:border-slate-800 hover:border-slate-300 dark:hover:border-slate-700'
                }`}
                onClick={() => startEdit(w)}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
                      <FileText className="w-3.5 h-3.5 text-slate-400 shrink-0" />
                      <span className="text-sm font-medium text-slate-900 dark:text-slate-100 truncate">
                        {w.title || 'Untitled'}
                      </span>
                    </div>
                    <div className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400 truncate">
                      {w.sourceType === 'external'
                        ? w.platform || 'External'
                        : w.challengeId || 'Internal'}
                      {w.category ? ` · ${w.category}` : ''}
                    </div>
                  </div>
                  <span
                    className={`shrink-0 text-[10px] font-semibold px-1.5 py-0.5 rounded ${
                      w.published
                        ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
                        : 'bg-slate-400/15 text-slate-500 dark:text-slate-400'
                    }`}
                  >
                    {w.published ? 'Published' : 'Draft'}
                  </span>
                </div>
              </button>
            );
          })}
        </div>
      </aside>

      {/* Right: editor */}
      <section className="min-w-0">
        {!draft && (
          <div className="h-full min-h-[320px] flex flex-col items-center justify-center text-center rounded-lg border border-dashed border-slate-300 dark:border-slate-700 p-10">
            <FileText className="w-8 h-8 text-slate-400 mb-3" />
            <p className="text-sm text-slate-600 dark:text-slate-300 max-w-sm">
              Write up what you solved — Atlas challenges, HackMyVM / HTB boxes, CVEs, or
              bug-bounty findings. Publish the good ones and export them as a portfolio folder
              for your real-name GitHub.
            </p>
            <button
              type="button"
              onClick={startNew}
              className="mt-4 inline-flex items-center gap-2 px-4 py-2 text-xs font-semibold rounded-md bg-amber-500 text-slate-950 hover:bg-amber-400 transition-colors cursor-pointer"
            >
              <Plus className="w-3.5 h-3.5" />
              New writeup
            </button>
          </div>
        )}

        {draft && (
          <div className="space-y-4">
            {/* Toolbar */}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={handleSave}
                  disabled={saving}
                  className="inline-flex items-center gap-2 px-3 py-1.5 text-xs font-semibold rounded-md bg-amber-500 text-slate-950 hover:bg-amber-400 transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
                >
                  <Save className="w-3.5 h-3.5" />
                  {draft.id ? 'Save changes' : 'Create writeup'}
                </button>
                <button
                  type="button"
                  onClick={() => setShowPreview((p) => !p)}
                  className="inline-flex items-center gap-2 px-3 py-1.5 text-xs font-medium rounded-md border border-slate-300 dark:border-slate-700 text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer"
                >
                  {showPreview ? <Edit3 className="w-3.5 h-3.5" /> : <Eye className="w-3.5 h-3.5" />}
                  {showPreview ? 'Editor only' : 'Show preview'}
                </button>
              </div>
              <div className="flex items-center gap-2">
                {draft.id && (
                  <button
                    type="button"
                    onClick={() => {
                      if (draft.id) void onDelete(draft.id);
                      setDraft(null);
                    }}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md text-red-600 dark:text-red-400 hover:bg-red-500/10 transition-colors cursor-pointer"
                  >
                    <Trash2 className="w-3.5 h-3.5" />
                    Delete
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setDraft(null)}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer"
                >
                  <X className="w-3.5 h-3.5" />
                  Close
                </button>
              </div>
            </div>

            {saveError && (
              <p role="alert" className="text-xs font-medium text-red-600 dark:text-red-400">
                {saveError}
              </p>
            )}

            {/* Meta fields */}
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div className="sm:col-span-2">
                <label className={labelCls} htmlFor="wu-title">Title</label>
                <input
                  id="wu-title"
                  className={inputCls}
                  value={draft.title}
                  maxLength={120}
                  placeholder="e.g. HackMyVM: Suidy — SUID privesc"
                  onChange={(e) => {
                    setSaveError(null);
                    setDraft({ ...draft, title: e.target.value });
                  }}
                />
              </div>

              <div>
                <label className={labelCls} htmlFor="wu-source">Source</label>
                <select
                  id="wu-source"
                  className={inputCls}
                  value={draft.sourceType}
                  onChange={(e) =>
                    setDraft({ ...draft, sourceType: e.target.value as WriteupSourceType })
                  }
                >
                  <option value="internal">Atlas CTF challenge</option>
                  <option value="external">External (HackMyVM / HTB / CVE / bug bounty)</option>
                </select>
              </div>

              {draft.sourceType === 'internal' ? (
                <div>
                  <label className={labelCls} htmlFor="wu-challenge">Challenge</label>
                  <select
                    id="wu-challenge"
                    className={inputCls}
                    value={draft.challengeId}
                    onChange={(e) => setDraft({ ...draft, challengeId: e.target.value })}
                  >
                    <option value="">— none / general —</option>
                    {challenges.map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.moduleNum} · {c.title}
                      </option>
                    ))}
                  </select>
                </div>
              ) : (
                <div>
                  <label className={labelCls} htmlFor="wu-platform">Platform / reference</label>
                  <input
                    id="wu-platform"
                    className={inputCls}
                    value={draft.platform}
                    maxLength={64}
                    placeholder="HackMyVM · HTB · CVE-2024-1234"
                    onChange={(e) => setDraft({ ...draft, platform: e.target.value })}
                  />
                </div>
              )}

              {draft.sourceType === 'external' && (
                <div className="sm:col-span-2">
                  <label className={labelCls} htmlFor="wu-refurl">Reference URL (optional)</label>
                  <input
                    id="wu-refurl"
                    className={inputCls}
                    value={draft.refUrl}
                    maxLength={256}
                    placeholder="https://hackmyvm.eu/machines/machine.php?vm=Suidy"
                    onChange={(e) => setDraft({ ...draft, refUrl: e.target.value })}
                  />
                </div>
              )}

              <div>
                <label className={labelCls} htmlFor="wu-category">Category</label>
                <input
                  id="wu-category"
                  className={inputCls}
                  value={draft.category}
                  maxLength={40}
                  placeholder="Web · Pwn · Reversing · Privesc · CVE"
                  onChange={(e) => setDraft({ ...draft, category: e.target.value })}
                />
              </div>

              <div>
                <label className={labelCls} htmlFor="wu-difficulty">Difficulty</label>
                <input
                  id="wu-difficulty"
                  className={inputCls}
                  value={draft.difficulty}
                  maxLength={24}
                  placeholder="Beginner · Intermediate · Advanced"
                  onChange={(e) => setDraft({ ...draft, difficulty: e.target.value })}
                />
              </div>

              <div className="sm:col-span-2">
                <label className={labelCls} htmlFor="wu-tags">Tags (comma-separated)</label>
                <input
                  id="wu-tags"
                  className={inputCls}
                  value={draft.tags}
                  maxLength={200}
                  placeholder="linux, suid, privilege-escalation"
                  onChange={(e) => setDraft({ ...draft, tags: e.target.value })}
                />
              </div>
            </div>

            {/* Body editor + preview */}
            <div
              className={`grid gap-3 ${showPreview ? 'grid-cols-1 lg:grid-cols-2' : 'grid-cols-1'}`}
            >
              <div>
                <label className={labelCls} htmlFor="wu-body">Writeup (Markdown)</label>
                <textarea
                  id="wu-body"
                  className={`${inputCls} font-mono text-[13px] leading-relaxed min-h-[360px] resize-y`}
                  value={draft.body}
                  onChange={(e) => setDraft({ ...draft, body: e.target.value })}
                  spellCheck={false}
                />
              </div>
              {showPreview && (
                <div>
                  <label className={labelCls}>Preview</label>
                  <div
                    className="writeup-preview min-h-[360px] rounded-md border border-slate-200 dark:border-slate-800 bg-white dark:bg-[#1b1424] px-4 py-3 text-sm overflow-auto"
                    dangerouslySetInnerHTML={{ __html: previewHtml }}
                  />
                </div>
              )}
            </div>

            {/* Publish toggle */}
            <label className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-200 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={draft.published}
                onChange={(e) => setDraft({ ...draft, published: e.target.checked })}
                className="w-4 h-4 accent-amber-500"
              />
              Published (included in your exported portfolio)
            </label>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              Exported as <span className="font-mono">@{handle}</span> /{' '}
              <span className="font-mono">{displayName || handle}</span> — no email is ever written
              into a writeup or the export.
            </p>
          </div>
        )}
      </section>
    </div>
  );
}
