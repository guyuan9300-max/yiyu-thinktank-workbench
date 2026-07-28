import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('事件线列表和任务编辑器统一打开六标签工作区', () => {
  assert.match(app, /const openEventLineDetail = async \(eventLineId: string\) => \{[\s\S]*setReportEventLineId\(eventLineId\)/);
  assert.match(app, /const handleEditEventLineFromTask = \(\) => \{[\s\S]*setReportEventLineId\(selectedEventLineSummary\.id\)/);
  assert.match(app, /<EventLineReportPanel[\s\S]*eventLineId=\{reportEventLineId\}/);
  assert.match(app, /const ENABLE_LEGACY_EVENT_LINE_DETAIL: boolean = false/);
});

test('事件线结构管理云端成功后才更新本地镜像并关闭弹窗', () => {
  const start = app.indexOf('const handleSaveEventLineStructure');
  const end = app.indexOf('const handleSaveEventLineClarification', start);
  assert.ok(start >= 0 && end > start);
  const handler = app.slice(start, end);

  assert.match(handler, /updated = await reparentEventLine/);
  assert.match(handler, /updated = await updateEventLine/);
  assert.ok(
    handler.indexOf('await updateEventLine') < handler.indexOf('setEventLineStructureDraft(null)'),
    'management dialog may close only after the authoritative update succeeds',
  );
  const failureBranch = handler.slice(handler.lastIndexOf('} catch (error)'));
  assert.doesNotMatch(failureBranch, /setEventLineStructureDraft\(null\)/);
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
