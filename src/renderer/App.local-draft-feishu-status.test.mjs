import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const sourceText = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

function feishuDocumentStatusEffectSource() {
  const stateAnchor = sourceText.indexOf('const [feishuDocumentSyncStatusById');
  const effectStart = sourceText.indexOf('useEffect(() => {', stateAnchor);
  const effectEnd = sourceText.indexOf('const openFeishuMemberAuthorizationSettings', effectStart);
  assert.notEqual(stateAnchor, -1, '飞书文档状态必须有独立状态容器');
  assert.notEqual(effectStart, -1, '飞书文档状态必须由 effect 加载');
  assert.notEqual(effectEnd, -1, '飞书文档状态 effect 结束标记必须存在');
  return sourceText.slice(effectStart, effectEnd);
}

test('本机草稿或身份未确认时不请求飞书文档同步状态', () => {
  const block = feishuDocumentStatusEffectSource();

  assert.match(block, /if \(!canLoadCurrentWorkspaceBusinessData\) return undefined;/);
  assert.match(block, /getFeishuSyncStatus\(\{/);
  assert.match(block, /canLoadCurrentWorkspaceBusinessData/);
});

test('切回正常组织工作区后会重新评估并恢复状态请求', () => {
  const block = feishuDocumentStatusEffectSource();
  const dependencyList = block.slice(block.lastIndexOf('}, ['));

  assert.match(dependencyList, /canLoadCurrentWorkspaceBusinessData/);
  assert.match(dependencyList, /visibleFeishuDocumentIdsKey/);
});

test('组织业务数据资格明确排除本机草稿与身份异常态', () => {
  const eligibilityStart = sourceText.indexOf('const canLoadCurrentWorkspaceBusinessData = Boolean(');
  const eligibilityEnd = sourceText.indexOf(');', eligibilityStart);
  assert.notEqual(eligibilityStart, -1, '组织业务数据资格必须存在');
  assert.notEqual(eligibilityEnd, -1, '组织业务数据资格必须结束');
  const block = sourceText.slice(eligibilityStart, eligibilityEnd);

  assert.match(block, /hasRawAuthenticatedSession/);
  assert.match(block, /isCloudSession/);
  assert.match(block, /workspaceRuntimeStatus !== 'local_draft'/);
  assert.match(block, /workspaceRuntimeStatus !== 'needs_login'/);
  assert.match(block, /workspaceRuntimeStatus !== 'identity_error'/);
});
