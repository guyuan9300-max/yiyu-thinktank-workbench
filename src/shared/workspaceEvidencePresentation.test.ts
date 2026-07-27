import test from 'node:test';
import assert from 'node:assert/strict';

import {
  buildEvidenceCitationCards,
  EVIDENCE_CITATION_ROLE_LABELS,
  projectKnowledgeSearchHitToEvidence,
  resolveWorkspaceAnswerEvidenceBinding,
} from './workspaceEvidencePresentation.js';
import type { EvidenceItem, KnowledgeSearchHit } from './types.js';

test('buildEvidenceCitationCards sorts direct contract evidence ahead of generic high score evidence', () => {
  const cards = buildEvidenceCitationCards([
    {
      id: 'meeting',
      title: '教师赋能一季度沟通会议纪要.docx',
      excerpt: '会议讨论了项目下一步推进安排。',
      sourceType: 'meeting_note',
      path: '/tmp/教师赋能一季度沟通会议纪要.docx',
      score: 9,
      matchedTerms: [],
      retrievalStage: 'raw_chunk',
    },
    {
      id: 'contract',
      title: '测试机构A咨询合同（0907）.docx',
      excerpt: '服务费用为40万元，并按合同约定分期付款。',
      sourceType: 'raw_document',
      path: '/tmp/测试机构A咨询合同（0907）.docx',
      score: 1,
      matchedTerms: [],
      retrievalStage: 'raw_chunk',
      citationRole: 'direct_support',
      citationPriority: 100,
      citationReason: 'contract_facts_answered_from_contract_source',
    },
  ] satisfies EvidenceItem[]);

  assert.equal(cards[0]?.sourceTitle, '测试机构A咨询合同（0907）.docx');
  assert.equal(cards[0]?.citationRole, 'direct_support');
  assert.equal(EVIDENCE_CITATION_ROLE_LABELS.direct_support, '直接依据');
});

test('projectKnowledgeSearchHitToEvidence preserves stable identity and source provenance', () => {
  const hit = {
    documentId: 'doc-stable-1',
    chunkId: 'chunk-1',
    documentFamilyId: 'raw_file:唯一资料',
    canonicalKind: 'client_overview',
    originType: 'judgment_version',
    originId: 'judgment-1',
    isSearchable: true,
    title: '客户概览',
    excerpt: '这是系统综合判断，不是原始文件。',
    score: 2.4,
    coverage: 0.8,
    stage: 'state_pool',
    path: '/virtual/client_overview.md',
    originalPath: null,
    managedPath: '/managed/client_overview.md',
    markdownPath: '/managed/client_overview.md',
    openableKind: 'system_card',
    sourceAvailability: 'machine_readable_only',
    originalAvailable: false,
    machineReadableAvailable: true,
    openOriginalDisabledReason: '系统综合判断没有独立原文',
    sectionLabel: '背景',
    matchedTerms: ['判断'],
  } satisfies KnowledgeSearchHit;

  const evidence = projectKnowledgeSearchHitToEvidence(hit, 'search-1', 0);

  assert.equal(evidence.documentId, 'doc-stable-1');
  assert.equal(evidence.documentFamilyId, 'raw_file:唯一资料');
  assert.equal(evidence.canonicalKind, 'client_overview');
  assert.equal(evidence.originType, 'judgment_version');
  assert.equal(evidence.originId, 'judgment-1');
  assert.equal(evidence.openableKind, 'system_card');
  assert.equal(evidence.sourceAvailability, 'machine_readable_only');
  assert.equal(evidence.originalPath, null);
  assert.equal(evidence.retrievalStage, 'state_pool');

  const card = buildEvidenceCitationCards([evidence])[0];
  assert.equal(card?.primarySnippet.documentId, 'doc-stable-1');
  assert.equal(card?.primarySnippet.chunkId, 'chunk-1');
  assert.equal(card?.primarySnippet.documentFamilyId, 'raw_file:唯一资料');
  assert.equal(card?.primarySnippet.canonicalKind, 'client_overview');
  assert.equal(card?.primarySnippet.originType, 'judgment_version');
  assert.equal(card?.primarySnippet.originId, 'judgment-1');
});

test('projectKnowledgeSearchHitToEvidence leaves legacy hits without an id explicitly unavailable', () => {
  const legacyHit = {
    title: '旧版搜索结果',
    excerpt: '旧版接口没有返回资料标识。',
    score: 1,
    stage: 'raw_chunk',
    path: '/legacy/result.md',
    matchedTerms: [],
  } satisfies KnowledgeSearchHit;

  const evidence = projectKnowledgeSearchHitToEvidence(legacyHit, 'legacy-search', 0);

  assert.equal(evidence.documentId, null);
  assert.equal(evidence.canonicalKind, null);
  assert.equal(evidence.openableKind, 'unknown');
  assert.equal(evidence.sourceAvailability, 'unknown');
  assert.equal(evidence.originalPath, null);
});

test('one stable document stays one main card while multiple matched sections remain as snippets', () => {
  const shared = {
    title: 'weekly_review.txt',
    sourceType: 'knowledge_chunk',
    documentId: 'doc-weekly-review',
    documentFamilyId: 'raw_file:weekly_review',
    canonicalKind: 'raw_file',
    path: '/tmp/weekly_review.txt',
    retrievalStage: 'raw_chunk' as const,
    matchedTerms: ['推进'],
  };
  const cards = buildEvidenceCitationCards([
    {
      ...shared,
      id: 'hit-people',
      chunkId: 'chunk-people',
      sectionLabel: '人员分工',
      excerpt: '内部李老师推进，但拍板的是陈秘书长。',
      score: 3,
    },
    {
      ...shared,
      id: 'hit-risk',
      chunkId: 'chunk-risk',
      sectionLabel: '风险',
      excerpt: '学校配合度不确定，教师端试点时间紧。',
      score: 2,
    },
  ] satisfies EvidenceItem[]);

  assert.equal(cards.length, 1, '同一稳定资料不得因命中不同章节占据多张主卡');
  assert.deepEqual(
    cards[0]?.snippets.map((snippet) => snippet.chunkId).sort(),
    ['chunk-people', 'chunk-risk'],
    '不同原文片段应在同一资料卡内保留',
  );
});

test('raw material and AI-derived judgment never collapse merely because they share one family', () => {
  const cards = buildEvidenceCitationCards([
    {
      id: 'raw-rci',
      title: '示例仁慈原始会议纪要',
      excerpt: '预算30万。',
      sourceType: 'knowledge_chunk',
      documentId: 'doc-rci-raw',
      documentFamilyId: 'family-rci',
      canonicalKind: 'raw_file',
      path: '/tmp/rci-raw.md',
      retrievalStage: 'raw_chunk',
      matchedTerms: [],
    },
    {
      id: 'derived-rci',
      title: '系统衍生战略概览',
      excerpt: 'AI推断：建议全国扩张。',
      sourceType: 'knowledge_chunk',
      documentId: 'doc-rci-derived',
      documentFamilyId: 'family-rci',
      canonicalKind: 'system_derived',
      path: '/tmp/rci-derived.md',
      retrievalStage: 'state_pool',
      matchedTerms: [],
    },
  ] satisfies EvidenceItem[]);

  assert.equal(cards.length, 2);
  assert.deepEqual(
    cards.map((card) => card.sourceTitle).sort(),
    ['示例仁慈原始会议纪要', '系统衍生战略概览'].sort(),
  );
});

test('missing stable identity fails open as separate evidence instead of family-based fuzzy merging', () => {
  const cards = buildEvidenceCitationCards([
    {
      id: 'legacy-raw-rci',
      title: '旧原文',
      excerpt: '原始记录。',
      sourceType: 'knowledge_chunk',
      documentFamilyId: 'family-rci',
      canonicalKind: 'raw_file',
      matchedTerms: [],
    },
    {
      id: 'legacy-derived-rci',
      title: '旧衍生判断',
      excerpt: 'AI 新增判断。',
      sourceType: 'knowledge_chunk',
      documentFamilyId: 'family-rci',
      canonicalKind: 'system_derived',
      matchedTerms: [],
    },
  ] satisfies EvidenceItem[]);

  assert.equal(cards.length, 2, '缺少稳定资料编号时不得使用家族模糊折叠');
});

test('two evidence items with empty ids never collapse into one unknown card', () => {
  const cards = buildEvidenceCitationCards([
    {
      id: '',
      title: '无编号证据一',
      excerpt: '预算30万。',
      sourceType: 'knowledge_chunk',
      canonicalKind: 'raw_file',
      matchedTerms: [],
    },
    {
      id: '',
      title: '无编号证据二',
      excerpt: '预算50万。',
      sourceType: 'knowledge_chunk',
      canonicalKind: 'raw_file',
      matchedTerms: [],
    },
  ] satisfies EvidenceItem[]);

  assert.equal(cards.length, 2);
});

test('same document id with conflicting canonical kinds is quarantined instead of shown as two sources', () => {
  const cards = buildEvidenceCitationCards([
    {
      id: 'contaminated-raw',
      title: '被污染的原文身份',
      excerpt: '预算30万。',
      sourceType: 'knowledge_chunk',
      documentId: 'doc-contaminated',
      canonicalKind: 'raw_file',
      matchedTerms: [],
    },
    {
      id: 'contaminated-derived',
      title: '被污染的衍生身份',
      excerpt: 'AI判断预算50万。',
      sourceType: 'knowledge_chunk',
      documentId: 'doc-contaminated',
      canonicalKind: 'system_derived',
      matchedTerms: [],
    },
  ] satisfies EvidenceItem[]);

  assert.equal(cards.length, 0, '身份冲突对象必须整体隔离，不能制造虚假双源佐证');
});

test('answer evidence binding selects an exact stable document instead of a same-name neighbor', () => {
  const evidence = [
    {
      id: 'evidence-a',
      title: '同名材料.docx',
      excerpt: 'A 项目材料。',
      sourceType: 'knowledge_chunk',
      documentId: 'doc_a',
      knowledgeDocumentId: 'kd_a',
      v2DocumentId: 'v2doc_a',
      chunkId: 'v2chunk_a',
      documentFamilyId: 'version-chain-a',
      originType: 'source_registry',
      originId: 'source-a',
      isSearchable: true,
      sourceAvailability: 'original_available',
      openableKind: 'original_file',
      originalPath: '/isolated/a/同名材料.docx',
      matchedTerms: [],
    },
    {
      id: 'evidence-b',
      title: '同名材料.docx',
      excerpt: 'B 项目材料。',
      sourceType: 'knowledge_chunk',
      documentId: 'doc_b',
      knowledgeDocumentId: 'kd_b',
      v2DocumentId: 'v2doc_b',
      chunkId: 'v2chunk_b',
      documentFamilyId: 'version-chain-b',
      originType: 'source_registry',
      originId: 'source-b',
      isSearchable: true,
      sourceAvailability: 'original_available',
      openableKind: 'original_file',
      originalPath: '/isolated/b/同名材料.docx',
      matchedTerms: [],
    },
  ] satisfies EvidenceItem[];

  const binding = resolveWorkspaceAnswerEvidenceBinding({
    id: 'evidence-b',
    title: '同名材料.docx',
    sourceType: 'knowledge_chunk',
    sourceKind: 'raw_chunk',
    excerpt: 'B 项目材料。',
    qualityLabel: 'medium',
    documentId: 'doc_b',
    knowledgeDocumentId: 'kd_b',
    v2DocumentId: 'v2doc_b',
    chunkId: 'v2chunk_b',
  }, evidence);

  assert.equal(binding.documentId, 'doc_b');
  assert.equal(binding.citationId, 'evidence-b');
  assert.equal(binding.evidenceId, 'v2chunk_b');
  assert.equal(binding.originId, 'source-b');
  assert.equal(binding.documentFamilyId, 'version-chain-b');
  assert.equal(binding.canOpen, true);
  assert.equal(binding.authorizedAction, 'view_authorized_evidence_chunk');
  assert.equal(binding.disabledReason, null);
});

test('path-free answer evidence remains clickable when all five stable identity slots match', () => {
  const chip = {
    id: 'citation_path_free_001', title: '无路径权威材料', excerpt: '精确证据。',
    sourceType: 'knowledge_chunk', sourceKind: 'raw_chunk', qualityLabel: 'high' as const,
    documentId: 'doc_path_free_001', knowledgeDocumentId: 'kd_path_free_001',
    v2DocumentId: 'v2doc_path_free_001', chunkId: 'chunk_path_free_001',
  };
  const evidence = [{
    id: chip.id, title: chip.title, excerpt: chip.excerpt, sourceType: chip.sourceType,
    documentId: chip.documentId, knowledgeDocumentId: chip.knowledgeDocumentId,
    v2DocumentId: chip.v2DocumentId, chunkId: chip.chunkId,
    isSearchable: true, sourceAvailability: 'original_available', matchedTerms: [],
  } satisfies EvidenceItem];
  const binding = resolveWorkspaceAnswerEvidenceBinding(chip, evidence);
  assert.equal(binding.canOpen, true);
  assert.equal(binding.authorizedAction, 'view_authorized_evidence_chunk');
  assert.equal('openPath' in binding, false);
});

test('a renderer-visible path can never compensate for a missing stable identity slot', () => {
  const chip = {
    id: 'citation_path_attack_001', title: '带路径但缺知识编号', excerpt: '内容。',
    sourceType: 'knowledge_chunk', sourceKind: 'raw_chunk', qualityLabel: 'medium' as const,
    documentId: 'doc_path_attack_001', knowledgeDocumentId: null,
    v2DocumentId: 'v2doc_path_attack_001', chunkId: 'chunk_path_attack_001',
  };
  const evidence = [{
    id: chip.id, title: chip.title, excerpt: chip.excerpt, sourceType: chip.sourceType,
    documentId: chip.documentId, knowledgeDocumentId: null,
    v2DocumentId: chip.v2DocumentId, chunkId: chip.chunkId,
    path: '/attacker/同名资料.docx', originalPath: '/attacker/同名资料.docx',
    isSearchable: true, sourceAvailability: 'original_available', openableKind: 'original_file', matchedTerms: [],
  } satisfies EvidenceItem];
  const binding = resolveWorkspaceAnswerEvidenceBinding(chip, evidence);
  assert.equal(binding.canOpen, false);
  assert.equal(binding.authorizedAction, null);
  assert.match(binding.disabledReason || '', /知识版本编号/);
});

test('answer evidence binding fails closed for revoked or unsearchable evidence', () => {
  const binding = resolveWorkspaceAnswerEvidenceBinding({
    id: 'evidence-revoked',
    title: '已撤销材料.docx',
    sourceType: 'knowledge_chunk',
    sourceKind: 'raw_chunk',
    excerpt: '旧内容。',
    qualityLabel: 'medium',
    documentId: 'doc_revoked',
    knowledgeDocumentId: 'kd_revoked',
    v2DocumentId: 'v2doc_revoked',
    chunkId: 'v2chunk_revoked',
  }, [{
    id: 'evidence-revoked',
    title: '已撤销材料.docx',
    excerpt: '旧内容。',
    sourceType: 'knowledge_chunk',
    documentId: 'doc_revoked',
    knowledgeDocumentId: 'kd_revoked',
    v2DocumentId: 'v2doc_revoked',
    chunkId: 'v2chunk_revoked',
    documentFamilyId: 'version-chain-revoked',
    originType: 'source_registry',
    originId: 'source-revoked',
    isSearchable: false,
    sourceAvailability: 'invalid_source',
    openableKind: 'original_file',
    originalPath: '/isolated/revoked.docx',
    openOriginalDisabledReason: '引用资料已被撤销',
    matchedTerms: [],
  } satisfies EvidenceItem]);

  assert.equal(binding.canOpen, false);
  assert.equal(binding.disabledReason, '引用资料已被撤销');
  assert.equal(binding.documentId, 'doc_revoked');
  assert.equal(binding.originId, 'source-revoked');
  assert.equal(binding.documentFamilyId, 'version-chain-revoked');
});

test('answer evidence binding rejects mismatched document identity and never falls back to title or path', () => {
  const binding = resolveWorkspaceAnswerEvidenceBinding({
    id: 'evidence-a',
    title: '同名材料.docx',
    sourceType: 'knowledge_chunk',
    sourceKind: 'raw_chunk',
    excerpt: '内容。',
    qualityLabel: 'medium',
    documentId: 'doc_wrong',
    knowledgeDocumentId: 'kd_a',
    v2DocumentId: 'v2doc_a',
    chunkId: 'v2chunk_a',
  }, [{
    id: 'evidence-a',
    title: '同名材料.docx',
    excerpt: '内容。',
    sourceType: 'knowledge_chunk',
    documentId: 'doc_a',
    knowledgeDocumentId: 'kd_a',
    v2DocumentId: 'v2doc_a',
    chunkId: 'v2chunk_a',
    isSearchable: true,
    sourceAvailability: 'original_available',
    openableKind: 'original_file',
    originalPath: '/isolated/a/同名材料.docx',
    matchedTerms: [],
  } satisfies EvidenceItem]);

  assert.equal(binding.canOpen, false);
  assert.match(binding.disabledReason || '', /身份.*不一致/);
});

test('answer evidence binding requires three distinct citation identities and the four storage slots', () => {
  const baseChip = {
    id: 'citation_runtime_001',
    title: '权威材料.docx',
    sourceType: 'knowledge_chunk',
    sourceKind: 'raw_chunk',
    excerpt: '内容。',
    qualityLabel: 'medium' as const,
    documentId: 'doc_runtime_001',
    knowledgeDocumentId: 'kd_runtime_001',
    v2DocumentId: 'v2doc_runtime_001',
    chunkId: 'v2chunk_runtime_001',
  };
  const evidence = [{
    id: 'citation_runtime_001',
    title: '权威材料.docx',
    excerpt: '内容。',
    sourceType: 'knowledge_chunk',
    documentId: 'doc_runtime_001',
    knowledgeDocumentId: 'kd_runtime_001',
    v2DocumentId: 'v2doc_runtime_001',
    chunkId: 'v2chunk_runtime_001',
    isSearchable: true,
    sourceAvailability: 'original_available',
    openableKind: 'original_file',
    originalPath: '/isolated/runtime.docx',
    matchedTerms: [],
  } satisfies EvidenceItem];

  assert.equal(resolveWorkspaceAnswerEvidenceBinding({ ...baseChip, chunkId: null }, evidence).canOpen, false);
  assert.match(
    resolveWorkspaceAnswerEvidenceBinding({ ...baseChip, chunkId: null }, evidence).disabledReason || '',
    /证据切块编号/,
  );
  const wrongDocumentSlot = resolveWorkspaceAnswerEvidenceBinding({
    ...baseChip,
    documentId: 'kd_runtime_001',
  }, evidence);
  assert.equal(wrongDocumentSlot.canOpen, false);
  assert.match(wrongDocumentSlot.disabledReason || '', /documents.*稳定编号/);
  const reusedSlot = resolveWorkspaceAnswerEvidenceBinding({
    ...baseChip,
    chunkId: 'citation_runtime_001',
  }, evidence);
  assert.equal(reusedSlot.canOpen, false);
  assert.match(reusedSlot.disabledReason || '', /错槽复用/);
});

test('answer evidence binding blocks duplicate receipts that disagree on source or version chain', () => {
  const chip = {
    id: 'evidence-conflict',
    title: '版本材料.docx',
    sourceType: 'knowledge_chunk',
    sourceKind: 'raw_chunk',
    excerpt: '内容。',
    qualityLabel: 'medium',
    documentId: 'doc_version_2',
    knowledgeDocumentId: 'kd_version_2',
    v2DocumentId: 'v2doc_version_2',
    chunkId: 'v2chunk_version_2',
  } as const;
  const common = {
    id: 'evidence-conflict',
    title: '版本材料.docx',
    excerpt: '内容。',
    sourceType: 'knowledge_chunk',
    documentId: 'doc_version_2',
    knowledgeDocumentId: 'kd_version_2',
    v2DocumentId: 'v2doc_version_2',
    chunkId: 'v2chunk_version_2',
    isSearchable: true,
    sourceAvailability: 'original_available',
    openableKind: 'original_file',
    originalPath: '/isolated/version-2.docx',
    matchedTerms: [],
  } satisfies EvidenceItem;

  const binding = resolveWorkspaceAnswerEvidenceBinding(chip, [
    { ...common, documentFamilyId: 'version-chain-a', originType: 'source_registry', originId: 'source-a' },
    { ...common, documentFamilyId: 'version-chain-b', originType: 'source_registry', originId: 'source-b' },
  ]);

  assert.equal(binding.canOpen, false);
  assert.match(binding.disabledReason || '', /身份发生冲突/);
});
