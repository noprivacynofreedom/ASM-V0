import {
  GitBranch,
  Layers,
  LayoutDashboard,
  MessageSquareCode,
  Rocket,
  Shield,
  X,
} from 'lucide-react';
import { ActiveView, OrchestratorState } from '../types/orchestrator';
import { ReadinessSummary } from '../utils/orchestrator';

interface SidebarProps {
  activeView: ActiveView;
  onNavigate: (view: ActiveView) => void;
  state: OrchestratorState;
  readiness: ReadinessSummary;
  mobileOpen: boolean;
  onCloseMobile: () => void;
}

export function Sidebar({
  activeView,
  onNavigate,
  state,
  readiness,
  mobileOpen,
  onCloseMobile,
}: SidebarProps) {
  const navItems: Array<{
    id: ActiveView;
    label: string;
    icon: typeof LayoutDashboard;
    meta?: string;
  }> = [
    {
      id: 'overview',
      label: 'Conduit Dashboard',
      icon: LayoutDashboard,
    },
    {
      id: 'workstreams',
      label: 'Workstreams',
      icon: GitBranch,
      meta: `${readiness.committedCount}/${readiness.selectedCount}`,
    },
    {
      id: 'pipeline',
      label: 'Rollout Pipeline',
      icon: Rocket,
      meta:
        state.pipeline.status === 'live'
          ? '100%'
          : state.pipeline.status === 'awaiting_approval'
            ? 'Gate'
            : `${readiness.featuresVerified}/${readiness.featuresTotal}`,
    },
    {
      id: 'swarm',
      label: 'Swarm Room',
      icon: MessageSquareCode,
      meta: 'live',
    },
    {
      id: 'ctf',
      label: 'Atlas CTF',
      icon: Shield,
      meta: '/ctf',
    },
  ];

  const handleSelect = (view: ActiveView) => {
    onNavigate(view);
    onCloseMobile();
  };

  const sidebarContent = (
    <div className="flex h-full flex-col bg-[#0e0a18] text-[#eef0fa]">
      {/* Clickable Conduit Orchestrator entry element */}
      <div className="flex items-center justify-between border-b border-[#2d2248] px-5 py-4">
        <button
          type="button"
          onClick={() => handleSelect('overview')}
          aria-label="Open Conduit Agent Orchestration Dashboard"
          className="group flex items-center gap-2.5 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#9d6bff] rounded-md"
        >
          <span className="flex h-7 w-7 items-center justify-center rounded-lg border border-[#9d6bff]/30 bg-[#6d28d9]/10 text-[#38bdf8] transition-colors group-hover:border-[#9d6bff]/50 group-hover:bg-[#6d28d9]/20">
            <Layers className="h-4 w-4" aria-hidden="true" />
          </span>
          <span className="text-[16px] font-semibold tracking-tight text-[#eef0fa] whitespace-nowrap group-hover:text-[#38bdf8] transition-colors">
            Conduit
          </span>
        </button>

        <button
          type="button"
          onClick={onCloseMobile}
          aria-label="Close navigation menu"
          className="rounded-md p-1.5 text-[#c4c7df] hover:bg-[#2d2248] hover:text-white lg:hidden"
        >
          <X className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>

      {/* Primary Workspace Navigation */}
      <nav aria-label="Workspace navigation" className="flex-1 space-y-1 px-3 py-4">
        {navItems.map((item) => {
          const Icon = item.icon;
          const isActive = activeView === item.id;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => handleSelect(item.id)}
              aria-current={isActive ? 'page' : undefined}
              className={`flex w-full items-center justify-between gap-3 rounded-lg px-3 py-2.5 text-[13.5px] font-medium transition-colors whitespace-nowrap focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#9d6bff] ${
                isActive
                  ? 'bg-[#2d2248] text-[#eef0fa]'
                  : 'text-[#c4c7df] hover:bg-[#0e0a18] hover:text-[#eef0fa]'
              }`}
            >
              <span className="flex items-center gap-2.5 min-w-0">
                <Icon
                  className={`h-4 w-4 shrink-0 ${isActive ? 'text-[#38bdf8]' : 'text-[#8580a6]'}`}
                  aria-hidden="true"
                />
                <span className="truncate">{item.label}</span>
              </span>
              {item.meta && (
                <span className={`font-mono text-[11.5px] tabular-nums ${isActive ? 'text-[#c4c7df]' : 'text-[#8580a6]'}`}>
                  {item.meta}
                </span>
              )}
            </button>
          );
        })}

        {/* Target Repository & Branch Summary */}
        <div className="mt-6 border-t border-[#2d2248] pt-5 px-2">
          <p className="text-[12px] font-medium text-[#8580a6]">Target Repository</p>
          <p className="mt-1 font-mono text-[12.5px] text-[#eef0fa] truncate">
            {state.projectName}
          </p>
          <p className="mt-0.5 font-mono text-[11px] text-[#8580a6] truncate">
            {state.repoBranch}
          </p>

          <div className="mt-4 space-y-2 border-t border-[#2d2248] pt-4">
            <p className="text-[12px] font-medium text-[#8580a6]">Orchestrated Providers</p>
            <div className="space-y-1.5 text-[12.5px]">
              <div className="flex items-center justify-between text-[#eef0fa]">
                <span>Google Chat & Gemini</span>
                <span className="font-mono text-[11px] tabular-nums text-[#8580a6]">
                  {state.workstreams.filter((w) => w.provider === 'google').length} streams
                </span>
              </div>
              <div className="flex items-center justify-between text-[#eef0fa]">
                <span>ChatGPT / OpenAI</span>
                <span className="font-mono text-[11px] tabular-nums text-[#8580a6]">
                  {state.workstreams.filter((w) => w.provider === 'chatgpt').length} streams
                </span>
              </div>
              <div className="flex items-center justify-between text-[#eef0fa]">
                <span>Local Rust & Ollama</span>
                <span className="font-mono text-[11px] tabular-nums text-[#8580a6]">
                  {state.workstreams.filter((w) => w.provider === 'local').length} streams
                </span>
              </div>
            </div>
          </div>
        </div>
      </nav>

      {/* Bottom Release Readiness Footer */}
      <div className="border-t border-[#2d2248] px-5 py-4">
        <div className="flex items-center justify-between text-[12px]">
          <span className="text-[#c4c7df]">Release Target</span>
          <span className="font-mono text-[11.5px] tabular-nums text-[#eef0fa]">
            {readiness.featuresVerified}/{readiness.featuresTotal} verified
          </span>
        </div>
        <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-[#2d2248]">
          <div
            className="h-full rounded-full bg-[#6d28d9] transition-all duration-300"
            style={{
              width: `${Math.round(
                (readiness.featuresVerified / Math.max(1, readiness.featuresTotal)) * 100
              )}%`,
            }}
          />
        </div>
        <p className="mt-2 font-mono text-[11px] text-[#8580a6] truncate">
          {state.releaseTarget}
        </p>
      </div>
    </div>
  );

  return (
    <>
      {/* Desktop Sidebar */}
      <aside className="hidden w-[252px] shrink-0 border-r border-[#2d2248] lg:block">
        {sidebarContent}
      </aside>

      {/* Mobile Slide-Over Sidebar */}
      {mobileOpen && (
        <div className="fixed inset-0 z-50 flex lg:hidden" role="dialog" aria-modal="true" aria-label="Navigation menu">
          <div
            className="fixed inset-0 bg-black/60 backdrop-blur-xs"
            onClick={onCloseMobile}
          />
          <div className="relative z-10 w-[264px] max-w-[82vw] border-r border-[#2d2248]">
            {sidebarContent}
          </div>
        </div>
      )}
    </>
  );
}
