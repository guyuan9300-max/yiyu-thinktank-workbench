import assert from 'node:assert/strict';
import test from 'node:test';

import { createIntelligenceScopeLifecycle } from './intelligenceScopeLifecycle.mjs';

test('A load and manual refresh become inert immediately after switching to B', () => {
  const lifecycle = createIntelligenceScopeLifecycle();
  lifecycle.transitionScope('sbx|org|client:A');
  const aLoad = lifecycle.beginLane('items');
  const aRuns = lifecycle.beginLane('refreshRuns');
  const aManual = lifecycle.beginLane('manualRefresh');

  assert.equal(aLoad.isCurrent(), true);
  assert.equal(aRuns.isCurrent(), true);
  assert.equal(aManual.isCurrent(), true);

  lifecycle.transitionScope('sbx|org|client:B');
  assert.equal(aLoad.isCurrent(), false);
  assert.equal(aRuns.isCurrent(), false);
  assert.equal(aManual.isCurrent(), false);

  const bLoad = lifecycle.beginLane('items');
  const bRuns = lifecycle.beginLane('refreshRuns');
  assert.equal(bLoad.isCurrent(), true);
  assert.equal(bRuns.isCurrent(), true);
});

test('late finally from an older manual refresh cannot clear a newer operation', () => {
  const lifecycle = createIntelligenceScopeLifecycle('sbx|org|client:B');
  const first = lifecycle.beginLane('manualRefresh');
  const second = lifecycle.beginLane('manualRefresh');

  assert.equal(first.isCurrent(), false);
  assert.equal(second.isCurrent(), true);
  lifecycle.invalidateLane('manualRefresh');
  assert.equal(second.isCurrent(), false);
});

test('same visible client in another sandbox or organization is a new scope', () => {
  const lifecycle = createIntelligenceScopeLifecycle('sbx:A|org:A|client:one');
  const oldLoad = lifecycle.beginLane('items');
  lifecycle.transitionScope('sbx:B|org:A|client:one');
  assert.equal(oldLoad.isCurrent(), false);

  const sandboxBLoad = lifecycle.beginLane('items');
  lifecycle.transitionScope('sbx:B|org:B|client:one');
  assert.equal(sandboxBLoad.isCurrent(), false);
});
