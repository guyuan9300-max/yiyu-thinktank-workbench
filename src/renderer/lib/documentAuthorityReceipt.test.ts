import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import test from 'node:test';

import {
  assertAuthorizedContentBytes,
  parseAuthorizedContentEnvelope,
  parseDocumentAuthorityReceipt,
} from './documentAuthorityReceipt';

const expected = {
  clientId: 'client_runtime_001',
  documentId: 'doc_runtime_001',
  purpose: 'citation' as const,
  answerMessageId: 'msg_runtime_001',
  citationId: 'citation_runtime_001',
  evidenceId: 'chunk_runtime_001',
  knowledgeDocumentId: 'kd_runtime_001',
  v2DocumentId: 'v2doc_runtime_001',
  nowMs: Date.parse('2026-07-23T06:00:30Z'),
};

const validReceipt = () => ({
  contract: 'DQA-AUTHORITY-RECEIPT-v1.1',
  receiptId: 'dqar_runtime_001',
  generatedAt: '2026-07-23T06:00:00Z',
  knowledgeCutoff: '2026-07-23T06:00:00Z',
  purpose: 'citation',
  representation: 'evidence_chunk',
  decision: 'allow',
  reasonCode: 'ACTIVE_QUERYABLE',
  scopeKind: 'organization',
  organizationId: 'org_runtime_001',
  sandboxId: 'sbx_runtime_001',
  actorId: 'user_runtime_001',
  clientId: 'client_runtime_001',
  documentId: 'doc_runtime_001',
  answerMessageId: 'msg_runtime_001',
  citationId: 'citation_runtime_001',
  evidenceId: 'chunk_runtime_001',
  v2DocumentId: 'v2doc_runtime_001',
  knowledgeDocumentId: 'kd_runtime_001',
  versionFamilyId: 'family_runtime_001',
  versionNumber: 2,
  predecessorDocumentId: 'doc_runtime_000',
  predecessorSourceId: 'src_runtime_000',
  sourceId: 'src_runtime_001',
  lifecycle: 'ACTIVE',
  lifecycleVersion: 3,
  versionState: 'CURRENT',
  queryable: true,
  sourceContentSha256: 'a'.repeat(64),
  representationSha256: 'b'.repeat(64),
  sectionCount: 3,
  chunkCount: 8,
  activationAttemptId: 'iaa_runtime_001',
  activationGeneration: 2,
  materializationReceiptId: 'dmr_runtime_001',
  materializationKind: 'canonical',
  semanticReady: true,
  semanticGeneration: 2,
});

test('只接受与本次客户、文档、用途和证据完全一致的允许回执', () => {
  const parsed = parseDocumentAuthorityReceipt(validReceipt(), expected);
  assert.equal(parsed.documentId, expected.documentId);
  assert.equal(parsed.answerMessageId, expected.answerMessageId);
  assert.equal(parsed.citationId, expected.citationId);
  assert.equal(parsed.evidenceId, expected.evidenceId);
  assert.equal(parsed.lifecycle, 'ACTIVE');
  assert.equal(parsed.queryable, true);
});

test('撤销来源即使伪装成可查询和语义就绪也失败关闭', () => {
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), lifecycle: 'REVOKED' }, expected),
    /生命周期、版本或可查询状态相互矛盾/,
  );
});

test('前代证据、跨客户回执和错误用途均失败关闭', () => {
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), evidenceId: 'chunk_runtime_000' }, expected),
    /证据编号与本次引用不一致/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), clientId: 'client_other_001' }, expected),
    /不属于本次客户或文档/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), purpose: 'original_open' }, expected),
    /用途与本次操作不一致/,
  );
});

test('引用必须绑定三个不同的已发布身份，缺失或错槽均失败关闭', () => {
  assert.throws(
    () => parseDocumentAuthorityReceipt(validReceipt(), { ...expected, answerMessageId: null }),
    /缺少已发布回答、引用、知识版本或二代文档稳定编号/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), citationId: 'citation_other_001' }, expected),
    /不属于本次已发布回答或引用/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), knowledgeDocumentId: 'kd_runtime_002' }, expected),
    /二代文档或知识版本编号与本次引用不一致/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), v2DocumentId: 'v2doc_runtime_002' }, expected),
    /二代文档或知识版本编号与本次引用不一致/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({
      ...validReceipt(),
      citationId: 'chunk_runtime_001',
      evidenceId: 'citation_runtime_001',
    }, expected),
    /证据编号与本次引用不一致/,
  );
});

test('空投影、零代次和无效内容指纹不得伪装为成功', () => {
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), chunkCount: 0 }, expected),
    /没有非空且同代的语义投影/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), activationGeneration: 0 }, expected),
    /激活代次必须大于零/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), representationSha256: 'not-a-hash' }, expected),
    /内容指纹格式无效/,
  );
});

test('合同外权威字段、无时区时间和未知物化类型均失败关闭', () => {
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), lifecycleOverride: 'ACTIVE' }, expected),
    /合同未声明的字段/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), knowledgeCutoff: '2026-07-23T06:00:00' }, expected),
    /知识截止时间格式无效/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), materializationKind: 'legacy' }, expected),
    /物化类型无效/,
  );
});

test('过期、未来和知识截止倒挂的回执不能重放', () => {
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), generatedAt: '2026-07-23T05:57:00Z' }, expected),
    /已经过期或来自未来/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), generatedAt: '2026-07-23T06:02:00Z' }, expected),
    /已经过期或来自未来/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), knowledgeCutoff: '2026-07-23T06:00:01Z' }, expected),
    /知识截止时间晚于裁决时间/,
  );
});

test('原文打开可不要求语义投影，但仍要求同一权威文件和生命周期', () => {
  const receipt = {
    ...validReceipt(),
    purpose: 'original_open',
    representation: 'original_bytes',
    answerMessageId: null,
    citationId: null,
    evidenceId: null,
    semanticReady: false,
    semanticGeneration: 0,
    sectionCount: 0,
    chunkCount: 0,
  };
  const parsed = parseDocumentAuthorityReceipt(receipt, {
    ...expected,
    purpose: 'original_open',
    answerMessageId: null,
    citationId: null,
    evidenceId: null,
  });
  assert.equal(parsed.semanticReady, false);
  assert.equal(parsed.evidenceId, null);
});

test('用途和表示严格配对，机器正文不会被无关的向量未就绪阻断', () => {
  const machineText = {
    ...validReceipt(),
    purpose: 'document_edit',
    representation: 'machine_text',
    answerMessageId: null,
    citationId: null,
    evidenceId: null,
    semanticReady: false,
    semanticGeneration: 0,
    sectionCount: 0,
    chunkCount: 0,
  };
  const parsed = parseDocumentAuthorityReceipt(machineText, {
    ...expected,
    purpose: 'document_edit',
    representation: 'machine_text',
    answerMessageId: null,
    citationId: null,
    evidenceId: null,
  });
  assert.equal(parsed.semanticReady, false);
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...machineText, representation: 'evidence_chunk' }, {
      ...expected,
      purpose: 'document_edit',
      representation: 'evidence_chunk',
      answerMessageId: null,
      citationId: null,
      evidenceId: null,
    }),
    /用途与内容表示组合无效/,
  );
});

test('候选生成读取整份机器正文不要求向量，选择证据片段时必须通过语义门', () => {
  const candidate = {
    ...validReceipt(),
    purpose: 'candidate_generation',
    representation: 'machine_text',
    answerMessageId: null,
    citationId: null,
    evidenceId: null,
    semanticReady: false,
    semanticGeneration: 0,
    sectionCount: 0,
    chunkCount: 0,
  };
  assert.doesNotThrow(() => parseDocumentAuthorityReceipt(candidate, {
    ...expected,
    purpose: 'candidate_generation',
    representation: 'machine_text',
    answerMessageId: null,
    citationId: null,
    evidenceId: null,
  }));
  assert.throws(() => parseDocumentAuthorityReceipt({
    ...candidate,
    representation: 'evidence_chunk',
  }, {
    ...expected,
    purpose: 'candidate_generation',
    representation: 'evidence_chunk',
    answerMessageId: null,
    citationId: null,
    evidenceId: null,
  }), /语义可用状态/);
});

test('授权内容信封只做结构校验，消费者必须再核对真实字节和指纹', () => {
  const receipt = validReceipt();
  const envelope = parseAuthorizedContentEnvelope({
    contract: 'DQA-AUTHORIZED-CONTENT-v1',
    receipt,
    content: {
      representation: 'evidence_chunk',
      encoding: 'utf8',
      mediaType: 'text/plain',
      fileName: 'chunk.txt',
      title: '引用片段',
      kind: 'chunk',
      revision: 'rev_runtime_001',
      byteLength: 3,
      sha256: 'b'.repeat(64),
      body: 'abc',
    },
  }, { ...expected, representation: 'evidence_chunk' });
  assert.throws(
    () => assertAuthorizedContentBytes(
      envelope,
      new TextEncoder().encode('abc'),
      createHash('sha256').update('abc').digest('hex'),
    ),
    /实际指纹/,
    '不能把信封自报的摘要当成实际正文摘要',
  );
  assert.throws(() => parseAuthorizedContentEnvelope({
    contract: 'DQA-AUTHORIZED-CONTENT-v1',
    receipt,
    content: {
      representation: 'evidence_chunk', encoding: 'utf8', mediaType: 'text/plain',
      fileName: '../chunk.txt', title: '引用片段', kind: 'chunk', revision: 'rev_runtime_001',
      byteLength: 3, sha256: 'b'.repeat(64), body: 'abc',
    },
  }, { ...expected, representation: 'evidence_chunk' }), /文件名不得携带路径/);
  const missingContentField = {
    contract: 'DQA-AUTHORIZED-CONTENT-v1',
    receipt,
    content: {
      representation: 'evidence_chunk', encoding: 'utf8', mediaType: 'text/plain',
      fileName: 'chunk.txt', title: '引用片段', kind: 'chunk', revision: 'rev_runtime_001',
      byteLength: 3, sha256: 'b'.repeat(64),
    },
  };
  assert.throws(
    () => parseAuthorizedContentEnvelope(missingContentField, { ...expected, representation: 'evidence_chunk' }),
    /缺少冻结合同声明的字段/,
  );
});

test('一次性本地隔离沙箱必须用 null 明示没有组织，不接受空串伪装', () => {
  const parsed = parseDocumentAuthorityReceipt({
    ...validReceipt(),
    scopeKind: 'local_isolated',
    organizationId: null,
  }, expected);
  assert.equal(parsed.organizationId, null);
  assert.equal(parsed.scopeKind, 'local_isolated');
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), organizationId: '' }, expected),
    /组织编号/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({ ...validReceipt(), organizationId: null }, expected),
    /范围类型与组织编号相互矛盾/,
  );
  assert.throws(
    () => parseDocumentAuthorityReceipt({
      ...validReceipt(),
      scopeKind: 'local_isolated',
      organizationId: 'org_fake_001',
    }, expected),
    /范围类型与组织编号相互矛盾/,
  );
});
