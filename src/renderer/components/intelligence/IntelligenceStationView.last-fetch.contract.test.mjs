import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const view = readFileSync(new URL('./IntelligenceStationView.tsx', import.meta.url), 'utf8');
const api = readFileSync(new URL('../../lib/api.ts', import.meta.url), 'utf8');

test('品牌监测上次抓取必须来自舆情画像而不是时效情报候选时间', () => {
  assert.match(api, /lastCapturedAt\?:\s*string \| null/);
  assert.match(view, /activeTab === 'public_opinion'/);
  assert.match(view, /brandKpiProfile\?\.lastCapturedAt/);
  assert.match(view, /selectedWorkObject\?\.lastCandidateFetchAt/);
});
