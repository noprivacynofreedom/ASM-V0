// Entry bundled by e2e_shell_ied_colours.mjs: the real IED tab bar and the real Learning (Curriculum) and
// Knowledge (Archive) pages, without the Firebase sign-in the whole IED page sits behind.
import { createRoot } from 'react-dom/client';
import { useState } from 'react';
import { IedNav, buildIedNavItems } from '../src/features/ctf/components/IedNav';
import { CurriculumView } from '../src/features/ctf/components/CurriculumView';
import { ArchiveExplorerView } from '../src/features/ctf/components/ArchiveExplorerView';
import { NIGHTMARE_SEED_CHALLENGES } from '../src/features/ctf/data/nightmareModules';
import { buildStarterNightmareZip } from '../src/features/ctf/utils/ctfUtils';
import type { WorkspaceView, ZipEntryItem } from '../src/features/ctf/types';

function Harness({ entries }: { entries: ZipEntryItem[] }) {
  const [view, setView] = useState<WorkspaceView>('curriculum');
  const [selected, setSelected] = useState<string | null>(NIGHTMARE_SEED_CHALLENGES[0]?.id ?? null);
  const [zipPath, setZipPath] = useState<string | null>(null);
  const noop = async () => {};
  const items = buildIedNavItems({ dashboardUnlocked: false, adminUnlocked: false, adminLabel: 'Admin' });
  return (
    <div className="feature-pane dark" style={{ minHeight: '100vh' }}>
      <div className="min-h-screen flex flex-col bg-slate-50 dark:bg-[#141019] text-slate-900 dark:text-slate-100">
        <header className="px-6 h-16 flex items-center gap-8">
          <button type="button" className="text-lg font-bold">IED</button>
          <IedNav items={items} active={view} onSelect={setView} />
        </header>
        <main className="flex-1 w-full px-6 py-6">
          {view === 'curriculum' && (
            <CurriculumView
              challenges={NIGHTMARE_SEED_CHALLENGES} selectedChallengeId={selected} onSelectChallenge={setSelected} progressMap={{}}
              onSaveProgress={noop} onOpenArchivePath={(p) => { setZipPath(p); setView('archive'); }} swarmClaims={{}} swarmSharedNotes={{}}
              mySessionId="s1" onToggleSwarmClaim={() => {}} onSyncSwarmNote={() => {}} onBroadcastFocus={() => {}} onAnnounceFlag={() => {}}
            />
          )}
          {view === 'archive' && (
            <ArchiveExplorerView
              archiveName="Nightmare.zip (Starter Edition)" entries={entries} selectedPath={zipPath} onSelectPath={setZipPath} onImportZipFile={noop}
              onLoadStarterArchive={noop} onDownloadCurrentArchive={() => {}} onSyncManifestToSwarm={() => {}} swarmManifest={null}
            />
          )}
          {view !== 'curriculum' && view !== 'archive' && <div>other page</div>}
        </main>
      </div>
    </div>
  );
}

buildStarterNightmareZip().then(({ entries }) => {
  createRoot(document.getElementById('root')!).render(<Harness entries={entries} />);
});
