import test from 'node:test';
import assert from 'node:assert/strict';
import {
  canApplyClientScopedResponse,
  canApplyClientWorkspaceResponse,
} from './clientWorkspaceLoadGuard';

test('rejects stale, mismatched and cross-client workspace responses', () => {
  assert.equal(canApplyClientWorkspaceResponse({
    requestId: 1,
    latestRequestId: 2,
    requestedClientId: 'client-a',
    currentClientId: 'client-a',
    responseClientId: 'client-a',
  }), false);
  assert.equal(canApplyClientWorkspaceResponse({
    requestId: 2,
    latestRequestId: 2,
    requestedClientId: 'client-a',
    currentClientId: 'client-b',
    responseClientId: 'client-a',
  }), false);
  assert.equal(canApplyClientWorkspaceResponse({
    requestId: 2,
    latestRequestId: 2,
    requestedClientId: 'client-a',
    currentClientId: 'client-a',
    responseClientId: 'client-b',
  }), false);
});

test('survives fifty delayed A to B to A switch cycles without stale overwrite', () => {
  let latestRequestId = 0;
  let currentClientId = 'client-a';
  const start = (requestedClientId: string) => ({
    requestId: ++latestRequestId,
    requestedClientId,
  });
  const completes = (request: ReturnType<typeof start>, responseClientId: string) => (
    canApplyClientWorkspaceResponse({
      ...request,
      latestRequestId,
      currentClientId,
      responseClientId,
    })
  );

  for (let cycle = 0; cycle < 50; cycle += 1) {
    currentClientId = 'client-a';
    const firstA = start('client-a');
    currentClientId = 'client-b';
    const clientB = start('client-b');
    currentClientId = 'client-a';
    const finalA = start('client-a');

    assert.equal(completes(clientB, 'client-b'), false, `cycle ${cycle}: B stale response`);
    assert.equal(completes(firstA, 'client-a'), false, `cycle ${cycle}: first A stale response`);
    assert.equal(completes(finalA, 'client-a'), true, `cycle ${cycle}: final A response`);
  }
});

test('rejects a delayed first-A dependent response after switching A to B to A fifty times', () => {
  let latestRequestId = 0;
  let currentClientId = 'client-a';
  const start = (requestedClientId: string) => ({
    requestId: ++latestRequestId,
    requestedClientId,
  });
  const completes = (request: ReturnType<typeof start>) => (
    canApplyClientScopedResponse({
      ...request,
      latestRequestId,
      currentClientId,
    })
  );

  for (let cycle = 0; cycle < 50; cycle += 1) {
    currentClientId = 'client-a';
    const firstA = start('client-a');
    currentClientId = 'client-b';
    const clientB = start('client-b');
    currentClientId = 'client-a';
    const finalA = start('client-a');

    assert.equal(completes(firstA), false, `cycle ${cycle}: first A stale dependent response`);
    assert.equal(completes(clientB), false, `cycle ${cycle}: B stale dependent response`);
    assert.equal(completes(finalA), true, `cycle ${cycle}: final A dependent response`);
  }
});
