import type {
  AuthorizedContentEnvelope,
  DocumentAuthorityPurpose,
  DocumentAuthorityReceipt,
  DocumentAuthorityRepresentation,
} from './types.js';

type ExpectedAuthorityIdentity = {
  clientId: string;
  documentId: string;
  purpose: DocumentAuthorityPurpose;
  answerMessageId?: string | null;
  citationId?: string | null;
  evidenceId?: string | null;
  knowledgeDocumentId?: string | null;
  v2DocumentId?: string | null;
  representation?: DocumentAuthorityRepresentation;
  nowMs?: number;
};

const ID_PATTERN = /^[A-Za-z][A-Za-z0-9_.:-]{2,255}$/;
const SHA256_PATTERN = /^[a-f0-9]{64}$/;
const PURPOSE_REPRESENTATIONS: Record<DocumentAuthorityPurpose, readonly DocumentAuthorityRepresentation[]> = {
  original_open: ['original_bytes'],
  document_edit: ['machine_text'],
  document_qa: ['evidence_chunk'],
  citation: ['evidence_chunk'],
  candidate_generation: ['machine_text', 'evidence_chunk'],
  semantic_search: ['evidence_chunk'],
  external_sync: ['machine_text'],
};
const SEMANTIC_EVIDENCE_PURPOSES = new Set<DocumentAuthorityPurpose>([
  'document_qa',
  'citation',
  'candidate_generation',
  'semantic_search',
]);
const ALLOWED_KEYS = new Set([
  'contract', 'receiptId', 'generatedAt', 'knowledgeCutoff', 'purpose', 'decision',
  'representation',
  'reasonCode', 'scopeKind', 'organizationId', 'sandboxId', 'actorId', 'clientId', 'documentId',
  'answerMessageId', 'citationId', 'evidenceId', 'v2DocumentId', 'knowledgeDocumentId', 'versionFamilyId',
  'versionNumber', 'predecessorDocumentId', 'predecessorSourceId', 'sourceId',
  'lifecycle', 'lifecycleVersion', 'versionState', 'queryable',
  'sourceContentSha256', 'representationSha256', 'sectionCount', 'chunkCount', 'activationAttemptId',
  'activationGeneration', 'materializationReceiptId', 'materializationKind',
  'semanticReady', 'semanticGeneration',
]);

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('资料权威回执不是对象');
  }
  return value as Record<string, unknown>;
}

function assertExactKeys(
  value: Record<string, unknown>,
  expectedKeys: ReadonlySet<string>,
  label: string,
): void {
  const actualKeys = Object.keys(value);
  const unknownKeys = actualKeys.filter((key) => !expectedKeys.has(key));
  const missingKeys = [...expectedKeys].filter((key) => !(key in value));
  if (unknownKeys.length > 0) throw new Error(`${label}包含合同未声明的字段`);
  if (missingKeys.length > 0) throw new Error(`${label}缺少冻结合同声明的字段`);
}

function text(value: unknown, label: string): string {
  const result = typeof value === 'string' ? value.trim() : '';
  if (!result) throw new Error(`资料权威回执缺少${label}`);
  return result;
}

function stableId(value: unknown, label: string): string {
  const result = text(value, label);
  if (!ID_PATTERN.test(result)) throw new Error(`资料权威回执的${label}格式无效`);
  return result;
}

function nonNegativeInteger(value: unknown, label: string): number {
  if (!Number.isSafeInteger(value) || Number(value) < 0) {
    throw new Error(`资料权威回执的${label}格式无效`);
  }
  return Number(value);
}

function positiveInteger(value: unknown, label: string): number {
  const result = nonNegativeInteger(value, label);
  if (result < 1) throw new Error(`资料权威回执的${label}必须大于零`);
  return result;
}

function optionalStableId(value: unknown, label: string): string | null {
  return value == null ? null : stableId(value, label);
}

function timestamp(value: unknown, label: string): string {
  const result = text(value, label);
  if (!/(?:Z|[+-]\d{2}:\d{2})$/.test(result) || !Number.isFinite(Date.parse(result))) {
    throw new Error(`资料权威回执的${label}格式无效`);
  }
  return result;
}

export function parseDocumentAuthorityReceipt(
  value: unknown,
  expected: ExpectedAuthorityIdentity,
): DocumentAuthorityReceipt {
  const raw = record(value);
  assertExactKeys(raw, ALLOWED_KEYS, '资料权威回执');
  if (raw.contract !== 'DQA-AUTHORITY-RECEIPT-v1.1') throw new Error('资料权威回执版本不受信任');
  if (raw.purpose !== expected.purpose) throw new Error('资料权威回执用途与本次操作不一致');
  const clientId = stableId(raw.clientId, '客户编号');
  const documentId = stableId(raw.documentId, '文档编号');
  if (!documentId.startsWith('doc_')) throw new Error('资料权威回执的主文档编号槽位无效');
  if (clientId !== expected.clientId || documentId !== expected.documentId) {
    throw new Error('资料权威回执不属于本次客户或文档');
  }
  const evidenceId = raw.evidenceId == null ? null : stableId(raw.evidenceId, '证据编号');
  const answerMessageId = raw.answerMessageId == null ? null : stableId(raw.answerMessageId, '回答消息编号');
  const citationId = raw.citationId == null ? null : stableId(raw.citationId, '引用编号');
  const expectedEvidenceId = String(expected.evidenceId || '').trim() || null;
  const expectedAnswerMessageId = String(expected.answerMessageId || '').trim() || null;
  const expectedCitationId = String(expected.citationId || '').trim() || null;
  const expectedKnowledgeDocumentId = String(expected.knowledgeDocumentId || '').trim() || null;
  const expectedV2DocumentId = String(expected.v2DocumentId || '').trim() || null;
  if ((expected.purpose === 'citation' || expected.purpose === 'document_qa') && !expectedEvidenceId) {
    throw new Error('引用或问答打开缺少服务器证据编号');
  }
  if (evidenceId !== expectedEvidenceId) throw new Error('资料权威回执的证据编号与本次引用不一致');
  if (expected.purpose === 'citation') {
    if (!expectedAnswerMessageId || !expectedCitationId || !expectedKnowledgeDocumentId || !expectedV2DocumentId) {
      throw new Error('引用打开缺少已发布回答、引用、知识版本或二代文档稳定编号');
    }
    if (new Set([expectedAnswerMessageId, expectedCitationId, expectedEvidenceId]).size !== 3) {
      throw new Error('回答、引用和证据切块编号不得错槽复用');
    }
    if (answerMessageId !== expectedAnswerMessageId || citationId !== expectedCitationId) {
      throw new Error('资料权威回执不属于本次已发布回答或引用');
    }
  } else if (expectedAnswerMessageId || expectedCitationId || answerMessageId || citationId) {
    throw new Error('非引用用途不得携带回答或引用绑定');
  }
  const representation = text(raw.representation, '内容表示') as DocumentAuthorityRepresentation;
  if (!['original_bytes', 'machine_text', 'evidence_chunk'].includes(representation)) {
    throw new Error('资料权威回执的内容表示无效');
  }
  if (!PURPOSE_REPRESENTATIONS[expected.purpose].includes(representation)) {
    throw new Error('资料权威回执的用途与内容表示组合无效');
  }
  if (expected.representation && representation !== expected.representation) {
    throw new Error('资料权威回执的内容表示与本次操作不一致');
  }
  const sourceContentSha256 = text(raw.sourceContentSha256, '源内容指纹').toLowerCase();
  const representationSha256 = text(raw.representationSha256, '交付内容指纹').toLowerCase();
  if (!SHA256_PATTERN.test(sourceContentSha256) || !SHA256_PATTERN.test(representationSha256)) {
    throw new Error('资料权威回执的内容指纹格式无效');
  }
  if (typeof raw.semanticReady !== 'boolean') throw new Error('资料权威回执缺少语义可用状态');
  const requiresSemanticProjection = representation === 'evidence_chunk'
    && SEMANTIC_EVIDENCE_PURPOSES.has(expected.purpose);
  if (requiresSemanticProjection && raw.semanticReady !== true) {
    throw new Error('当前资料尚未达到该功能所需的语义可用状态');
  }
  if (raw.decision !== 'allow' || raw.reasonCode !== 'ACTIVE_QUERYABLE') {
    throw new Error('资料权威回执没有明确允许本次读取');
  }
  if (raw.lifecycle !== 'ACTIVE' || raw.versionState !== 'CURRENT' || raw.queryable !== true) {
    throw new Error('资料权威回执的生命周期、版本或可查询状态相互矛盾');
  }
  if (raw.scopeKind !== 'organization' && raw.scopeKind !== 'local_isolated') {
    throw new Error('资料权威回执的范围类型无效');
  }
  const organizationId = optionalStableId(raw.organizationId, '组织编号');
  if ((raw.scopeKind === 'organization' && !organizationId)
    || (raw.scopeKind === 'local_isolated' && organizationId !== null)) {
    throw new Error('资料权威回执的范围类型与组织编号相互矛盾');
  }
  if (!['canonical', 'direct'].includes(String(raw.materializationKind || ''))) {
    throw new Error('资料权威回执的物化类型无效');
  }
  const generatedAt = timestamp(raw.generatedAt, '生成时间');
  const knowledgeCutoff = timestamp(raw.knowledgeCutoff, '知识截止时间');
  const generatedAtMs = Date.parse(generatedAt);
  const knowledgeCutoffMs = Date.parse(knowledgeCutoff);
  const nowMs = Number.isFinite(expected.nowMs) ? Number(expected.nowMs) : Date.now();
  if (generatedAtMs > nowMs + 30_000 || nowMs - generatedAtMs > 120_000) {
    throw new Error('资料权威回执已经过期或来自未来，必须重新裁决');
  }
  if (knowledgeCutoffMs > generatedAtMs) {
    throw new Error('资料权威回执的知识截止时间晚于裁决时间');
  }
  const sectionCount = nonNegativeInteger(raw.sectionCount, '目录数量');
  const chunkCount = nonNegativeInteger(raw.chunkCount, '切块数量');
  const semanticGeneration = nonNegativeInteger(raw.semanticGeneration, '语义代次');
  const v2DocumentId = stableId(raw.v2DocumentId, '二代文档编号');
  const knowledgeDocumentId = stableId(raw.knowledgeDocumentId, '知识版本编号');
  if (!v2DocumentId.startsWith('v2doc_') || !knowledgeDocumentId.startsWith('kd_')) {
    throw new Error('资料权威回执的主文档、二代文档或知识版本槽位无效');
  }
  if ((expectedV2DocumentId && v2DocumentId !== expectedV2DocumentId)
    || (expectedKnowledgeDocumentId && knowledgeDocumentId !== expectedKnowledgeDocumentId)) {
    throw new Error('资料权威回执的二代文档或知识版本编号与本次引用不一致');
  }
  if (requiresSemanticProjection && (sectionCount < 1 || chunkCount < 1 || semanticGeneration < 1)) {
    throw new Error('资料权威回执没有非空且同代的语义投影');
  }
  return {
    contract: 'DQA-AUTHORITY-RECEIPT-v1.1',
    receiptId: stableId(raw.receiptId, '回执编号'),
    generatedAt,
    knowledgeCutoff,
    purpose: expected.purpose,
    representation,
    decision: 'allow',
    reasonCode: 'ACTIVE_QUERYABLE',
    scopeKind: raw.scopeKind,
    organizationId,
    sandboxId: stableId(raw.sandboxId, '沙箱编号'),
    actorId: stableId(raw.actorId, '操作者编号'),
    clientId,
    documentId,
    answerMessageId,
    citationId,
    evidenceId,
    v2DocumentId,
    knowledgeDocumentId,
    versionFamilyId: stableId(raw.versionFamilyId, '版本家族编号'),
    versionNumber: positiveInteger(raw.versionNumber, '版本号'),
    predecessorDocumentId: optionalStableId(raw.predecessorDocumentId, '前代文档编号'),
    predecessorSourceId: optionalStableId(raw.predecessorSourceId, '前代来源编号'),
    sourceId: stableId(raw.sourceId, '来源编号'),
    lifecycle: 'ACTIVE',
    lifecycleVersion: positiveInteger(raw.lifecycleVersion, '来源生命周期版本'),
    versionState: 'CURRENT',
    queryable: true,
    sourceContentSha256,
    representationSha256,
    sectionCount,
    chunkCount,
    activationAttemptId: stableId(raw.activationAttemptId, '激活尝试编号'),
    activationGeneration: positiveInteger(raw.activationGeneration, '激活代次'),
    materializationReceiptId: stableId(raw.materializationReceiptId, '物化回执编号'),
    materializationKind: String(raw.materializationKind),
    semanticReady: raw.semanticReady,
    semanticGeneration,
  };
}

const AUTHORIZED_CONTENT_ROOT_KEYS = new Set(['contract', 'receipt', 'content']);
const AUTHORIZED_CONTENT_KEYS = new Set([
  'representation', 'encoding', 'mediaType', 'fileName', 'title', 'kind', 'revision',
  'byteLength', 'sha256', 'body',
]);

export function parseAuthorizedContentEnvelope(
  value: unknown,
  expected: ExpectedAuthorityIdentity & { representation: DocumentAuthorityRepresentation },
): AuthorizedContentEnvelope {
  const root = record(value);
  assertExactKeys(root, AUTHORIZED_CONTENT_ROOT_KEYS, '授权内容信封');
  if (root.contract !== 'DQA-AUTHORIZED-CONTENT-v1') throw new Error('授权内容信封版本不受信任');
  const receipt = parseDocumentAuthorityReceipt(root.receipt, expected);
  const content = record(root.content);
  assertExactKeys(content, AUTHORIZED_CONTENT_KEYS, '授权内容对象');
  const representation = text(content.representation, '内容表示') as DocumentAuthorityRepresentation;
  if (representation !== expected.representation || representation !== receipt.representation) {
    throw new Error('授权内容表示与回执或请求不一致');
  }
  const encoding = text(content.encoding, '编码');
  if ((representation === 'original_bytes' && encoding !== 'base64')
    || (representation !== 'original_bytes' && encoding !== 'utf8')) {
    throw new Error('授权内容的表示与编码不一致');
  }
  const fileName = text(content.fileName, '文件名');
  if (/[\\/]/.test(fileName) || fileName === '.' || fileName === '..') {
    throw new Error('授权内容的文件名不得携带路径');
  }
  const byteLength = nonNegativeInteger(content.byteLength, '字节数');
  if (byteLength > 50 * 1024 * 1024) throw new Error('授权内容超过50MiB上限');
  const sha256 = text(content.sha256, '交付内容指纹').toLowerCase();
  if (!SHA256_PATTERN.test(sha256) || sha256 !== receipt.representationSha256) {
    throw new Error('授权内容指纹与权威回执不一致');
  }
  return {
    contract: 'DQA-AUTHORIZED-CONTENT-v1',
    receipt,
    content: {
      representation,
      encoding: encoding as 'base64' | 'utf8',
      mediaType: text(content.mediaType, '媒体类型'),
      fileName,
      title: text(content.title, '展示标题'),
      kind: text(content.kind, '内容类型'),
      revision: text(content.revision, '修订编号'),
      byteLength,
      sha256,
      body: typeof content.body === 'string' ? content.body : (() => { throw new Error('授权内容缺少正文'); })(),
    },
  };
}

/**
 * 对消费者实际解码出的字节做最终校验。
 *
 * 结构解析只证明“信封自称一致”；main/renderer 必须各自解码 body、重算 SHA256，
 * 再调用本函数。未经过这一步的正文或原件不得显示、保存或交给外部程序。
 */
export function assertAuthorizedContentBytes(
  envelope: AuthorizedContentEnvelope,
  decodedBytes: Uint8Array,
  actualSha256: string,
): void {
  const normalizedSha256 = String(actualSha256 || '').trim().toLowerCase();
  if (decodedBytes.byteLength !== envelope.content.byteLength) {
    throw new Error('授权内容实际字节数与信封不一致');
  }
  if (!SHA256_PATTERN.test(normalizedSha256)
    || normalizedSha256 !== envelope.content.sha256
    || normalizedSha256 !== envelope.receipt.representationSha256) {
    throw new Error('授权内容实际指纹与信封或权威回执不一致');
  }
}
