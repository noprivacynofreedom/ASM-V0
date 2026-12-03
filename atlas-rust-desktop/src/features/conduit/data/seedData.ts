import { OrchestratorState } from '../types/orchestrator';

export function createInitialState(): OrchestratorState {
  return {
    projectName: 'my-project',
    repoBranch: 'main',
    releaseTarget: 'my-project@v0.1.0',
    workstreams: [],
    features: [],
    bundle: {
      version: '0.1.0',
      targetBranch: 'release',
      baseBranch: 'main',
      workstreamIds: [],
      createdAt: null,
      totalFiles: 0,
      totalAdditions: 0,
      totalDeletions: 0,
      providersIncluded: [],
      isReady: false,
    },
    pipeline: {
      runId: '',
      rolloutMode: 'hotsync',
      status: 'idle',
      canaryPercent: 0,
      startedAt: null,
      completedAt: null,
      testSuites: [],
      stages: [],
      runLog: [],
      aiAuditReport: null,
      aiAuditGeneratedAt: null,
    },
    agents: [],
    messages: [],
  };
}
