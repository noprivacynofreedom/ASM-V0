import React, { useMemo, useState } from 'react';
import { CheckCircle2, Circle, ExternalLink, Loader2, PenLine, Target } from 'lucide-react';
import type { PracticeStatus, PracticeTarget, WriteupSeed } from '../types';

interface PracticeViewProps {
  targets: PracticeTarget[];
  // Map of targetId -> current status (missing = 'todo').
  statusById: Record<string, PracticeStatus>;
  onSetStatus: (targetId: string, status: PracticeStatus) => Promise<void> | void;
  onWriteUp: (seed: WriteupSeed) => void;
}

const STATUS_META: Record<
  PracticeStatus,
  { label: string; chip: string; icon: React.ReactNode }
> = {
  todo: {
    label: 'To do',
    chip: 'bg-slate-400/15 text-slate-500 dark:text-slate-400',
    icon: <Circle className="w-3.5 h-3.5" />,
  },
  attempting: {
    label: 'Attempting',
    chip: 'bg-amber-500/15 text-amber-600 dark:text-amber-400',
    icon: <Loader2 className="w-3.5 h-3.5" />,
  },
  solved: {
    label: 'Solved',
    chip: 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400',
    icon: <CheckCircle2 className="w-3.5 h-3.5" />,
  },
};

const NEXT_STATUS: Record<PracticeStatus, PracticeStatus> = {
  todo: 'attempting',
  attempting: 'solved',
  solved: 'todo',
};

// Open an external URL via the Tauri opener plugin, falling back to window.open.
async function openExternal(url: string) {
  try {
    const mod = await import('@tauri-apps/plugin-opener');
    await mod.openUrl(url);
    return;
  } catch {
    // Not in Tauri, or plugin unavailable — fall back to the webview.
  }
  try {
    window.open(url, '_blank', 'noopener,noreferrer');
  } catch {
    /* ignore */
  }
}

export function PracticeView({
  targets,
  statusById,
  onSetStatus,
  onWriteUp,
}: PracticeViewProps) {
  const [category, setCategory] = useState<string>('All');
  const [statusFilter, setStatusFilter] = useState<'all' | PracticeStatus>('all');

  const categories = useMemo(() => {
    const set = new Set<string>();
    targets.forEach((t) => set.add(t.category));
    return ['All', ...Array.from(set).sort()];
  }, [targets]);

  const counts = useMemo(() => {
    let solved = 0;
    let attempting = 0;
    targets.forEach((t) => {
      const s = statusById[t.id] ?? 'todo';
      if (s === 'solved') solved += 1;
      else if (s === 'attempting') attempting += 1;
    });
    return { solved, attempting, total: targets.length };
  }, [targets, statusById]);

  const visible = useMemo(() => {
    return targets.filter((t) => {
      if (category !== 'All' && t.category !== category) return false;
      const s = statusById[t.id] ?? 'todo';
      if (statusFilter !== 'all' && s !== statusFilter) return false;
      return true;
    });
  }, [targets, category, statusFilter, statusById]);

  const selectCls =
    'rounded-md border border-slate-300 dark:border-slate-700 bg-white dark:bg-[#1b1424] px-2.5 py-1.5 text-xs text-slate-900 dark:text-slate-100 focus:outline-none focus:ring-2 focus:ring-amber-500/50';

  return (
    <div className="space-y-5">
      {/* Header + progress */}
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-2">
            <Target className="w-4 h-4 text-amber-500" />
            Practice
          </h2>
          <p className="mt-1 text-xs text-slate-500 dark:text-slate-400 max-w-xl">
            Real, free, legal places to learn and practice. Track what you are working on, open it in
            your browser, and turn a solve straight into a portfolio writeup.
          </p>
        </div>
        <div className="text-xs text-slate-500 dark:text-slate-400">
          <span className="text-emerald-600 dark:text-emerald-400 font-semibold">{counts.solved}</span>{' '}
          solved ·{' '}
          <span className="text-amber-600 dark:text-amber-400 font-semibold">{counts.attempting}</span>{' '}
          in progress · {counts.total} total
        </div>
      </div>

      {/* Filters */}
      <div className="flex flex-wrap items-center gap-2">
        <select
          className={selectCls}
          value={category}
          onChange={(e) => setCategory(e.target.value)}
          aria-label="Filter by category"
        >
          {categories.map((c) => (
            <option key={c} value={c}>
              {c === 'All' ? 'All categories' : c}
            </option>
          ))}
        </select>
        <select
          className={selectCls}
          value={statusFilter}
          onChange={(e) => setStatusFilter(e.target.value as 'all' | PracticeStatus)}
          aria-label="Filter by status"
        >
          <option value="all">Any status</option>
          <option value="todo">To do</option>
          <option value="attempting">Attempting</option>
          <option value="solved">Solved</option>
        </select>
      </div>

      {/* Cards */}
      {visible.length === 0 ? (
        <p className="text-xs text-slate-500 dark:text-slate-400 py-10 text-center">
          Nothing matches those filters.
        </p>
      ) : (
        <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-3">
          {visible.map((t) => {
            const status = statusById[t.id] ?? 'todo';
            const meta = STATUS_META[status];
            const next = NEXT_STATUS[status];
            return (
              <div
                key={t.id}
                className="flex flex-col rounded-lg border border-slate-200 dark:border-slate-800 bg-white dark:bg-[#1b1424] p-3.5 hover:border-slate-300 dark:hover:border-slate-700 transition-colors"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100 truncate">
                      {t.name}
                    </h3>
                    <div className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400 truncate">
                      {t.platform} · {t.category} · {t.difficulty}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => void onSetStatus(t.id, next)}
                    title={`Mark as ${STATUS_META[next].label}`}
                    className={`shrink-0 inline-flex items-center gap-1 text-[10px] font-semibold px-1.5 py-1 rounded cursor-pointer ${meta.chip}`}
                  >
                    {meta.icon}
                    {meta.label}
                  </button>
                </div>

                <p className="mt-2 text-xs text-slate-600 dark:text-slate-300 leading-relaxed flex-1">
                  {t.summary}
                </p>

                <div className="mt-3 flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => void openExternal(t.url)}
                    className="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-[11px] font-semibold rounded-md bg-amber-500 text-slate-950 hover:bg-amber-400 transition-colors cursor-pointer"
                  >
                    <ExternalLink className="w-3.5 h-3.5" />
                    Open
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      onWriteUp({
                        title: `${t.platform}: ${t.name} — `,
                        platform: t.platform,
                        refUrl: t.url,
                        category: t.category,
                        difficulty: t.difficulty,
                      })
                    }
                    className="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-[11px] font-medium rounded-md border border-slate-300 dark:border-slate-700 text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors cursor-pointer"
                    title="Start a portfolio writeup prefilled for this target"
                  >
                    <PenLine className="w-3.5 h-3.5" />
                    Write up
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
