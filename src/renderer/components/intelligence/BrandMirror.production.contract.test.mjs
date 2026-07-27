import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '../../../..');
const view = fs.readFileSync(path.join(here, 'IntelligenceStationView.tsx'), 'utf8');
const api = fs.readFileSync(path.join(repoRoot, 'src/renderer/lib/api.ts'), 'utf8');
const types = fs.readFileSync(path.join(repoRoot, 'src/shared/types.ts'), 'utf8');

test('品牌镜像生产界面不再携带测试机构硬编码画像或评分', () => {
  assert.doesNotMatch(view, /MOCK_STAKEHOLDER_PERCEIVABILITY/);
  assert.doesNotMatch(view, /REAL_RICI_WORD_CLOUD/);
  assert.doesNotMatch(view, /REAL_RICI_DATA/);
  assert.doesNotMatch(view, /_mockOfficialChannelsFor/);
  assert.doesNotMatch(view, /待接通真评分/);
});

test('词云、媒体、合作方、战略对齐度和相关方评估全部读取真实快照', () => {
  assert.match(view, /fetchBrandMirrorSnapshot\(clientId\)/);
  assert.match(view, /triggerBrandMirrorAnalysis\(clientId\)/);
  assert.match(view, /brandKpiMirror\.strategyAlignmentScore/);
  assert.match(view, /snapshot && !snapshot\.isStale/);
  assert.match(view, /currentSnapshot\?\.wordCloud/);
  assert.match(view, /currentSnapshot\?\.mediaCoverage/);
  assert.match(view, /currentSnapshot\?\.partners/);
  assert.match(view, /currentSnapshot\?\.stakeholderPerceivability/);
  assert.match(types, /sourceInputManifestSha256: string/);
  assert.match(types, /isStale: boolean/);
});

test('官方渠道采纳和排除使用数据库版本冲突保护', () => {
  assert.match(view, /fetchOfficialChannels\(clientId\)/);
  assert.match(view, /updateOfficialChannels\(\s*clientId,\s*channelRevision,/);
  assert.match(view, /setChannelRevision\(result\.revision\)/);
  assert.match(api, /expectedRevision: number/);
  assert.match(api, /method: 'PUT'/);
  assert.match(view, /保存渠道/);
  assert.match(view, /恢复 \{channel\.label\}/);
  assert.match(view, /status: 'user_added'/);
});

test('官方资料抓取是可恢复的持久任务而非一次性按钮', () => {
  assert.match(view, /triggerBrandMirrorCrawl\(clientId\)/);
  assert.match(view, /fetchLatestBrandMirrorCrawlStatus\(clientId\)/);
  assert.match(view, /fetchBrandMirrorCrawlStatus\(crawlJob\.jobId\)/);
  assert.match(view, /抓取官方资料/);
  assert.match(view, /官方资料抓取完成/);
  assert.match(api, /brand-mirror\/crawl\/latest/);
});

test('切客户和迟到响应不会覆盖当前品牌镜像与渠道', () => {
  assert.match(view, /brandMirrorGenerationRef\.current/);
  assert.match(view, /brandMirrorGeneration === brandMirrorGenerationRef\.current/);
  assert.match(view, /channelGenerationRef\.current/);
  assert.match(view, /generation !== channelGenerationRef\.current/);
});
