import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('./api.ts', import.meta.url), 'utf8');

test('战略故事网模型生成失败后必须由用户显式重试', () => {
  const start = source.indexOf('export async function regenerateClientNarrative');
  const end = source.indexOf('export type NarrativeStaleStatus', start);
  assert.notEqual(start, -1);
  assert.notEqual(end, -1);
  const block = source.slice(start, end);

  assert.match(block, /method:\s*'POST'/);
  assert.match(block, /\{\s*disableRetries:\s*true\s*\}/);
});
