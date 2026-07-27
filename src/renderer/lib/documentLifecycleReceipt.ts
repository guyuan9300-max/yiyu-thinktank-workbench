export type DocumentLifecycleOperation = 'revoke' | 'restore';

export type DocumentLifecycleReceiptExpectation = {
  operation: DocumentLifecycleOperation;
  clientId: string;
  documentId: string;
  revokeCommandId?: string;
};

export type DocumentLifecycleEffectReceipt = {
  effectId: string;
  effectType: 'file_move' | 'restore_file_move';
  state: 'completed';
  attempts: number;
  lastError: '';
  originalPath: string;
  recycledPath: string;
};

export type DocumentLifecycleMutationReceipt = {
  /** The client scope used for the HTTP request; the current server response has no clientId field. */
  requestClientId: string;
  documentId: string;
  fileName: string;
  vectorProjectionJobId: string;
  vectorProjectionGeneration: number;
  vectorProjectionStatus: 'queued' | 'building' | 'switching' | 'ready' | 'degraded';
  vectorProjectionReadiness: 'pending' | 'ready' | 'degraded';
  lifecycleCommandId: string;
  lifecycleState: 'completed';
  sourceIds: string[];
  lifecycleVersions: Record<string, number>;
  retentionUntil: string | null;
  effectReceipts: DocumentLifecycleEffectReceipt[];
};

export type DeleteClientDocumentReceipt = DocumentLifecycleMutationReceipt & {
  deleted: true;
  recycledPath: string;
};

export type RestoreClientDocumentReceipt = DocumentLifecycleMutationReceipt & {
  restored: true;
  originalPath: string;
  revokeCommandId: string;
};

const VECTOR_PROJECTION_STATES = new Set([
  'queued',
  'building',
  'switching',
  'ready',
  'degraded',
]);

function nonEmptyText(raw: Record<string, unknown>, key: string): string {
  const value = raw[key];
  return typeof value === 'string' && value.trim() ? value : '';
}

function stableId(raw: Record<string, unknown>, key: string): string {
  return nonEmptyText(raw, key).trim();
}

function parseDocumentLifecycleEffectReceipt(
  value: unknown,
  expectedType: 'file_move' | 'restore_file_move',
): DocumentLifecycleEffectReceipt {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('服务器返回的文件处理回执格式不完整');
  }
  const raw = value as Record<string, unknown>;
  const effectId = stableId(raw, 'effectId');
  const effectType = stableId(raw, 'effectType');
  const state = stableId(raw, 'state');
  if (!effectId || !effectType || !state) {
    throw new Error('服务器返回的文件处理回执缺少稳定编号或状态');
  }
  if (effectType !== expectedType) {
    throw new Error('服务器返回了与本次操作不一致的文件移动类型');
  }
  if (state !== 'completed') {
    throw new Error('服务器返回的文件移动尚未可靠完成');
  }
  if (!Number.isInteger(raw.attempts) || Number(raw.attempts) < 1) {
    throw new Error('服务器返回的文件处理回执重试次数无效');
  }
  if (typeof raw.lastError !== 'string' || raw.lastError.trim()) {
    throw new Error('服务器返回的文件移动仍带有失败信息');
  }
  const originalPath = nonEmptyText(raw, 'originalPath');
  const recycledPath = nonEmptyText(raw, 'recycledPath');
  if (!originalPath || !recycledPath || originalPath === recycledPath) {
    throw new Error('服务器返回的文件移动路径不完整或相互冲突');
  }
  return {
    effectId,
    effectType: expectedType,
    state: 'completed',
    attempts: Number(raw.attempts),
    lastError: '',
    originalPath,
    recycledPath,
  };
}

function validateEffectSet(
  effects: DocumentLifecycleEffectReceipt[],
  operation: DocumentLifecycleOperation,
  topLevelPath: string,
): void {
  const effectIds = new Set<string>();
  const originalPaths = new Set<string>();
  const recycledPaths = new Set<string>();
  for (const effect of effects) {
    if (effectIds.has(effect.effectId)) {
      throw new Error('服务器返回了重复的文件处理回执');
    }
    effectIds.add(effect.effectId);
    if (originalPaths.has(effect.originalPath) || recycledPaths.has(effect.recycledPath)) {
      throw new Error('服务器返回的文件移动路径彼此冲突');
    }
    originalPaths.add(effect.originalPath);
    recycledPaths.add(effect.recycledPath);
  }
  const authoritativePaths = operation === 'revoke' ? recycledPaths : originalPaths;
  if (!topLevelPath || !authoritativePaths.has(topLevelPath)) {
    throw new Error('服务器返回的文件移动总路径与持久化回执不一致');
  }
}

export function parseDocumentLifecycleMutationReceipt(
  value: unknown,
  expected: DocumentLifecycleReceiptExpectation,
): DeleteClientDocumentReceipt | RestoreClientDocumentReceipt {
  const clientId = String(expected.clientId || '').trim();
  const expectedDocumentId = String(expected.documentId || '').trim();
  const expectedRevokeCommandId = String(expected.revokeCommandId || '').trim();
  if (!clientId || !expectedDocumentId) {
    throw new Error('资料生命周期请求缺少客户或资料稳定编号');
  }
  if (expected.operation === 'restore' && !expectedRevokeCommandId) {
    throw new Error('资料恢复请求缺少原撤销命令编号');
  }
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('服务器没有返回可核验的资料生命周期回执');
  }
  const raw = value as Record<string, unknown>;
  const documentId = stableId(raw, 'documentId');
  const fileName = nonEmptyText(raw, 'fileName');
  const vectorProjectionJobId = stableId(raw, 'vectorProjectionJobId');
  const vectorProjectionStatus = stableId(raw, 'vectorProjectionStatus');
  const lifecycleCommandId = stableId(raw, 'lifecycleCommandId');
  const lifecycleState = stableId(raw, 'lifecycleState');
  if (!documentId || !fileName || !vectorProjectionJobId || !vectorProjectionStatus || !lifecycleCommandId || !lifecycleState) {
    throw new Error('服务器返回的资料生命周期回执缺少稳定编号或状态');
  }
  if (documentId !== expectedDocumentId) {
    throw new Error('服务器回执不属于本次操作的资料');
  }
  if (lifecycleState !== 'completed') {
    throw new Error('服务器没有确认资料生命周期操作已经完成');
  }
  if (!VECTOR_PROJECTION_STATES.has(vectorProjectionStatus)) {
    throw new Error('服务器返回的向量重建状态不是可接受的成功或等待状态');
  }
  if (!Number.isInteger(raw.vectorProjectionGeneration) || Number(raw.vectorProjectionGeneration) <= 0) {
    throw new Error('服务器返回的向量重建代次无效');
  }
  if (!Array.isArray(raw.sourceIds) || raw.sourceIds.length === 0 || raw.sourceIds.some((item) => typeof item !== 'string' || !item.trim())) {
    throw new Error('服务器返回的资料来源编号无效');
  }
  const sourceIds = raw.sourceIds.map((item) => String(item).trim());
  if (new Set(sourceIds).size !== sourceIds.length) {
    throw new Error('服务器返回了重复的资料来源编号');
  }
  if (!raw.lifecycleVersions || typeof raw.lifecycleVersions !== 'object' || Array.isArray(raw.lifecycleVersions)) {
    throw new Error('服务器返回的来源生命周期版本无效');
  }
  const lifecycleVersionsRaw = raw.lifecycleVersions as Record<string, unknown>;
  if (Object.keys(lifecycleVersionsRaw).length !== sourceIds.length) {
    throw new Error('服务器返回的来源集合与生命周期版本不一致');
  }
  const lifecycleVersions: Record<string, number> = {};
  for (const sourceId of sourceIds) {
    const version = lifecycleVersionsRaw[sourceId];
    if (!Number.isInteger(version) || Number(version) <= 0) {
      throw new Error(`服务器没有返回来源 ${sourceId} 的有效生命周期版本`);
    }
    lifecycleVersions[sourceId] = Number(version);
  }
  if (!Array.isArray(raw.effectReceipts) || raw.effectReceipts.length === 0) {
    throw new Error('服务器没有返回文件移动的持久化回执');
  }
  const expectedEffectType = expected.operation === 'revoke' ? 'file_move' : 'restore_file_move';
  const effectReceipts = raw.effectReceipts.map((item) => (
    parseDocumentLifecycleEffectReceipt(item, expectedEffectType)
  ));
  const retentionUntil = raw.retentionUntil === null || typeof raw.retentionUntil === 'string'
    ? raw.retentionUntil as string | null
    : undefined;
  if (retentionUntil === undefined) {
    throw new Error('服务器返回的资料保留期限格式无效');
  }
  if (expected.operation === 'revoke') {
    if (!retentionUntil || !Number.isFinite(Date.parse(retentionUntil))) {
      throw new Error('服务器没有返回可核验的资料保留期限');
    }
  } else if (retentionUntil !== null) {
    throw new Error('服务器恢复资料后仍返回了撤销保留期限');
  }
  const readiness = vectorProjectionStatus === 'ready'
    ? 'ready'
    : vectorProjectionStatus === 'degraded'
      ? 'degraded'
      : 'pending';
  const base: DocumentLifecycleMutationReceipt = {
    requestClientId: clientId,
    documentId,
    fileName,
    vectorProjectionJobId,
    vectorProjectionGeneration: Number(raw.vectorProjectionGeneration),
    vectorProjectionStatus: vectorProjectionStatus as DocumentLifecycleMutationReceipt['vectorProjectionStatus'],
    vectorProjectionReadiness: readiness,
    lifecycleCommandId,
    lifecycleState: 'completed',
    sourceIds,
    lifecycleVersions,
    retentionUntil,
    effectReceipts,
  };
  if (expected.operation === 'revoke') {
    const recycledPath = nonEmptyText(raw, 'recycledPath');
    if (raw.deleted !== true || raw.restored === true || !recycledPath) {
      throw new Error('服务器没有确认资料撤销及原件回收均已完成');
    }
    validateEffectSet(effectReceipts, expected.operation, recycledPath);
    return { ...base, deleted: true, recycledPath };
  }
  const originalPath = nonEmptyText(raw, 'originalPath');
  const revokeCommandId = stableId(raw, 'revokeCommandId');
  if (raw.restored !== true || raw.deleted === true || !originalPath || !revokeCommandId) {
    throw new Error('服务器没有确认资料授权及原件恢复均已完成');
  }
  if (revokeCommandId !== expectedRevokeCommandId) {
    throw new Error('服务器恢复回执没有绑定本次指定的原撤销命令');
  }
  if (lifecycleCommandId === revokeCommandId) {
    throw new Error('服务器恢复命令与原撤销命令不能使用同一稳定编号');
  }
  validateEffectSet(effectReceipts, expected.operation, originalPath);
  return {
    ...base,
    restored: true,
    originalPath,
    revokeCommandId,
  };
}
