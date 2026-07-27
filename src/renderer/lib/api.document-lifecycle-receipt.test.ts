import assert from 'node:assert/strict';
import test from 'node:test';

import { parseDocumentLifecycleMutationReceipt } from './documentLifecycleReceipt';

const CLIENT_ID = 'client_runtime_001';
const DOCUMENT_ID = 'doc_runtime_001';
const REVOKE_COMMAND_ID = 'slc_revoke_runtime_001';

const revokeExpectation = () => ({
  operation: 'revoke' as const,
  clientId: CLIENT_ID,
  documentId: DOCUMENT_ID,
});

const restoreExpectation = () => ({
  operation: 'restore' as const,
  clientId: CLIENT_ID,
  documentId: DOCUMENT_ID,
  revokeCommandId: REVOKE_COMMAND_ID,
});

const effectReceipt = (operation: 'revoke' | 'restore' = 'revoke') => ({
  effectId: 'sle_runtime_001',
  effectType: operation === 'revoke' ? 'file_move' : 'restore_file_move',
  state: 'completed',
  attempts: 1,
  lastError: '',
  originalPath: '/isolated/client/同名验证资料.txt',
  recycledPath: '/isolated/trash/同名验证资料.txt',
});

const baseReceipt = (operation: 'revoke' | 'restore' = 'revoke') => ({
  documentId: DOCUMENT_ID,
  fileName: '同名验证资料.txt',
  vectorProjectionJobId: 'vpj_runtime_001',
  vectorProjectionGeneration: 2,
  vectorProjectionStatus: 'queued',
  lifecycleCommandId: operation === 'revoke' ? REVOKE_COMMAND_ID : 'slc_restore_runtime_001',
  lifecycleState: 'completed',
  sourceIds: ['src_runtime_001'],
  lifecycleVersions: { src_runtime_001: operation === 'revoke' ? 2 : 3 },
  retentionUntil: operation === 'revoke' ? '2042-05-01T00:00:00Z' : null,
  effectReceipts: [effectReceipt(operation)],
});

const validRevokeReceipt = () => ({
  ...baseReceipt('revoke'),
  deleted: true,
  recycledPath: '/isolated/trash/同名验证资料.txt',
});

const validRestoreReceipt = () => ({
  ...baseReceipt('restore'),
  restored: true,
  originalPath: '/isolated/client/同名验证资料.txt',
  revokeCommandId: REVOKE_COMMAND_ID,
});

test('撤销回执只保留可核验字段并绑定请求客户与资料', () => {
  const parsed = parseDocumentLifecycleMutationReceipt({
    ...validRevokeReceipt(),
    operation: 'restore',
    unexpectedAuthority: true,
  }, revokeExpectation());
  assert.equal(parsed.requestClientId, CLIENT_ID);
  assert.equal(parsed.documentId, DOCUMENT_ID);
  assert.equal(parsed.vectorProjectionReadiness, 'pending');
  assert.equal('unexpectedAuthority' in parsed, false);
  assert.equal('operation' in parsed, false);
});

test('恢复回执必须精确绑定原撤销命令和恢复后的原件路径', () => {
  const parsed = parseDocumentLifecycleMutationReceipt(validRestoreReceipt(), restoreExpectation());
  assert.equal('restored' in parsed && parsed.restored, true);
  assert.equal('revokeCommandId' in parsed && parsed.revokeCommandId, REVOKE_COMMAND_ID);
  assert.equal(parsed.retentionUntil, null);
});

test('跨资料回执和错撤销命令均失败关闭', () => {
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), documentId: 'doc_other' }, revokeExpectation()),
    /不属于本次操作的资料/,
  );
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({ ...validRestoreReceipt(), revokeCommandId: 'slc_other' }, restoreExpectation()),
    /没有绑定本次指定的原撤销命令/,
  );
});

test('没有来源稳定编号、重复来源或生命周期版本不精确时失败关闭', () => {
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), sourceIds: [] }, revokeExpectation()),
    /资料来源编号无效/,
  );
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({
      ...validRevokeReceipt(),
      sourceIds: ['src_runtime_001', 'src_runtime_001'],
    }, revokeExpectation()),
    /重复的资料来源编号/,
  );
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), lifecycleVersions: {} }, revokeExpectation()),
    /来源集合与生命周期版本不一致/,
  );
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({
      ...validRevokeReceipt(),
      lifecycleVersions: { src_runtime_001: 2, src_injected: 99 },
    }, revokeExpectation()),
    /来源集合与生命周期版本不一致/,
  );
});

test('空向量代次、空文件回执和假成功布尔值都不得显示成功', () => {
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), vectorProjectionGeneration: 0 }, revokeExpectation()),
    /向量重建代次无效/,
  );
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), effectReceipts: [] }, revokeExpectation()),
    /文件移动的持久化回执/,
  );
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), deleted: false }, revokeExpectation()),
    /没有确认资料撤销/,
  );
});

test('撤销与恢复只接受 completed 生命周期状态', () => {
  for (const state of ['effects_pending', 'prepared', 'failed', 'active', 'revoked']) {
    assert.throws(
      () => parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), lifecycleState: state }, revokeExpectation()),
      /生命周期操作已经完成/,
    );
  }
});

test('failed、ready_empty、canceled 和 superseded 向量状态不得伪装成功', () => {
  for (const status of ['failed', 'ready_empty', 'canceled', 'superseded']) {
    assert.throws(
      () => parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), vectorProjectionStatus: status }, revokeExpectation()),
      /向量重建状态不是可接受/,
    );
  }
});

test('排队、构建、切换是等待态，ready 才是就绪态，degraded 明确标为降级', () => {
  for (const status of ['queued', 'building', 'switching'] as const) {
    const parsed = parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), vectorProjectionStatus: status }, revokeExpectation());
    assert.equal(parsed.vectorProjectionReadiness, 'pending');
  }
  assert.equal(
    parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), vectorProjectionStatus: 'ready' }, revokeExpectation()).vectorProjectionReadiness,
    'ready',
  );
  assert.equal(
    parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), vectorProjectionStatus: 'degraded' }, revokeExpectation()).vectorProjectionReadiness,
    'degraded',
  );
});

test('操作类型、文件状态和遗留错误必须与本次操作严格一致', () => {
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({
      ...validRevokeReceipt(),
      effectReceipts: [{ ...effectReceipt('revoke'), effectType: 'restore_file_move' }],
    }, revokeExpectation()),
    /文件移动类型/,
  );
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({
      ...validRevokeReceipt(),
      effectReceipts: [{ ...effectReceipt('revoke'), state: 'failed_retryable' }],
    }, revokeExpectation()),
    /文件移动尚未可靠完成/,
  );
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({
      ...validRevokeReceipt(),
      effectReceipts: [{ ...effectReceipt('revoke'), lastError: 'move failed' }],
    }, revokeExpectation()),
    /仍带有失败信息/,
  );
});

test('重复副作用和顶层路径与持久化路径冲突时失败关闭', () => {
  const effect = effectReceipt('revoke');
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({
      ...validRevokeReceipt(),
      effectReceipts: [effect, { ...effect }],
    }, revokeExpectation()),
    /重复的文件处理回执/,
  );
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({
      ...validRevokeReceipt(),
      recycledPath: '/isolated/trash/other.txt',
    }, revokeExpectation()),
    /总路径与持久化回执不一致/,
  );
});

test('同一原路径或回收路径被多份副作用重复占用时失败关闭', () => {
  const first = effectReceipt('revoke');
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({
      ...validRevokeReceipt(),
      effectReceipts: [first, {
        ...first,
        effectId: 'sle_runtime_002',
        recycledPath: '/isolated/trash/other.txt',
      }],
    }, revokeExpectation()),
    /文件移动路径彼此冲突/,
  );
});

test('撤销必须给出有效保留期，恢复后不得继续携带撤销保留期', () => {
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({ ...validRevokeReceipt(), retentionUntil: null }, revokeExpectation()),
    /可核验的资料保留期限/,
  );
  assert.throws(
    () => parseDocumentLifecycleMutationReceipt({ ...validRestoreReceipt(), retentionUntil: '2042-05-01T00:00:00Z' }, restoreExpectation()),
    /仍返回了撤销保留期限/,
  );
});
