import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('事件线列表和任务编辑器的“编辑”入口真正打开当前态编辑模式', () => {
  assert.match(app, /openEventLineDetail\(selectedEventLineSummary\.id, \{ clarify: true \}\)/);
  assert.match(app, /openEventLineDetail\(el\.id, \{ clarify: true \}\)/);
  assert.match(app, /aria-label="编辑事件线当前态"/);
  assert.match(app, /onClick=\{\(\) => void handleSaveEventLineClarification\(\)\}/);
});

test('事件线当前态保存失败保留草稿与编辑态，成功才退出', () => {
  const start = app.indexOf('const handleSaveEventLineClarification');
  const end = app.indexOf('const handleGenerateEventLineClarification', start);
  assert.ok(start >= 0 && end > start);
  const handler = app.slice(start, end);

  assert.match(handler, /const updated = await updateEventLine/);
  assert.ok(
    handler.indexOf('await updateEventLine') < handler.indexOf('setIsEventLineClarifyMode(false)'),
    'editor may close only after the authoritative update succeeds',
  );
  const failureBranch = handler.slice(handler.indexOf('} catch (error)'));
  assert.doesNotMatch(failureBranch, /setIsEventLineClarifyMode\(false\)/);
  assert.doesNotMatch(failureBranch, /setEventLineClarificationDraft/);
});

test('本地权威工作空间不会因缺少云登录而清空事件线缓存', () => {
  const marker = app.indexOf('const shouldClearEventLines');
  const end = app.indexOf('// 自定义下拉菜单', marker);
  assert.ok(marker >= 0 && end > marker);
  const effect = app.slice(marker, end);

  assert.match(effect, /authState\.sessionMode === 'cloud'/);
  assert.match(effect, /!hasRawAuthenticatedSession \|\| isLocalDraftSessionUser\(authState\.user\)/);
  assert.doesNotMatch(effect, /authState\.sessionMode !== 'cloud'/);
});
