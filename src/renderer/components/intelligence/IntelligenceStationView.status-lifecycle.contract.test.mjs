import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const view = readFileSync(new URL('./IntelligenceStationView.tsx', import.meta.url), 'utf8');
const api = readFileSync(new URL('../../lib/api.ts', import.meta.url), 'utf8');

test('时效情报必须能查看并恢复已关注和已忽略状态', () => {
  assert.match(view, /itemStatusFilter/);
  assert.match(view, /\['active', '待处理'\]/);
  assert.match(view, /\['following', '已关注'\]/);
  assert.match(view, /\['dismissed', '已忽略'\]/);
  assert.match(view, /userStatus:\s*itemStatusFilter/);
  assert.match(view, /恢复待处理/);
  assert.match(view, /restoreIntelligenceItem\(item\.id\)/);
  assert.match(api, /userStatus\?:\s*IntelligenceItem\['userStatus'\]/);
  assert.match(api, /query\.set\('userStatus', params\.userStatus\)/);
  assert.match(api, /\/restore/);
});
