import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const appSource = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('本机草稿不挂载会请求组织接口的团队同步面板', () => {
  const start = appSource.indexOf("key: 'team-sync'");
  const end = appSource.indexOf("key: 'runtime-logs'", start);
  assert.ok(start > 0 && end > start, '应保留团队同步设置区');

  const section = appSource.slice(start, end);
  assert.match(section, /children:\s*isCloudSession\s*\?\s*\(/);
  assert.match(section, /<TeamSyncPanel flash=\{flash\} \/>/);
  assert.match(section, /团队同步未启用/);
  assert.match(section, /当前是本机草稿，尚未连接组织/);
});
