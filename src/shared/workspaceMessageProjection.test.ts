import assert from 'node:assert/strict';
import test from 'node:test';

import type { ChatMessage } from './types.js';
import {
  isWorkspaceProjectionResponseStale,
  isWorkspaceProjectionStructurallyUnchanged,
  mergeWorkspaceMessageProjection,
  sequenceWorkspaceMessages,
} from './workspaceMessageProjection.js';
import type { SequencedWorkspaceChatMessage } from './workspaceMessageProjection.js';
import {
  isWorkspaceAnswerDerivativeUsable,
  partitionWorkspaceAnswerDerivativeIds,
} from './workspaceAnswerUsability.js';


function message(projection: 'full' | 'summary'): ChatMessage {
  return {
    id: 'm-1',
    threadId: 'thread-1',
    role: 'assistant',
    content: '完整回答',
    createdAt: '2026-07-19T00:00:00.000Z',
    status: 'success',
    payloadProjection: projection,
    evidence: projection === 'full'
      ? [{ id: 'e-1', sourceType: 'document', title: '证据', excerpt: '完整证据', matchedTerms: ['证据'] }]
      : [],
    retrievalSummary: projection === 'full' ? { selectedHits: [{ id: 'hit-1' }] } : {},
  };
}

test('summary refresh preserves full evidence and retrieval trace', () => {
  const full = message('full');
  const merged = mergeWorkspaceMessageProjection(full, message('summary'));

  assert.equal(merged.payloadProjection, 'full');
  assert.deepEqual(merged.evidence, full.evidence);
  assert.deepEqual(merged.retrievalSummary, full.retrievalSummary);
});

test('thread detail upgrades an earlier summary', () => {
  const full = message('full');
  const merged = mergeWorkspaceMessageProjection(message('summary'), full);

  assert.equal(merged.payloadProjection, 'full');
  assert.deepEqual(merged.evidence, full.evidence);
  assert.deepEqual(merged.retrievalSummary, full.retrievalSummary);
});

test('completed polling payload replaces the transient loading projection', () => {
  const loading: ChatMessage = {
    ...message('summary'),
    content: '模型正在直接阅读原始文档资料包并生成回答。',
    status: 'loading',
    retrievalSummary: {
      phase: 'generating',
      stageLabel: '还在继续生成',
    },
  };
  const completed: ChatMessage = {
    ...message('full'),
    content: '这是已经完成的正式回答。',
    status: 'success',
    answerMode: 'grounded_answer',
    evidenceStatus: 'sufficient',
  };

  const merged = mergeWorkspaceMessageProjection(loading, completed);

  assert.equal(merged.status, 'success');
  assert.equal(merged.content, '这是已经完成的正式回答。');
  assert.equal(merged.payloadProjection, 'full');
});

test('late loading projection cannot reopen a completed assistant message', () => {
  const completed: ChatMessage = {
    ...message('full'),
    content: '这是已经完成的正式回答。',
    status: 'success',
    answerMode: 'grounded_answer',
    evidenceStatus: 'sufficient',
  };
  const staleLoading: ChatMessage = {
    ...message('summary'),
    content: '模型正在直接阅读原始文档资料包并生成回答。',
    status: 'loading',
    retrievalSummary: {
      phase: 'generating',
      stageLabel: '还在继续生成',
    },
  };

  const merged = mergeWorkspaceMessageProjection(completed, staleLoading);

  assert.equal(merged.status, 'success');
  assert.equal(merged.content, '这是已经完成的正式回答。');
  assert.equal(merged.payloadProjection, 'full');
});

test('same-length workspace refresh is not short-circuited when message state and content change', () => {
  const previous = {
    client: { id: 'client-1' },
    recentMessages: [{ ...message('summary'), content: '正在生成', status: 'loading' as const }],
  };
  const incoming = {
    client: { id: 'client-1' },
    recentMessages: [{
      ...message('summary'),
      content: '生成失败',
      status: 'success' as const,
      answerMode: 'system_failure' as const,
      evidenceStatus: 'none' as const,
      failureReason: '模型超时',
    }],
  };

  assert.equal(previous.recentMessages.length, incoming.recentMessages.length);
  assert.equal(isWorkspaceProjectionStructurallyUnchanged(previous, incoming), false);
});

test('unchanged same-length summary still takes the lightweight structural fast path', () => {
  const previous = {
    client: { id: 'client-1' },
    recentMessages: sequenceWorkspaceMessages([message('summary')], 10),
    documents: [{ id: 'document-1', largePayload: 'old-heavy-data' }],
  };
  const incoming = {
    client: { id: 'client-1' },
    recentMessages: sequenceWorkspaceMessages([message('summary')], 11),
    documents: [{ id: 'document-1', largePayload: 'new-heavy-data' }],
  };

  assert.equal(isWorkspaceProjectionStructurallyUnchanged(previous, incoming), true);
});

test('older full detail cannot overwrite newer summary metadata', () => {
  const newerSummary: SequencedWorkspaceChatMessage = {
    ...message('summary'),
    content: '新的失败说明',
    answerMode: 'system_failure' as const,
    evidenceStatus: 'none' as const,
    failureReason: '新请求已失败',
    projectionRequestSequence: 22,
  };
  const olderFull: SequencedWorkspaceChatMessage = {
    ...message('full'),
    content: '旧的成功回答',
    answerMode: 'grounded_answer' as const,
    evidenceStatus: 'sufficient' as const,
    failureReason: null,
    projectionRequestSequence: 21,
  };

  const merged = mergeWorkspaceMessageProjection(newerSummary, olderFull);

  assert.equal(merged.content, '新的失败说明');
  assert.equal(merged.answerMode, 'system_failure');
  assert.equal(merged.failureReason, '新请求已失败');
  assert.equal(merged.payloadProjection, 'summary');
  assert.deepEqual(merged.evidence, []);
  assert.equal(isWorkspaceProjectionResponseStale(21, 22), true);
});

test('newer full detail still upgrades summary after an out-of-order response was rejected', () => {
  const summary: SequencedWorkspaceChatMessage = {
    ...message('summary'),
    content: '最新回答',
    projectionRequestSequence: 22,
  };
  const freshFull: SequencedWorkspaceChatMessage = {
    ...message('full'),
    content: '最新回答',
    projectionRequestSequence: 23,
  };

  const merged = mergeWorkspaceMessageProjection(summary, freshFull);

  assert.equal(merged.payloadProjection, 'full');
  assert.equal(merged.projectionRequestSequence, 23);
  assert.equal(merged.evidence.length, 1);
  assert.equal(isWorkspaceProjectionResponseStale(23, 23), false);
});

test('NEG-TRUTH-003/010 rejected compact summary cannot inherit unsafe full fields', () => {
  const full = message('full');
  full.retrievalSummary = {
    answerMaterial: { directAnswerSeed: '不受支持的旧正文' },
    workspaceAnswerExperience: { actionCards: [{ actionType: 'create_task' }] },
  };
  const rejected: ChatMessage = {
    ...message('summary'),
    content: '当前原始资料不足，已撤回答正文。',
    answerMode: 'grounded_fallback',
    failureReason: 'unsupported_source_assertion',
    retrievalSummary: {
      answerUsability: { usableForDerivative: false },
      workspaceAnswerExperience: { actionCards: [] },
    },
  };

  const merged = mergeWorkspaceMessageProjection(full, rejected);

  assert.equal(merged.payloadProjection, 'summary');
  assert.deepEqual(merged.evidence, []);
  assert.deepEqual(merged.retrievalSummary, rejected.retrievalSummary);
  assert.equal(isWorkspaceAnswerDerivativeUsable(merged), false);
});

test('NEG-TRUTH-012 one derivative gate covers historical exact truth reason', () => {
  const rejected: ChatMessage = {
    ...message('full'),
    failureReason: null,
    retrievalSummary: {
      answerQuality: { reason: 'unsupported_source_assertion' },
    },
  };
  assert.equal(isWorkspaceAnswerDerivativeUsable(rejected), false);
});

test('NEG-TRUTH-012 one derivative gate covers every backend truth rejection reason', () => {
  const rejectionReasons = [
    'legacy_answer_unreviewed',
    'answer_truth_rejected',
    'answer_truth_unavailable',
    'unsupported_source_assertion',
    'strict_source_scope_missing',
    'strict_source_not_found',
    'strict_source_ambiguous',
    'strict_source_missing_stable_id',
    'strict_source_working_document_mismatch',
    'strict_source_review_unavailable',
  ];

  for (const failureReason of rejectionReasons) {
    const rejected: ChatMessage = {
      ...message('summary'),
      failureReason,
      retrievalSummary: {},
    };
    assert.equal(
      isWorkspaceAnswerDerivativeUsable(rejected),
      false,
      `${failureReason} must fail closed in the frontend derivative gate`,
    );
  }
});

test('NEG-TRUTH-012 persisted export bag drops answer that later becomes rejected', () => {
  const exportBag = ['m-1'];
  const beforeRejection = partitionWorkspaceAnswerDerivativeIds(exportBag, [message('full')]);
  assert.deepEqual(beforeRejection.usableIds, ['m-1']);
  assert.deepEqual(beforeRejection.invalidIds, []);

  const rejected: ChatMessage = {
    ...message('summary'),
    failureReason: 'unsupported_source_assertion',
    retrievalSummary: {
      answerUsability: { usableForDerivative: false },
    },
  };
  const afterRejection = partitionWorkspaceAnswerDerivativeIds(exportBag, [rejected]);
  assert.deepEqual(afterRejection.usableIds, []);
  assert.deepEqual(afterRejection.invalidIds, ['m-1']);
  assert.deepEqual(afterRejection.usableMessages, []);
});
