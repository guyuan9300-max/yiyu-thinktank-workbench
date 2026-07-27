export type IntelligenceLifecycleLane = 'items' | 'refreshRuns' | 'manualRefresh';

export type IntelligenceScopeGuard = {
  scopeKey: string;
  scopeGeneration: number;
  isCurrent: () => boolean;
};

export type IntelligenceLaneGuard = IntelligenceScopeGuard & {
  lane: IntelligenceLifecycleLane;
  generation: number;
};

export type IntelligenceScopeLifecycle = {
  transitionScope: (nextScopeKey: string) => boolean;
  captureScope: () => IntelligenceScopeGuard;
  beginLane: (lane: IntelligenceLifecycleLane) => IntelligenceLaneGuard;
  invalidateLane: (lane: IntelligenceLifecycleLane) => void;
};

export function createIntelligenceScopeLifecycle(initialScopeKey?: string): IntelligenceScopeLifecycle;
