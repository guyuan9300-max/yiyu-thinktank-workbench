import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('任务删除先确认、后等待服务器权威回执，失败不移除也不提示成功', () => {
  const requestStart = app.indexOf('const requestDeleteTaskRecord');
  const handlerStart = app.indexOf('const handleDeleteTaskRecord', requestStart);
  const confirmStart = app.indexOf('const confirmDeleteTaskRecord', handlerStart);
  assert.ok(requestStart >= 0 && handlerStart > requestStart && confirmStart > handlerStart);

  const requestHandler = app.slice(requestStart, handlerStart);
  const deleteHandler = app.slice(handlerStart, confirmStart);
  assert.match(requestHandler, /setPendingTaskDelete\(\{/);
  assert.doesNotMatch(requestHandler, /handleDeleteTaskRecord\(/);
  assert.match(deleteHandler, /const result = await deleteTask\(deletedId\)/);
  assert.match(deleteHandler, /if \(!result\.deleted\)/);
  assert.ok(
    deleteHandler.indexOf('await deleteTask(deletedId)') < deleteHandler.indexOf("flash('success', '任务已删除')"),
    'success must be announced only after the authoritative delete response',
  );
  const failureBranch = deleteHandler.slice(deleteHandler.indexOf('} catch (err)'));
  assert.match(failureBranch, /任务仍保留，可直接重试/);
  assert.doesNotMatch(failureBranch, /setTasks\(\(prev\) => prev\.filter/);
  assert.doesNotMatch(failureBranch, /closeTaskModal/);
  assert.doesNotMatch(failureBranch, /resetTaskDraft/);
});

test('删除确认提交时保持弹窗并锁住重复点击，失败后可重试', () => {
  assert.match(app, /if \(!pendingTaskDelete \|\| isDeletingTaskRecord\) return/);
  assert.match(app, /disabled=\{isDeletingTaskRecord\}/);
  assert.match(app, /\{isDeletingTaskRecord \? '正在删除…' : '确认删除'\}/);
});
