import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  collection,
  deleteDoc,
  doc,
  onSnapshot,
  query,
  serverTimestamp,
  setDoc,
  updateDoc,
  where,
} from 'firebase/firestore';
import {
  LogOut,
  Moon,
  Sun,
} from 'lucide-react';
import { db, firebaseConfigured, handleFirestoreError, OperationType } from './firebase';
import { AuthProvider, useAuth } from './contexts/AuthContext';
import { ErrorBoundary } from './components/ErrorBoundary';
import { AuthGate } from './components/AuthGate';
import { CurriculumView } from './components/CurriculumView';
import { ArchiveExplorerView } from './components/ArchiveExplorerView';
import { DashboardView } from './components/DashboardView';
import { SwarmView } from './components/SwarmView';
import { AdminOrganizerView } from './components/AdminOrganizerView';
import { shownHandle, useHideName } from './privacy';
import { WriteupsView } from './components/WriteupsView';
import { PracticeView } from './components/PracticeView';
import { IedNav, buildIedNavItems } from './components/IedNav';
import { NIGHTMARE_SEED_CHALLENGES } from './data/nightmareModules';
import { PRACTICE_TARGETS } from './data/practiceTargets';
import { useSwarm } from './hooks/useSwarm';
import { buildStarterNightmareZip, parseZipBlob } from './utils/ctfUtils';
import { buildPortfolioZipBlob } from './utils/writeupExport';
import type {
  Challenge,
  PracticeProgress,
  PracticeStatus,
  UserProfile,
  UserProgress,
  UserRole,
  WorkspaceView,
  Writeup,
  WriteupSeed,
  ZipEntryItem,
} from './types';

/** One workbench per account: a new key drops every piece of the last account's screen state. */
function AccountWorkbench() {
  const { firebaseUser } = useAuth();
  return <AtlasWorkbench key={firebaseUser?.uid ?? 'signed-out'} />;
}

function AtlasWorkbench() {
  const { firebaseUser, profile, loading, needsProfileSetup, logout } = useAuth();
  const [hideName, toggleHideName] = useHideName();

  const [darkMode, setDarkMode] = useState(true);
  const [activeView, setActiveView] = useState<WorkspaceView>('curriculum');
  // Hidden hexstrike tools dashboard: revealed only by Ctrl+Shift+S, re-hidden each launch.
  const [dashboardUnlocked, setDashboardUnlocked] = useState(false);
  // Admin tab: revealed only by the q-w-e-r key sequence once the dashboard is unlocked.
  // Obscurity on top of the real Firebase login + RBAC gate — not a security boundary itself.
  const [adminUnlocked, setAdminUnlocked] = useState(false);
  const [selectedChallengeId, setSelectedChallengeId] = useState<string | null>(
    NIGHTMARE_SEED_CHALLENGES[0].id
  );

  // Nightmare.zip client archive state
  const [archiveName, setArchiveName] = useState('Nightmare.zip (Starter Edition)');
  const [archiveBlob, setArchiveBlob] = useState<Blob | null>(null);
  const [archiveEntries, setArchiveEntries] = useState<ZipEntryItem[]>([]);
  const [selectedZipPath, setSelectedZipPath] = useState<string | null>(null);

  // Firestore synced state
  const [cloudChallenges, setCloudChallenges] = useState<Challenge[]>([]);
  const [myProgressMap, setMyProgressMap] = useState<Record<string, UserProgress>>({});
  const [allSolvedProgress, setAllSolvedProgress] = useState<UserProgress[]>([]);
  const [allUsers, setAllUsers] = useState<UserProfile[]>([]);
  const [myWriteups, setMyWriteups] = useState<Writeup[]>([]);
  const [practiceStatusById, setPracticeStatusById] = useState<Record<string, PracticeStatus>>({});
  const [writeupSeed, setWriteupSeed] = useState<WriteupSeed | null>(null);
  const [focusBanner, setFocusBanner] = useState<string | null>(null);

  // Sync HTML .dark class cleanly
  useEffect(() => {
    const root = document.documentElement;
    if (darkMode) root.classList.add('dark');
    else root.classList.remove('dark');
  }, [darkMode]);

  // Ctrl+Shift+S reveals the hidden hexstrike tools dashboard and jumps to it.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.shiftKey && (e.key === 's' || e.key === 'S')) {
        e.preventDefault();
        setDashboardUnlocked(true);
        setActiveView('dashboard');
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  // Once the dashboard is unlocked, the key sequence q-w-e-r reveals the Admin tab.
  // TODO(admin-auth): replace this obscurity unlock with a real WebAuthn passkey /
  //   biometric / hardware-key admin sign-in (see memory: ctf-dashboard-admin-passkey-plan).
  useEffect(() => {
    if (!dashboardUnlocked || adminUnlocked) return;
    const seq = ['q', 'w', 'e', 'r'];
    let idx = 0;
    const onKey = (e: KeyboardEvent) => {
      const el = document.activeElement as HTMLElement | null;
      const tag = el?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || el?.isContentEditable) return;
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const k = e.key.toLowerCase();
      idx = k === seq[idx] ? idx + 1 : k === seq[0] ? 1 : 0;
      if (idx === seq.length) {
        setAdminUnlocked(true);
        idx = 0;
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [dashboardUnlocked, adminUnlocked]);

  // Load built-in starter Nightmare.zip on mount
  const loadStarterArchive = useCallback(async () => {
    const { blob, entries } = await buildStarterNightmareZip();
    setArchiveName('Nightmare.zip (Starter Edition)');
    setArchiveBlob(blob);
    setArchiveEntries(entries);
    const firstBin = entries.find((e) => e.isElf) || entries.find((e) => !e.dir);
    setSelectedZipPath(firstBin?.path ?? null);
  }, []);

  useEffect(() => {
    void loadStarterArchive();
  }, [loadStarterArchive]);

  // Real-time /swarm WebSocket hook
  const swarm = useSwarm({
    profile: profile && profile.status === 'active' ? profile : null,
    activeView,
    activeChallengeId: selectedChallengeId,
    onRemoteFocus: (challengeId, fromHandle) => {
      setSelectedChallengeId(challengeId);
      setActiveView('curriculum');
      setFocusBanner(`@${fromHandle} focused Swarm on ${challengeId}`);
      window.setTimeout(() => setFocusBanner(null), 5000);
    },
  });

  // Subscribe to Firestore challenges (only when authenticated & active)
  useEffect(() => {
    if (!firebaseUser || !profile || profile.status !== 'active') return;

    const bootstrapAdminEmail = (import.meta.env.VITE_ATLAS_BOOTSTRAP_ADMIN_EMAIL || '').toLowerCase();
    const isBootstrapAdmin =
      !!bootstrapAdminEmail &&
      firebaseUser.email?.toLowerCase() === bootstrapAdminEmail &&
      firebaseUser.emailVerified;

    const q = isBootstrapAdmin
      ? query(collection(db, 'challenges'))
      : query(collection(db, 'challenges'), where('published', '==', true));

    const unsub = onSnapshot(
      q,
      (snap) => {
        const list = snap.docs.map((d) => d.data() as Challenge);
        setCloudChallenges(list);
      },
      (error) => {
        handleFirestoreError(error, OperationType.LIST, 'challenges');
      }
    );

    // Organizers also subscribe to their own draft challenges
    let unsubOwnDrafts: (() => void) | null = null;
    if (profile.role === 'organizer' && !isBootstrapAdmin) {
      const ownQ = query(
        collection(db, 'challenges'),
        where('authorUid', '==', firebaseUser.uid)
      );
      unsubOwnDrafts = onSnapshot(
        ownQ,
        (snap) => {
          const ownList = snap.docs.map((d) => d.data() as Challenge);
          setCloudChallenges((prev) => {
            const map = new Map<string, Challenge>();
            for (const c of prev) map.set(c.id, c);
            for (const c of ownList) map.set(c.id, c);
            return Array.from(map.values());
          });
        },
        (error) => {
          handleFirestoreError(error, OperationType.LIST, 'challenges');
        }
      );
    }

    return () => {
      unsub();
      if (unsubOwnDrafts) unsubOwnDrafts();
    };
  }, [firebaseUser?.uid, profile?.role, profile?.status]);

  // Subscribe to user's own progress
  useEffect(() => {
    if (!firebaseUser || !profile || profile.status !== 'active') return;

    const q = query(
      collection(db, 'progress'),
      where('uid', '==', firebaseUser.uid)
    );
    const unsub = onSnapshot(
      q,
      (snap) => {
        const map: Record<string, UserProgress> = {};
        for (const d of snap.docs) {
          const item = { id: d.id, ...(d.data() as Omit<UserProgress, 'id'>) };
          map[item.challengeId] = item;
        }
        setMyProgressMap(map);
      },
      (error) => {
        handleFirestoreError(error, OperationType.LIST, 'progress');
      }
    );
    return () => unsub();
  }, [firebaseUser?.uid, profile?.status]);

  // Subscribe to verified solved scoreboard entries
  useEffect(() => {
    if (!firebaseUser || !profile || profile.status !== 'active') return;

    const q = query(collection(db, 'progress'), where('status', '==', 'solved'));
    const unsub = onSnapshot(
      q,
      (snap) => {
        setAllSolvedProgress(
          snap.docs.map((d) => ({
            id: d.id,
            ...(d.data() as Omit<UserProgress, 'id'>),
          }))
        );
      },
      (error) => {
        handleFirestoreError(error, OperationType.LIST, 'progress');
      }
    );
    return () => unsub();
  }, [firebaseUser?.uid, profile?.status]);

  // Subscribe to the signed-in user's own writeups
  useEffect(() => {
    // Drop the previous account's writeups before (re)subscribing or signing out, so one user's
    // data can never be shown or exported under another account while the first snapshot loads.
    setMyWriteups([]);
    if (!firebaseUser || !profile || profile.status !== 'active') return;

    const q = query(collection(db, 'writeups'), where('uid', '==', firebaseUser.uid));
    const unsub = onSnapshot(
      q,
      (snap) => {
        setMyWriteups(snap.docs.map((d) => d.data() as Writeup));
      },
      (error) => {
        handleFirestoreError(error, OperationType.LIST, 'writeups');
      }
    );
    return () => unsub();
  }, [firebaseUser?.uid, profile?.status]);

  // Subscribe to the signed-in user's own practice-target status
  useEffect(() => {
    // Drop the previous account's practice status before (re)subscribing or signing out.
    setPracticeStatusById({});
    if (!firebaseUser || !profile || profile.status !== 'active') return;

    const q = query(collection(db, 'practice'), where('uid', '==', firebaseUser.uid));
    const unsub = onSnapshot(
      q,
      (snap) => {
        const map: Record<string, PracticeStatus> = {};
        snap.docs.forEach((d) => {
          const p = d.data() as PracticeProgress;
          if (p.targetId) map[p.targetId] = p.status;
        });
        setPracticeStatusById(map);
      },
      (error) => {
        handleFirestoreError(error, OperationType.LIST, 'practice');
      }
    );
    return () => unsub();
  }, [firebaseUser?.uid, profile?.status]);

  // Subscribe to users list for Admin panel
  useEffect(() => {
    if (!firebaseUser || !profile || profile.role !== 'admin') return;

    const bootstrapAdminEmail = (import.meta.env.VITE_ATLAS_BOOTSTRAP_ADMIN_EMAIL || '').toLowerCase();
    const isBootstrapAdmin =
      !!bootstrapAdminEmail &&
      firebaseUser.email?.toLowerCase() === bootstrapAdminEmail &&
      firebaseUser.emailVerified;

    const q = isBootstrapAdmin
      ? query(collection(db, 'users'))
      : query(collection(db, 'users'), where('status', '==', 'active'));

    const unsub = onSnapshot(
      q,
      (snap) => {
        setAllUsers(snap.docs.map((d) => d.data() as UserProfile));
      },
      (error) => {
        handleFirestoreError(error, OperationType.LIST, 'users');
      }
    );
    return () => unsub();
  }, [firebaseUser?.uid, profile?.role]);

  // Merge cloud challenges with built-in Nightmare syllabus seeds (cloud takes precedence)
  const firestoreChallengeIds = useMemo(
    () => new Set(cloudChallenges.map((c) => c.id)),
    [cloudChallenges]
  );

  const mergedChallenges = useMemo(() => {
    const map = new Map<string, Challenge>();
    for (const seed of NIGHTMARE_SEED_CHALLENGES) {
      map.set(seed.id, seed);
    }
    for (const cloud of cloudChallenges) {
      const seedPreset = NIGHTMARE_SEED_CHALLENGES.find((s) => s.id === cloud.id)?.stackPreset;
      map.set(cloud.id, { ...cloud, stackPreset: seedPreset });
    }
    return Array.from(map.values()).sort((a, b) =>
      a.moduleNum.localeCompare(b.moduleNum, undefined, { numeric: true })
    );
  }, [cloudChallenges]);

  const handleImportZipFile = async (file: File) => {
    const entries = await parseZipBlob(file);
    setArchiveName(file.name);
    setArchiveBlob(file);
    setArchiveEntries(entries);
    const firstFile = entries.find((e) => e.isElf) || entries.find((e) => !e.dir);
    setSelectedZipPath(firstFile?.path ?? null);
    setActiveView('archive');
  };

  const handleDownloadCurrentArchive = () => {
    if (!archiveBlob) return;
    const url = URL.createObjectURL(archiveBlob);
    const a = document.createElement('a');
    a.href = url;
    a.download = archiveName.endsWith('.zip') ? archiveName : 'Nightmare.zip';
    a.click();
    URL.revokeObjectURL(url);
  };

  const handleOpenArchivePath = (zipPath: string) => {
    const exact = archiveEntries.find((e) => e.path === zipPath);
    if (exact) {
      setSelectedZipPath(exact.path);
    } else {
      const fileName = zipPath.split('/').pop() || '';
      const fuzzy = archiveEntries.find((e) => !e.dir && e.path.endsWith(fileName));
      if (fuzzy) setSelectedZipPath(fuzzy.path);
    }
    setActiveView('archive');
  };

  const handleSaveProgress = async (params: {
    challenge: Challenge;
    status: 'unsolved' | 'in_progress' | 'solved';
    notes: string;
    pointsEarned: number;
  }) => {
    if (!firebaseUser || !profile) return;
    const docId = `${firebaseUser.uid}_${params.challenge.id}`.replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 128);
    const existing = myProgressMap[params.challenge.id];
    const path = `progress/${docId}`;

    try {
      if (!existing) {
        await setDoc(doc(db, 'progress', docId), {
          uid: firebaseUser.uid,
          handle: profile.handle,
          challengeId: params.challenge.id,
          status: params.status,
          notes: params.notes.slice(0, 4000),
          pointsEarned: params.pointsEarned,
          createdAt: serverTimestamp(),
          updatedAt: serverTimestamp(),
        });
      } else if (existing.status === 'solved' && profile.role !== 'admin') {
        // Terminal state rule: only notes/handle/updatedAt change once solved
        await updateDoc(doc(db, 'progress', docId), {
          handle: profile.handle,
          notes: params.notes.slice(0, 4000),
          updatedAt: serverTimestamp(),
        });
      } else {
        await updateDoc(doc(db, 'progress', docId), {
          handle: profile.handle,
          status: params.status,
          notes: params.notes.slice(0, 4000),
          pointsEarned: params.pointsEarned,
          updatedAt: serverTimestamp(),
        });
      }
    } catch (error) {
      handleFirestoreError(error, existing ? OperationType.UPDATE : OperationType.CREATE, path);
    }
  };

  const handleSaveWriteup = async (writeup: Writeup, isUpdate: boolean) => {
    if (!firebaseUser) return;
    const path = `writeups/${writeup.id}`;
    const editable = {
      handle: writeup.handle,
      title: writeup.title,
      sourceType: writeup.sourceType,
      challengeId: writeup.challengeId,
      platform: writeup.platform,
      refUrl: writeup.refUrl,
      category: writeup.category,
      difficulty: writeup.difficulty,
      tags: writeup.tags,
      body: writeup.body,
      published: writeup.published,
    };
    try {
      if (isUpdate) {
        await updateDoc(doc(db, 'writeups', writeup.id), {
          ...editable,
          updatedAt: serverTimestamp(),
        });
      } else {
        await setDoc(doc(db, 'writeups', writeup.id), {
          id: writeup.id,
          uid: firebaseUser.uid,
          ...editable,
          createdAt: serverTimestamp(),
          updatedAt: serverTimestamp(),
        });
      }
    } catch (error) {
      handleFirestoreError(error, isUpdate ? OperationType.UPDATE : OperationType.CREATE, path);
    }
  };

  const handleDeleteWriteup = async (writeupId: string) => {
    const path = `writeups/${writeupId}`;
    try {
      await deleteDoc(doc(db, 'writeups', writeupId));
    } catch (error) {
      handleFirestoreError(error, OperationType.DELETE, path);
    }
  };

  const handleExportPortfolio = async () => {
    if (!profile) return;
    const blob = await buildPortfolioZipBlob(myWriteups, {
      handle: profile.handle,
      displayName: profile.displayName,
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${profile.handle || 'atlas'}-writeups.zip`;
    a.click();
    URL.revokeObjectURL(url);
  };

  // Set (or clear) the signed-in user's status for one practice target.
  const handleSetPracticeStatus = async (targetId: string, status: PracticeStatus) => {
    if (!firebaseUser) return;
    const safeId = `${firebaseUser.uid}_${targetId}`.replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 128);
    const path = `practice/${safeId}`;
    try {
      if (status === 'todo') {
        // 'todo' is the absence of a record — delete it to keep the collection lean.
        if (practiceStatusById[targetId]) {
          await deleteDoc(doc(db, 'practice', safeId));
        }
        return;
      }
      if (practiceStatusById[targetId]) {
        await updateDoc(doc(db, 'practice', safeId), {
          status,
          updatedAt: serverTimestamp(),
        });
      } else {
        await setDoc(doc(db, 'practice', safeId), {
          id: safeId,
          uid: firebaseUser.uid,
          targetId,
          status,
          createdAt: serverTimestamp(),
          updatedAt: serverTimestamp(),
        });
      }
    } catch (error) {
      handleFirestoreError(error, OperationType.UPDATE, path);
    }
  };

  // A practice card asked to be written up: prefill a draft and jump to Writeups.
  const handleWriteUpTarget = (seed: WriteupSeed) => {
    setWriteupSeed(seed);
    setActiveView('writeups');
  };

  const handleSaveChallenge = async (
    challengeData: Omit<
      Challenge,
      'createdAt' | 'updatedAt' | 'authorUid' | 'stackPreset' | 'sampleFlag'
    >,
    isUpdate: boolean
  ) => {
    if (!firebaseUser) return;
    const path = `challenges/${challengeData.id}`;
    try {
      if (isUpdate) {
        await updateDoc(doc(db, 'challenges', challengeData.id), {
          moduleNum: challengeData.moduleNum,
          moduleName: challengeData.moduleName,
          title: challengeData.title,
          category: challengeData.category,
          difficulty: challengeData.difficulty,
          arch: challengeData.arch,
          points: challengeData.points,
          summary: challengeData.summary,
          objective: challengeData.objective,
          zipPath: challengeData.zipPath,
          flagHash: challengeData.flagHash,
          flagHint: challengeData.flagHint,
          published: challengeData.published,
          mitigations: challengeData.mitigations,
          exploitTemplate: challengeData.exploitTemplate,
          updatedAt: serverTimestamp(),
        });
      } else {
        await setDoc(doc(db, 'challenges', challengeData.id), {
          ...challengeData,
          authorUid: firebaseUser.uid,
          createdAt: serverTimestamp(),
          updatedAt: serverTimestamp(),
        });
      }
    } catch (error) {
      handleFirestoreError(error, isUpdate ? OperationType.UPDATE : OperationType.CREATE, path);
    }
  };

  const handleDeleteChallenge = async (challengeId: string) => {
    const path = `challenges/${challengeId}`;
    try {
      await deleteDoc(doc(db, 'challenges', challengeId));
    } catch (error) {
      handleFirestoreError(error, OperationType.DELETE, path);
    }
  };

  const handleSeedNightmareModules = async () => {
    if (!firebaseUser) return;
    for (const seed of NIGHTMARE_SEED_CHALLENGES) {
      if (firestoreChallengeIds.has(seed.id)) continue;
      const { stackPreset: _sp, sampleFlag: _sf, ...clean } = seed;
      await handleSaveChallenge(clean, false);
    }
  };

  const handleUpdateUserRole = async (targetUser: UserProfile, nextRole: UserRole) => {
    if (!firebaseUser) return;
    const userPath = `users/${targetUser.uid}`;
    try {
      await updateDoc(doc(db, 'users', targetUser.uid), {
        role: nextRole,
        requestedRole: 'none',
        updatedAt: serverTimestamp(),
      });
    } catch (error) {
      handleFirestoreError(error, OperationType.UPDATE, userPath);
    }

    // Keep trusted /admins and /organizers RBAC registries in lockstep
    const adminRef = doc(db, 'admins', targetUser.uid);
    const orgRef = doc(db, 'organizers', targetUser.uid);

    try {
      if (nextRole === 'admin') {
        await setDoc(adminRef, {
          uid: targetUser.uid,
          grantedBy: firebaseUser.uid,
          createdAt: serverTimestamp(),
        });
        await deleteDoc(orgRef).catch(() => {});
      } else if (nextRole === 'organizer') {
        await setDoc(orgRef, {
          uid: targetUser.uid,
          grantedBy: firebaseUser.uid,
          createdAt: serverTimestamp(),
        });
        await deleteDoc(adminRef).catch(() => {});
      } else {
        await deleteDoc(adminRef).catch(() => {});
        await deleteDoc(orgRef).catch(() => {});
      }
    } catch (error) {
      handleFirestoreError(error, OperationType.WRITE, `roles/${targetUser.uid}`);
    }
  };

  const handleToggleUserStatus = async (targetUser: UserProfile) => {
    const nextStatus = targetUser.status === 'active' ? 'suspended' : 'active';
    const path = `users/${targetUser.uid}`;
    try {
      await updateDoc(doc(db, 'users', targetUser.uid), {
        status: nextStatus,
        updatedAt: serverTimestamp(),
      });
    } catch (error) {
      handleFirestoreError(error, OperationType.UPDATE, path);
    }
  };

  if (loading) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-slate-50 dark:bg-[#141019] text-sm text-slate-500">
        Initializing IED...
      </div>
    );
  }

  if (!firebaseUser || needsProfileSetup || !profile || profile.status === 'suspended' || !firebaseUser.emailVerified) {
    return <AuthGate />;
  }

  const totalPoints = Object.values(myProgressMap)
    .filter((p) => p.status === 'solved')
    .reduce((sum, p) => sum + p.pointsEarned, 0);

  // Nav is built conditionally: Dashboard appears only after Ctrl+Shift+S, Admin only
  // after the q-w-e-r sequence. Tooling is absorbed into the Dashboard; Swarm is dropped
  // (covered by the unified Swarm Board in Operations / Conduit / Workflows).
  const navItems = buildIedNavItems({
    dashboardUnlocked,
    adminUnlocked,
    adminLabel: profile.role === 'admin' ? 'Admin' : profile.role === 'organizer' ? 'Studio' : 'Standings',
  });

  return (
    <div className="min-h-screen flex flex-col bg-slate-50 dark:bg-[#141019] text-slate-900 dark:text-slate-100">
      {/* Top bar: brand and page tabs */}
      <header className="sticky top-0 z-30 border-b border-slate-200 dark:border-slate-800 bg-white/95 dark:bg-[#141019]/95 backdrop-blur-sm">
        <div className="max-w-[1440px] mx-auto px-6 h-16 flex items-center justify-between gap-8">
          {/* Zone 1: Single-element Brand Wordmark */}
          <button
            type="button"
            onClick={() => setActiveView('curriculum')}
            className="text-lg font-bold font-display tracking-tight text-slate-900 dark:text-slate-100 whitespace-nowrap shrink-0 cursor-pointer"
          >
            IED
          </button>

          {/* Zone 2: the page tabs. Importing a zip lives on the Knowledge page, where it makes sense. */}
          <IedNav items={navItems} active={activeView} onSelect={setActiveView} />
        </div>
      </header>

      {/* Contextual Workspace Strip (below top bar) */}
      <div className="border-b border-slate-200 dark:border-slate-800 bg-slate-100/70 dark:bg-[#141019]">
        <div className="max-w-[1440px] mx-auto px-6 py-2.5 flex flex-wrap items-center justify-between gap-4 text-xs">
          <div className="flex flex-wrap items-center gap-2 text-slate-600 dark:text-slate-400">
            <span className="font-mono font-medium text-slate-900 dark:text-slate-100">
              @{shownHandle(profile.handle, true, hideName)}
            </span>
            <button
              type="button"
              onClick={toggleHideName}
              aria-pressed={!hideName}
              title={hideName ? 'Show my handle' : 'Hide my handle (it comes from your Google name)'}
              className="px-1.5 py-0.5 border border-slate-300 dark:border-slate-700 rounded text-[10px] uppercase tracking-wide hover:border-violet-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet-500"
            >
              {hideName ? 'Show name' : 'Hide name'}
            </button>
            <span aria-hidden="true">·</span>
            <span className="capitalize">{profile.role}</span>
            {profile.teamName && (
              <>
                <span aria-hidden="true">·</span>
                <span>{profile.teamName}</span>
              </>
            )}
            <span aria-hidden="true">·</span>
            <span className="font-mono tabular-nums text-amber-600 dark:text-amber-400">
              {totalPoints} pts
            </span>
            <span aria-hidden="true">·</span>
            <button
              type="button"
              onClick={() => setActiveView('swarm')}
              className="inline-flex items-center gap-1.5 hover:text-slate-900 dark:hover:text-slate-100 cursor-pointer"
            >
              <span
                className={`w-1.5 h-1.5 rounded-full ${
                  swarm.status === 'connected'
                    ? 'bg-emerald-500'
                    : swarm.status === 'reconnecting'
                    ? 'bg-amber-500'
                    : 'bg-slate-400'
                }`}
              />
              <span>
                Swarm {swarm.roomId} ({swarm.roomState.peers.length}{' '}
                {swarm.roomState.peers.length === 1 ? 'session' : 'sessions'} · {swarm.status})
              </span>
            </button>
          </div>

          <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={() => setDarkMode((d) => !d)}
              className="inline-flex items-center gap-1.5 text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-100 cursor-pointer whitespace-nowrap"
            >
              {darkMode ? <Sun className="w-3.5 h-3.5" /> : <Moon className="w-3.5 h-3.5" />}
              {darkMode ? 'Light' : 'Dark'}
            </button>
            <span aria-hidden="true" className="text-slate-300 dark:text-slate-700">
              |
            </span>
            <button
              type="button"
              onClick={() => void logout()}
              className="inline-flex items-center gap-1.5 text-slate-600 dark:text-slate-400 hover:text-red-600 dark:hover:text-red-400 cursor-pointer whitespace-nowrap"
            >
              <LogOut className="w-3.5 h-3.5" />
              Sign Out
            </button>
          </div>
        </div>
      </div>

      {focusBanner && (
        <div className="bg-amber-500/10 border-b border-amber-500/30 text-amber-700 dark:text-amber-300 text-xs py-2 px-6 text-center font-mono">
          {focusBanner}
        </div>
      )}

      {/* Main Content Canvas */}
      <main className="flex-1 max-w-[1440px] w-full mx-auto px-6 py-6">
        {activeView === 'dashboard' && <DashboardView />}

        {activeView === 'curriculum' && (
          <CurriculumView
            challenges={mergedChallenges}
            selectedChallengeId={selectedChallengeId}
            onSelectChallenge={setSelectedChallengeId}
            progressMap={myProgressMap}
            onSaveProgress={handleSaveProgress}
            onOpenArchivePath={handleOpenArchivePath}
            swarmClaims={swarm.roomState.claims}
            swarmSharedNotes={swarm.roomState.sharedNotes}
            mySessionId={swarm.sessionId}
            onToggleSwarmClaim={swarm.toggleClaim}
            onSyncSwarmNote={swarm.syncSharedNote}
            onBroadcastFocus={swarm.broadcastFocus}
            onAnnounceFlag={swarm.announceFlag}
          />
        )}

        {activeView === 'archive' && (
          <ArchiveExplorerView
            archiveName={archiveName}
            entries={archiveEntries}
            selectedPath={selectedZipPath}
            onSelectPath={setSelectedZipPath}
            onImportZipFile={handleImportZipFile}
            onLoadStarterArchive={loadStarterArchive}
            onDownloadCurrentArchive={handleDownloadCurrentArchive}
            onSyncManifestToSwarm={() =>
              swarm.shareArchiveManifest(archiveName, archiveEntries)
            }
            swarmManifest={swarm.roomState.archiveManifest}
          />
        )}

        {activeView === 'practice' && (
          <PracticeView
            targets={PRACTICE_TARGETS}
            statusById={practiceStatusById}
            onSetStatus={handleSetPracticeStatus}
            onWriteUp={handleWriteUpTarget}
          />
        )}

        {activeView === 'writeups' && (
          <WriteupsView
            uid={firebaseUser.uid}
            handle={profile.handle}
            displayName={profile.displayName}
            writeups={myWriteups}
            challenges={mergedChallenges}
            onSave={handleSaveWriteup}
            onDelete={handleDeleteWriteup}
            onExportPortfolio={handleExportPortfolio}
            seed={writeupSeed}
            onSeedConsumed={() => setWriteupSeed(null)}
          />
        )}

        {activeView === 'swarm' && (
          <SwarmView
            roomId={swarm.roomId}
            status={swarm.status}
            roomState={swarm.roomState}
            mySessionId={swarm.sessionId}
            challenges={mergedChallenges}
            onJoinRoom={swarm.joinRoom}
            onSendMessage={swarm.sendMessage}
            onJumpToChallenge={(cid) => {
              setSelectedChallengeId(cid);
              setActiveView('curriculum');
            }}
            onToggleClaim={swarm.toggleClaim}
          />
        )}

        {activeView === 'admin' && (
          <AdminOrganizerView
            currentUser={profile}
            challenges={mergedChallenges}
            firestoreChallengeIds={firestoreChallengeIds}
            allUsers={allUsers}
            allSolvedProgress={allSolvedProgress}
            onSaveChallenge={handleSaveChallenge}
            onDeleteChallenge={handleDeleteChallenge}
            onSeedNightmareModules={handleSeedNightmareModules}
            onUpdateUserRole={handleUpdateUserRole}
            onToggleUserStatus={handleToggleUserStatus}
          />
        )}
      </main>
    </div>
  );
}

export default function App() {
  if (!firebaseConfigured) {
    return (
      <div role="status" style={{ padding: 24, color: '#9e8fb0' }}>
        <h2 style={{ color: '#e0a93a', margin: '0 0 8px' }}>CTF is off in this build</h2>
        <p>This copy of Atlas was built without a Firebase key, so CTF sign-in cannot start.</p>
        <p>
          To turn it on, put VITE_FIREBASE_API_KEY in atlas-rust-desktop\.env (see .env.example) and build again.
        </p>
      </div>
    );
  }
  return (
    <ErrorBoundary>
      <AuthProvider>
        <AccountWorkbench />
      </AuthProvider>
    </ErrorBoundary>
  );
}
