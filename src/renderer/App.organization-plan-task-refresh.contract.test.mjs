import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const appSource = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');
const planSource = readFileSync(
  new URL('./components/plan_workshop/PlanWorkshopView.tsx', import.meta.url),
  'utf8',
);

test('saving an explicit plan link emits a refresh receipt to the plan workshop', () => {
  assert.match(appSource, /setPlanWorkshopTaskRefreshRevision\(\(revision\) => revision \+ 1\)/);
  assert.match(appSource, /taskRefreshRevision=\{planWorkshopTaskRefreshRevision\}/);
});

test('the plan workshop reloads counts and selected tasks on a refresh receipt', () => {
  assert.match(planSource, /taskRefreshRevision\?: number/);
  assert.match(planSource, /\}, \[taskRefreshRevision\]\);/);
  assert.match(planSource, /void fetchTasksForItem\(selectedItemId\)/);
});
