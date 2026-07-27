import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const sourceText = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

function localDraftBootstrapSource() {
  const loadAllStart = sourceText.indexOf('async function loadAll');
  const loadAllEnd = sourceText.indexOf('const normalizeCloudAuthSubmitError', loadAllStart);
  assert.notEqual(loadAllStart, -1, 'loadAll must exist');
  assert.notEqual(loadAllEnd, -1, 'loadAll end marker must exist');
  const loadAll = sourceText.slice(loadAllStart, loadAllEnd);
  const branchStart = loadAll.indexOf("markLoadingPhase('正在切换到登录态…')");
  const branchEnd = loadAll.indexOf('startupRetryRef.current = 0', branchStart);
  assert.notEqual(branchStart, -1, 'local draft bootstrap branch must exist');
  assert.notEqual(branchEnd, -1, 'local draft bootstrap branch end must exist');
  return loadAll.slice(branchStart, branchEnd);
}

test('未认证重启只在默认本机草稿空间恢复本地业务数据', () => {
  const block = localDraftBootstrapSource();

  assert.match(block, /runtime\.status === 'local_draft'/);
  assert.match(block, /!nextAuth\.authenticated/);
  assert.match(block, /loadedWorkspaces\?\.activeSandboxId === 'sbx_local_default'/);
  assert.match(block, /loadedWorkspaces\.localDraftSummary\?\.active === true/);
  assert.match(block, /if \(!canHydrateLocalDraft\)/);
});

test('本机草稿重启恢复客户工作区、任务设置、任务和事件线', () => {
  const block = localDraftBootstrapSource();

  assert.match(block, /loadTaskSettingsBlock\(\{ transition: transitionToken \}\)/);
  assert.match(block, /loadTaskBlock\(\{ transition: transitionToken \}\)/);
  assert.match(block, /loadEventLinesForWorkspaceRef\.current/);
  assert.match(block, /await loadClientBlock\(nextClientId, \{ transition: transitionToken \}\)/);
});

test('本机草稿启动不得读取组织身份、飞书或系统管理数据', () => {
  const block = localDraftBootstrapSource();

  assert.doesNotMatch(block, /loadOrgMembershipBlock|loadOrgModelBlock|loadOrgAiRuntimeBlock/);
  assert.doesNotMatch(block, /loadOrgFeishuIntegrationBlock|loadFeishuDeliveryProfileBlock|loadFeishuMemberAuthorizationBlock/);
  assert.doesNotMatch(block, /loadSystemAdminSettingsBlock|loadEmployeeReviewBlock/);
});
