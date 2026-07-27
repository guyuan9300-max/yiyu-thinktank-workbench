import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const sourceText = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

function functionSource(name, nextName) {
  const start = sourceText.indexOf(`async function ${name}`);
  const end = sourceText.indexOf(`function ${nextName}`, start + 1);
  assert.notEqual(start, -1, `${name} must exist`);
  assert.notEqual(end, -1, `${nextName} must follow ${name}`);
  return sourceText.slice(start, end);
}

test('主工作区只允许最新请求、当前客户和同一响应客户写入', () => {
  const block = functionSource('refreshWorkspace', 'applyWorkspaceKnowledgeProgress');
  const requestIndex = block.indexOf('const requestId = ++clientWorkspaceRequestSeqRef.current');
  const awaitIndex = block.indexOf('await getClientWorkspace(targetClientId)');
  const guardIndex = block.indexOf('canApplyClientWorkspaceResponse({');
  const writeIndex = block.indexOf('setWorkspace((prev) =>');

  assert.ok(requestIndex >= 0 && requestIndex < awaitIndex, '请求序号必须在网络读取前生成');
  assert.ok(awaitIndex < guardIndex && guardIndex < writeIndex, '客户三重门必须在工作区写入前执行');
  assert.match(block, /latestRequestId: clientWorkspaceRequestSeqRef\.current/);
  assert.match(block, /currentClientId: currentClientIdRef\.current/);
  assert.match(block, /responseClientId: nextWorkspace\.client\?\.id \|\| ''/);
  assert.match(block, /options\?\.transition\?\.sandboxId \|\| currentActiveSandboxId\(\)/);
  assert.match(block, /shouldApplyWorkspaceLoad\(options\?\.transition, startedSandboxId\)/);
  assert.match(
    sourceText,
    /await refreshWorkspace\(targetClientId, options\)/,
    '启动加载必须把当前工作空间切换令牌传给工作区读取',
  );
});

test('附属的候选动作、页面上下文和草稿都有独立最新请求门', () => {
  const proposal = functionSource('loadProposalBlock', 'loadClientPageContextBlock');
  const pageContext = functionSource('loadClientPageContextBlock', 'loadWorkspacePersistedProposalDraftsBlock');
  const drafts = functionSource('loadWorkspacePersistedProposalDraftsBlock', 'loadAgentWorklogBlock');

  for (const [label, block, sequenceRef, awaitedCall] of [
    ['候选动作', proposal, 'clientProposalRequestSeqRef', 'await getProposals'],
    ['页面上下文', pageContext, 'clientPageContextRequestSeqRef', 'await getClientPageContext'],
    ['持久化草稿', drafts, 'clientProposalDraftsRequestSeqRef', 'await getDataCenterProposalDrafts'],
  ]) {
    const requestIndex = block.indexOf(`const requestId = ++${sequenceRef}.current`);
    const awaitIndex = block.indexOf(awaitedCall);
    const guardIndex = block.indexOf('canApplyClientScopedResponse({');
    assert.ok(requestIndex >= 0 && requestIndex < awaitIndex, `${label}请求序号必须在读取前生成`);
    assert.ok(guardIndex >= 0, `${label}必须执行客户作用域门`);
    assert.match(block, new RegExp(`latestRequestId: ${sequenceRef}\\.current`));
    assert.match(block, /currentClientId: currentClientIdRef\.current/);
  }
});

test('事件线拒绝跨工作空间迟到响应，切换中的临时未登录态不得清空目标缓存', () => {
  const loadStart = sourceText.indexOf('const loadEventLines = useCallback');
  const loadEnd = sourceText.indexOf('loadEventLinesForWorkspaceRef.current = loadEventLines', loadStart);
  assert.ok(loadStart >= 0 && loadEnd > loadStart, '事件线加载器必须存在');
  const loadBlock = sourceText.slice(loadStart, loadEnd);

  const awaitIndex = loadBlock.indexOf('await getEventLines()');
  const scopeGuardIndex = loadBlock.indexOf(
    'shouldApplyWorkspaceLoad(options?.transition, sandboxAtStart)',
    awaitIndex,
  );
  const applyIndex = loadBlock.indexOf('items: records', scopeGuardIndex);
  assert.ok(
    awaitIndex >= 0 && awaitIndex < scopeGuardIndex && scopeGuardIndex < applyIndex,
    '事件线响应必须在写入缓存前通过工作空间定界门',
  );
  assert.match(loadBlock, /reason: 'workspace-changed'/);
  assert.match(loadBlock, /status: 'idle'/);

  const clearStart = sourceText.indexOf('const shouldClearEventLines = authState.sessionMode');
  const clearEnd = sourceText.indexOf('// 自定义下拉菜单', clearStart);
  assert.ok(clearStart >= 0 && clearEnd > clearStart, '事件线未登录清理逻辑必须存在');
  const clearBlock = sourceText.slice(clearStart, clearEnd);
  assert.match(clearBlock, /if \(!shouldClearEventLines \|\| loading \|\| workspaceRuntimeBusy\) return/);
  assert.match(clearBlock, /loading,/);
  assert.match(clearBlock, /workspaceRuntimeBusy,/);
});
