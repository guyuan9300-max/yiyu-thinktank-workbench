import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(
  new URL('./PlanWorkshopView.tsx', import.meta.url),
  'utf8',
);

test('CEO overview keeps department coverage metrics', () => {
  assert.match(source, />部门覆盖</);
  assert.match(source, />待制定</);
});

test('CEO overview excludes unsupported completion KPIs', () => {
  assert.doesNotMatch(source, /平均完成率/);
  assert.doesNotMatch(source, /跨部门加权平均/);
  assert.doesNotMatch(source, /avgCompleteness/);
  assert.doesNotMatch(source, />未完成项</);
  assert.doesNotMatch(source, /totalUnfinished/);
});
