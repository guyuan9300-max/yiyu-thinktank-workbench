import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('./api.ts', import.meta.url), 'utf8');

test('情报追问前端时限必须覆盖后端真实模型窗口且禁止隐式重试', () => {
  const start = source.indexOf('export async function askIntelligenceItemQuestion');
  const end = source.indexOf('// captureTopicRadars', start);
  assert.notEqual(start, -1);
  assert.notEqual(end, -1);
  const block = source.slice(start, end);

  assert.match(block, /setTimeout\(\(\) => controller\.abort\(\),\s*90000\)/);
  assert.match(block, /\{\s*disableRetries:\s*true\s*\}/);
});

test('情报转任务模型草稿失败后必须由用户显式重试', () => {
  const start = source.indexOf('export async function getIntelligenceTaskDraft');
  const end = source.indexOf('export async function createIntelligenceTask', start);
  assert.notEqual(start, -1);
  assert.notEqual(end, -1);
  const block = source.slice(start, end);

  assert.match(block, /method:\s*'POST'/);
  assert.match(block, /\{\s*disableRetries:\s*true\s*\}/);
});
