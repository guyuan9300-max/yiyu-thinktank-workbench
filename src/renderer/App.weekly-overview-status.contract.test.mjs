import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const appSource = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('周复盘后台生成保留真实运行状态且不把 running 冒充最终完成', () => {
  assert.match(
    appSource,
    /weeklyOverviewRefreshStatus\s*\?\?\s*reviewDashboard\?\.weeklyOverviewGenerationStatus/,
  );
  assert.match(appSource, /本周复盘已保存，智能概览正在后台更新。/);
  assert.doesNotMatch(appSource, /本周复盘已更新。/);
});

test('材料不足和其他生成失败都显示可重试的基础概览说明', () => {
  assert.match(appSource, /failureReason === 'material_pack_empty'/);
  assert.match(appSource, /当前已完成复盘的材料不足，暂时保留基础概览/);
  assert.match(appSource, /智能概览暂未更新，当前内容仍按基础规则展示/);
});

test('空复盘在前台被阻断，不会提交占位文本污染数据库', () => {
  assert.match(appSource, /reviewPayload\.taskEntries\.length === 0/);
  assert.match(appSource, /请先完成至少一条事件复盘，再生成周复盘。/);
  assert.match(appSource, /const nextDashboard = await createWeeklyReview\(reviewPayload\)/);
});
