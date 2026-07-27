export function createIntelligenceScopeLifecycle(initialScopeKey = '') {
  let scopeKey = initialScopeKey;
  let scopeGeneration = 0;
  const laneGenerations = new Map([
    ['items', 0],
    ['refreshRuns', 0],
    ['manualRefresh', 0],
  ]);

  const invalidateAllLanes = () => {
    for (const [lane, generation] of laneGenerations.entries()) {
      laneGenerations.set(lane, generation + 1);
    }
  };

  return {
    transitionScope(nextScopeKey) {
      if (nextScopeKey === scopeKey) return false;
      scopeKey = nextScopeKey;
      scopeGeneration += 1;
      invalidateAllLanes();
      return true;
    },

    captureScope() {
      const frozenScopeKey = scopeKey;
      const frozenScopeGeneration = scopeGeneration;
      return {
        scopeKey: frozenScopeKey,
        scopeGeneration: frozenScopeGeneration,
        isCurrent: () => (
          scopeKey === frozenScopeKey
          && scopeGeneration === frozenScopeGeneration
        ),
      };
    },

    beginLane(lane) {
      if (!laneGenerations.has(lane)) {
        throw new Error(`Unknown intelligence lifecycle lane: ${lane}`);
      }
      const generation = (laneGenerations.get(lane) || 0) + 1;
      laneGenerations.set(lane, generation);
      const frozenScopeKey = scopeKey;
      const frozenScopeGeneration = scopeGeneration;
      return {
        scopeKey: frozenScopeKey,
        scopeGeneration: frozenScopeGeneration,
        lane,
        generation,
        isCurrent: () => (
          scopeKey === frozenScopeKey
          && scopeGeneration === frozenScopeGeneration
          && laneGenerations.get(lane) === generation
        ),
      };
    },

    invalidateLane(lane) {
      if (!laneGenerations.has(lane)) {
        throw new Error(`Unknown intelligence lifecycle lane: ${lane}`);
      }
      laneGenerations.set(lane, (laneGenerations.get(lane) || 0) + 1);
    },
  };
}
