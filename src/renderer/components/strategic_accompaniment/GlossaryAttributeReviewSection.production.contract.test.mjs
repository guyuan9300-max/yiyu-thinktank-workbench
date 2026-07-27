import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const view = fs.readFileSync(
  new URL('./GlossaryAttributeReviewSection.tsx', import.meta.url),
  'utf8',
);
const api = fs.readFileSync(new URL('../../lib/api.ts', import.meta.url), 'utf8');

test('切客户立即清空旧事实并用代际拒绝迟到响应', () => {
  assert.match(view, /scopeVersionRef\.current \+= 1/);
  assert.match(view, /setAttrs\(\[\]\)/);
  assert.match(view, /isCurrentScope\(targetClientId, scopeVersion\)/);
  assert.match(view, /setEditingAttr\(null\)/);
});

test('加载失败显示原因和重试，不冒充暂无待审事实', () => {
  assert.match(view, /setLoadError\(message\)/);
  assert.match(view, /事实澄清加载失败：\{loadError\}/);
  assert.match(view, /onClick=\{\(\) => void load\(\)\}/);
  assert.match(view, /!loading && !loadError && attrs\.length === 0/);
});

test('采纳和拒绝都提交列表读取到的稳定 revision', () => {
  assert.match(view, /revision: current\.revision/);
  assert.match(api, /payload: \{ note\?: string; revision\?: string \} = \{\}/);
  assert.match(api, /body: JSON\.stringify\(payload\)/);
});

test('澄清保存失败保留编辑框，成功后才关闭', () => {
  assert.match(view, /const saved = await mark\(id, 'verify', payload\)/);
  assert.match(view, /if \(saved\) setEditingAttr\(null\)/);
  assert.match(view, /if \(saving\) return/);
  assert.match(view, /disabled=\{saving\}/);
});

test('批量操作遇到首个失败即停止且不虚报全部成功', () => {
  assert.match(view, /if \(!\(await mark\(a\.id, 'verify'\)\)\) break/);
  assert.match(view, /if \(adopted === targets\.length\)/);
  assert.match(view, /const inAction = batchActing \|\| acting\.has\(a\.id\)/);
});
