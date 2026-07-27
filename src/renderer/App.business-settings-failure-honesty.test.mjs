import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');
const api = fs.readFileSync(new URL('./lib/api.ts', import.meta.url), 'utf8');

test('资讯与成长设置失败时保留草稿，成功回执后才清理脏状态', () => {
  assert.match(app, /const \[isTopicsSettingsDraftDirty, setIsTopicsSettingsDraftDirty\] = useState\(false\)/);
  assert.match(app, /const \[isHandbookSettingsDraftDirty, setIsHandbookSettingsDraftDirty\] = useState\(false\)/);
  assert.match(app, /if \(!isTopicsSettingsDraftDirty\) \{\s+setTopicsDraft\(topicsSettingsState\)/);
  assert.match(app, /if \(!isHandbookSettingsDraftDirty\) \{\s+setHandbookDraft\(/);

  const topicsStart = app.indexOf('const handleSaveTopicsSettings');
  const handbookStart = app.indexOf('const handleSaveHandbookSettings', topicsStart);
  const systemStart = app.indexOf('const handleSaveSystemAdminSettings', handbookStart);
  const topicsHandler = app.slice(topicsStart, handbookStart);
  const handbookHandler = app.slice(handbookStart, systemStart);

  assert.ok(topicsHandler.indexOf('await updateTopicsSettings') < topicsHandler.indexOf('setIsTopicsSettingsDraftDirty(false)'));
  assert.ok(handbookHandler.indexOf('await updateHandbookSettings') < handbookHandler.indexOf('setIsHandbookSettingsDraftDirty(false)'));
  assert.doesNotMatch(topicsHandler.slice(topicsHandler.indexOf('} catch (error)')), /setTopicsDraft|setIsTopicsSettingsDraftDirty\(false\)/);
  assert.doesNotMatch(handbookHandler.slice(handbookHandler.indexOf('} catch (error)')), /setHandbookDraft|setIsHandbookSettingsDraftDirty\(false\)/);
});

test('保存成功与后续刷新解耦，后续读取失败不会把已成功写入误报为失败', () => {
  const topicsStart = app.indexOf('const handleSaveTopicsSettings');
  const handbookStart = app.indexOf('const handleSaveHandbookSettings', topicsStart);
  const systemStart = app.indexOf('const handleSaveSystemAdminSettings', handbookStart);
  const topicsHandler = app.slice(topicsStart, handbookStart);
  const handbookHandler = app.slice(handbookStart, systemStart);

  assert.ok(topicsHandler.indexOf("flash('success', '资讯情报站设置已保存')") < topicsHandler.indexOf('void Promise.all'));
  assert.ok(handbookHandler.indexOf("flash('success', '成长手册设置已保存')") < handbookHandler.indexOf('void loadLogsBlock'));
});

test('设置写入禁用透明重试，失败时一次点击只产生一次 POST', () => {
  for (const functionName of ['updateTaskSettings', 'updateTopicsSettings', 'updateHandbookSettings']) {
    const start = api.indexOf(`export async function ${functionName}`);
    assert.ok(start >= 0, `${functionName} missing`);
    const block = api.slice(start, api.indexOf('\n}', start) + 2);
    assert.match(block, /\{ disableRetries: true \}/, `${functionName} should disable transparent retries`);
  }
});
