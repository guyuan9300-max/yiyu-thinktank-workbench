import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');
const panel = fs.readFileSync(
  new URL('./components/mini_panel/MiniPanel.tsx', import.meta.url),
  'utf8',
);

test('迷你面板任务状态写失败会回滚并提示，不再静默保留假状态', () => {
  assert.match(app, /const pendingKey = `\$\{sandboxId\}:\$\{id\}`/);
  assert.match(app, /updateTaskWithOverlay\(target, completionPatch, \{ sandboxId \}\)/);
  assert.match(app, /任务状态更新失败，已恢复原状态/);
  assert.match(app, /pendingTaskIds=\{miniTaskPendingIds\}/);
  assert.match(panel, /disabled=\{!t\.canToggle \|\| pendingTaskIds\?\.has\(t\.id\)\}/);
});

test('迷你面板快速新增失败保留输入并阻止重复提交', () => {
  assert.match(app, /miniQuickAddPendingRef\.current/);
  assert.match(app, /任务创建失败，输入内容已保留/);
  assert.match(app, /return false;/);
  assert.match(panel, /const result = await onQuickAdd\?\.\(text\)/);
  assert.match(panel, /if \(result !== false\) setDraft\(''\)/);
  assert.match(panel, /disabled=\{quickAdding\}/);
});

test('迷你面板快速新增冻结工作空间、幂等去重并落到今天，成功后不会消失', () => {
  assert.match(app, /const operationKey = `\$\{sandboxId\}:\$\{operationId\}`/);
  assert.match(app, /dueDate,\s+deadlineAt: dueDate,\s+ddl: '今天'/s);
  assert.match(app, /sandboxId,\s+idempotencyKey: operationKey/s);
  assert.match(app, /if \(sandboxId === currentTaskSandboxId\(\)\)/);
});

test('迷你面板不再携带生产假任务，且写入口服从服务器授权', () => {
  assert.doesNotMatch(panel, /SAMPLE_TODAY|MiniPanelDemo|测试机构A|测试论坛A/);
  assert.match(app, /viewerCapabilities\?\.includes\('updateProgress'\)/);
  assert.match(app, /viewerCapabilities\?\.includes\('edit'\)/);
  assert.match(panel, /t\.canReschedule/);
});

test('迷你面板打开已失效任务会明确失败且不退出当前面板', () => {
  const start = app.indexOf('const handleMiniOpenTask');
  const end = app.indexOf('const isCloudSession', start);
  assert.ok(start >= 0 && end > start);
  const handler = app.slice(start, end);
  assert.match(handler, /if \(!task\) \{/);
  assert.match(handler, /已删除、已撤权或不在当前工作空间/);
  assert.ok(handler.indexOf('if (!task)') < handler.indexOf('setMiniMode(false)'));
});
