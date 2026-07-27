import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const panel = fs.readFileSync(new URL('./SystemLogPanel.tsx', import.meta.url), 'utf8');
const api = fs.readFileSync(new URL('../../lib/api.ts', import.meta.url), 'utf8');

test('日志加载失败与合法空结果使用不同前台状态', () => {
  assert.match(panel, /const \[loadError, setLoadError\] = useState\(''\)/);
  assert.match(panel, /setLoadError\(error instanceof Error \? error\.message : '日志加载失败，请稍后重试。'\)/);
  assert.match(panel, /\) : loadError \? \(/);
  assert.match(panel, />日志加载失败</);
  assert.match(panel, />暂无日志数据</);
  assert.match(panel, /onClick=\{\(\) => void loadLogs\(\)\}/);
});

test('日志导出拒绝非 2xx，前台显示失败而不是下载错误正文', () => {
  assert.match(api, /if \(!res\.ok\) \{/);
  assert.match(api, /日志导出失败（HTTP \$\{res\.status\}）/);
  assert.match(panel, /setExportMessage\(err instanceof Error \? err\.message : '日志导出失败，请稍后重试。'\)/);
  assert.doesNotMatch(panel, /console\.error\('导出日志失败'/);
});
