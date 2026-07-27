import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';

const appSource = await readFile(new URL('./App.tsx', import.meta.url), 'utf8');
const strategicSource = await readFile(
  new URL('./components/strategic_accompaniment/StrategicBrainView.tsx', import.meta.url),
  'utf8',
);

test('strategic thought task promotion preserves provenance and records the task receipt', () => {
  assert.match(appSource, /pendingStrategicTaskDraftRef/);
  assert.match(appSource, /sourceType:[\s\S]*'strategic_thought'/);
  assert.match(appSource, /sourceId:[\s\S]*strategicTaskDraftSnapshot\?\.thoughtId/);
  assert.match(appSource, /`strategic-thought:\$\{strategicTaskDraftSnapshot\.clientId/);
  assert.match(appSource, /action: 'mark_task_created'/);
  assert.match(appSource, /taskId: savedTask\.id/);
});

test('task-created thoughts cannot create duplicate tasks from either card action', () => {
  assert.match(strategicSource, /const isTaskCreated = thought\.status === 'task_created'/);
  assert.match(strategicSource, /if \(isTaskCreated\) return/);
  assert.equal((strategicSource.match(/disabled=\{isTaskCreated\}/g) || []).length, 2);
  assert.equal((strategicSource.match(/\{isTaskCreated \? '已转任务' : '转为任务'\}/g) || []).length, 2);
});
