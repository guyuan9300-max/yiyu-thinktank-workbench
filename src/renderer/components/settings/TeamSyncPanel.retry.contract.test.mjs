import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const panelSource = fs.readFileSync(path.join(here, 'TeamSyncPanel.tsx'), 'utf8');
const apiSource = fs.readFileSync(path.join(here, '../../lib/api.ts'), 'utf8');

test('团队同步失败或过期项提供显式、当前作用域内的重试入口', () => {
  assert.match(apiSource, /\/api\/v1\/data-center\/team-sync\/retry-failed/);
  assert.match(panelSource, /retryFailedTeamSync/);
  assert.match(panelSource, /total > 0/);
  assert.match(panelSource, /检查并重新排队/);
  assert.match(panelSource, /当前生命周期版本/);
});
