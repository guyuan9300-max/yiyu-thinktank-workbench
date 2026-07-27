import assert from 'node:assert/strict';
import test from 'node:test';

import {
  runStrategicRefresh,
  strategicRefreshMessage,
} from './strategicRefreshCoordinator.js';

test('does not claim completion while analysis job is only queued', async () => {
  const result = await runStrategicRefresh({
    clientId: 'client-a',
    createAnalysisJob: async () => ({ id: 'job-a', status: 'queued' }),
    getAnalysisJob: async () => ({ id: 'job-a', status: 'queued' }),
    regenerateNarrative: async () => ({ persisted: true }),
    refreshThoughts: async () => ({ items: ['one'] }),
    isCurrentClient: () => true,
    timeoutMs: 0,
    pollIntervalMs: 0,
  });

  assert.equal(result.analysis.status, 'pending');
  assert.match(strategicRefreshMessage(result), /仍在后台进行/);
  assert.doesNotMatch(strategicRefreshMessage(result), /均已完成/);
});

test('reports narrative failure instead of a global success', async () => {
  const result = await runStrategicRefresh({
    clientId: 'client-a',
    createAnalysisJob: async () => ({ id: 'job-a', status: 'completed' }),
    getAnalysisJob: async () => ({ id: 'job-a', status: 'completed' }),
    regenerateNarrative: async () => { throw new Error('持久化回执缺失'); },
    refreshThoughts: async () => ({ items: ['one'] }),
    isCurrentClient: () => true,
  });

  assert.equal(result.narrative.status, 'failed');
  assert.match(strategicRefreshMessage(result), /客户档案.*持久化回执缺失/);
  assert.doesNotMatch(strategicRefreshMessage(result), /均已完成/);
});

test('reports analysis failure even when the other two branches succeed', async () => {
  const result = await runStrategicRefresh({
    clientId: 'client-a',
    createAnalysisJob: async () => ({ id: 'job-a', status: 'failed', error: '证据不足' }),
    getAnalysisJob: async () => ({ id: 'job-a', status: 'failed' }),
    regenerateNarrative: async () => ({ persisted: true }),
    refreshThoughts: async () => ({ items: ['one'] }),
    isCurrentClient: () => true,
  });

  assert.equal(result.analysis.status, 'failed');
  assert.match(strategicRefreshMessage(result), /证据分析.*证据不足/);
});

test('only all three completed branches produce a complete success message', async () => {
  const result = await runStrategicRefresh({
    clientId: 'client-a',
    createAnalysisJob: async () => ({ id: 'job-a', status: 'running' }),
    getAnalysisJob: async () => ({ id: 'job-a', status: 'completed' }),
    regenerateNarrative: async () => ({ persisted: true }),
    refreshThoughts: async () => ({ items: ['one'] }),
    isCurrentClient: () => true,
    pollIntervalMs: 0,
    sleep: async () => undefined,
  });

  assert.equal(strategicRefreshMessage(result), '✓ AI 理解已完整刷新：证据分析、客户档案和判断思考均已完成');
});

test('client switch makes the old result stale and produces no page message', async () => {
  let current = true;
  const result = await runStrategicRefresh({
    clientId: 'client-a',
    createAnalysisJob: async () => ({ id: 'job-a', status: 'running' }),
    getAnalysisJob: async () => ({ id: 'job-a', status: 'completed' }),
    regenerateNarrative: async () => {
      current = false;
      return { persisted: true };
    },
    refreshThoughts: async () => ({ items: ['old-client'] }),
    isCurrentClient: () => current,
    pollIntervalMs: 0,
    sleep: async () => undefined,
  });

  assert.equal(result.stale, true);
  assert.equal(strategicRefreshMessage(result), '');
});
