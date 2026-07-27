import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(new URL('./GrowthCenterView.tsx', import.meta.url), 'utf8');

test('徽章接口失败显示独立错误态，不把服务故障伪装成 0/0', () => {
  const start = source.indexOf('function BadgesAndRankTab');
  const end = source.indexOf('type GrowthTab', start);
  assert.ok(start >= 0 && end > start);
  const tab = source.slice(start, end);

  assert.match(tab, /const \[loadError, setLoadError\]/);
  assert.match(tab, /if \(loadError\)/);
  assert.match(tab, /这不是“没有徽章”/);
  assert.match(tab, /现有徽章数量和进度不会被改写/);
});

test('徽章错误态提供真实重新请求入口', () => {
  const start = source.indexOf('function BadgesAndRankTab');
  const end = source.indexOf('type GrowthTab', start);
  const tab = source.slice(start, end);

  assert.match(tab, /const \[reloadToken, setReloadToken\]/);
  assert.match(tab, /\}, \[reloadToken\]\)/);
  assert.match(tab, /setReloadToken\(\(current\) => current \+ 1\)/);
  assert.match(tab, />\s*重新加载徽章\s*</);
});

test('徽章页通过显式写命令结算，不依赖只读 GET 的副作用', () => {
  const start = source.indexOf('function BadgesAndRankTab');
  const end = source.indexOf('type GrowthTab', start);
  const tab = source.slice(start, end);

  assert.match(tab, /reconcileGrowthBadges\(\)/);
  assert.doesNotMatch(tab, /getGrowthBadges\(\)/);
});
