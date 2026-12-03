import type { WorkspaceView } from '../types';

export type IedNavItem = { id: WorkspaceView; label: string };

/**
 * The tabs of the IED page. `curriculum` and `archive` are the ids the page keeps; the names are what the
 * person reads: Learning (the lab syllabus) and Knowledge (the archive explorer).
 * Dashboard shows only after Ctrl+Shift+S, Admin only after the q-w-e-r sequence.
 */
export function buildIedNavItems(opts: { dashboardUnlocked: boolean; adminUnlocked: boolean; adminLabel: string }): IedNavItem[] {
  return [
    ...(opts.dashboardUnlocked ? [{ id: 'dashboard' as WorkspaceView, label: 'Dashboard' }] : []),
    { id: 'curriculum', label: 'Learning' },
    { id: 'archive', label: 'Knowledge' },
    { id: 'practice', label: 'Practice' },
    { id: 'writeups', label: 'Writeups' },
    ...(opts.adminUnlocked ? [{ id: 'admin' as WorkspaceView, label: opts.adminLabel }] : []),
  ];
}

/** The selected tab is purple, like the rest of the app (Writeups, Practice and Dashboard use the same accent). */
export function IedNav({ items, active, onSelect }: { items: IedNavItem[]; active: WorkspaceView; onSelect: (id: WorkspaceView) => void }) {
  return (
    <nav className="flex items-center gap-6 overflow-x-auto" aria-label="IED pages">
      {items.map((item) => {
        const selected = active === item.id;
        return (
          <button
            key={item.id}
            type="button"
            onClick={() => onSelect(item.id)}
            aria-current={selected ? 'page' : undefined}
            className={`text-sm font-medium transition-colors whitespace-nowrap shrink-0 pb-0.5 cursor-pointer ${
              selected
                ? 'text-violet-700 dark:text-violet-300 border-b-2 border-violet-500'
                : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-100'
            }`}
          >
            {item.label}
          </button>
        );
      })}
    </nav>
  );
}
