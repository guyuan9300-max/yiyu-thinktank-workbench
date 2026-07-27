import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const center = fs.readFileSync(new URL('./GrowthCenterView.tsx', import.meta.url), 'utf8');
const context = fs.readFileSync(new URL('../growth/GrowthContext.tsx', import.meta.url), 'utf8');

test('成长上下文保留加载错误，不再静默吞成 null', () => {
  assert.match(context, /growthError: string \| null/);
  assert.match(context, /setGrowthError\(error instanceof Error/);
  assert.match(context, /growthError,/);
});

test('成长中心失败时不显示 0 XP，并提供真实重试', () => {
  const start = center.indexOf('export function GrowthCenterView');
  const view = center.slice(start);

  assert.match(view, /overview \? overview\.totalXp\.toLocaleString\(\) : '—'/);
  assert.match(view, /这不是成长值归零/);
  assert.match(view, /重新加载成长总览/);
  assert.match(view, /growthState\.refreshGrowthOverview\(\)/);
});

test('存在 GrowthProvider 时页面不再重复请求成长总览', () => {
  const start = center.indexOf('export function GrowthCenterView');
  const view = center.slice(start);

  assert.match(view, /if \(growthState\) return/);
  assert.match(view, /void loadStandaloneHeader\(\)/);
});
