import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '../../../..');
const view = fs.readFileSync(path.join(here, 'IntelligenceStationView.tsx'), 'utf8');
const strategicView = fs.readFileSync(
  path.join(
    repoRoot,
    'src/renderer/components/strategic_accompaniment/StrategicClarificationView.tsx',
  ),
  'utf8',
);
const api = fs.readFileSync(path.join(repoRoot, 'src/renderer/lib/api.ts'), 'utf8');
const types = fs.readFileSync(path.join(repoRoot, 'src/shared/types.ts'), 'utf8');

test('品牌战略树编辑和确认按钮调用真实 API，不再是待接通占位', () => {
  const cardStart = view.indexOf('function BrandStrategyTreeCard');
  const cardEnd = view.indexOf('type WordCloudItem', cardStart);
  const card = view.slice(cardStart, cardEnd);

  assert.ok(cardStart > 0 && cardEnd > cardStart);
  assert.doesNotMatch(card, /待接通/);
  assert.match(card, /updateBrandStrategyExtract\(/);
  assert.match(card, /confirmBrandStrategyExtract\(/);
  assert.match(card, /onClick=\{\(\) => void handleConfirm\(\)\}/);
  assert.match(card, /onClick=\{handleStartEdit\}/);
  assert.match(card, /保存编辑/);
  assert.match(card, /咨询师确认/);
});

test('品牌战略树所有写入携带数据库版本并在冲突后重读权威结果', () => {
  const cardStart = view.indexOf('function BrandStrategyTreeCard');
  const cardEnd = view.indexOf('type WordCloudItem', cardStart);
  const card = view.slice(cardStart, cardEnd);

  assert.match(card, /const expectedRevision = extract\.revision/);
  assert.match(card, /expectedRevision,/);
  assert.match(card, /fetchBrandStrategyExtract\(capturedClientId\)/);
  assert.match(types, /revision: number;/);
  assert.match(types, /updatedAt: string;/);
  assert.match(api, /expectedRevision: number;/);
});

test('迟到的客户响应和重复点击不会改写当前卡片', () => {
  const cardStart = view.indexOf('function BrandStrategyTreeCard');
  const cardEnd = view.indexOf('type WordCloudItem', cardStart);
  const card = view.slice(cardStart, cardEnd);

  assert.match(card, /const clientIdRef = useRef\(clientId\)/);
  assert.match(card, /clientIdRef\.current !== capturedClientId/);
  assert.match(card, /if \(!clientId \|\| !extract \|\| saving\) return/);
  assert.match(card, /if \(!clientId \|\| !extract \|\| confirming\) return/);
  assert.match(card, /disabled=\{\s*confirming[\s\S]*extract\.stakeholders\.length < 3\s*\}/);
});

test('战略陪伴上传和编辑同样使用乐观并发版本', () => {
  assert.match(strategicView, /const expectedRevision = docs\?\.\[docType\]\?\.revision \?\? 0/);
  assert.match(strategicView, /expectedRevision,/);
  assert.match(strategicView, /expectedRevision: extract\?\.revision \?\? 0/);
  assert.match(strategicView, /catch \(err\)[\s\S]*reload\(\)/);
});

test('API 暴露确认端点且上传响应包含可核验内容哈希', () => {
  assert.match(api, /export async function confirmBrandStrategyExtract/);
  assert.match(api, /strategy-extract\/confirm/);
  assert.match(api, /contentSha256: string;/);
  assert.match(api, /revision: number;/);
});
