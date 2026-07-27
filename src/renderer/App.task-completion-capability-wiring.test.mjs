import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');
const card = fs.readFileSync(
  new URL('./components/tasks/TaskListCard.tsx', import.meta.url),
  'utf8',
);

test('任务列表、日历和批量完成统一服从服务器投影的 updateProgress 权限', () => {
  const start = app.indexOf('function taskCanToggleCompletion');
  const end = app.indexOf('function taskMatchesTimeRange', start);
  assert.ok(start >= 0 && end > start);
  const helper = app.slice(start, end);

  assert.match(helper, /Array\.isArray\(task\.viewerCapabilities\)/);
  assert.match(helper, /return task\.viewerCapabilities\.includes\('updateProgress'\)/);
  assert.ok(
    helper.indexOf('viewerCapabilities') < helper.indexOf('task.ownerId === userId'),
    'server capability must take precedence over the legacy identity fallback',
  );
  assert.match(app, /canToggleCompletion: taskCanToggleCompletion\(task, currentSessionUser\?\.id\)/);
  assert.match(app, /const canToggleCompletion = taskCanToggleCompletion\(task, currentSessionUser\?\.id\)/);
  assert.match(app, /selectedListTasks\.filter\([\s\S]*?taskCanToggleCompletion\(task, currentSessionUser\?\.id\)/);
});

test('任务列表拒绝或更新中状态给出可见原因，不再无提示禁用', () => {
  assert.match(card, /title=\{!canToggleCompletion \? '当前身份不能更新这条任务' : task\.completionPending \? '正在更新任务状态' : undefined\}/);
});
