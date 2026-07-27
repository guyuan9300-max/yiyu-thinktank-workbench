import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import type { ClientAnalysisRun, KnowledgeSearchResult, LinkMaterialImportRun } from '../../shared/types';
import {
  initialWorkspaceClientUiState,
  workspaceClientUiReducer,
} from './workspaceClientUiStore';
import type { WorkspaceClientUiAction } from './workspaceClientUiStore';

const appSourcePath = fileURLToPath(new URL('../App.tsx', import.meta.url));

function run(overrides: Partial<ClientAnalysisRun>): ClientAnalysisRun {
  return {
    id: 'run-1',
    clientId: 'client-a',
    threadId: 'thread-a',
    userMessageId: 'user-a',
    assistantMessageId: 'assistant-a',
    question: '介绍客户',
    status: 'running',
    phase: 'generating_long_answer',
    progress: 40,
    progressFloor: 20,
    progressCeiling: 90,
    stageLabel: '正在生成',
    elapsedMs: 1000,
    evidenceSummary: {
      summaryText: '',
      masterHitCount: 0,
      surrogateHitCount: 0,
      rawChunkHitCount: 0,
      drillthroughUsed: false,
      coveredCategories: [],
      missingCategories: [],
      evidenceList: [],
    },
    longAnswerStatus: 'pending',
    summaryStatus: 'pending',
    answerMode: null,
    llmInvoked: false,
    timing: {},
    failureReason: null,
    assistantMessage: null,
    createdAt: '2026-05-03T00:00:00.000Z',
    updatedAt: '2026-05-03T00:00:01.000Z',
    ...overrides,
  };
}

test('workspace UI store isolates composer drafts by client', () => {
  const state = workspaceClientUiReducer(
    workspaceClientUiReducer(initialWorkspaceClientUiState, {
      type: 'setComposerDraft',
      clientKey: 'client-a',
      value: '测试机构A问题',
    }),
    {
      type: 'setComposerDraft',
      clientKey: 'client-b',
      value: '测试论坛A 问题',
    },
  );

  assert.equal(state.composerDraftByClient['client-a'], '测试机构A问题');
  assert.equal(state.composerDraftByClient['client-b'], '测试论坛A 问题');
});

test('workspace UI store keeps active runs and pending questions client scoped', () => {
  const state = [
    { type: 'setActiveRun' as const, clientId: 'client-a', run: run({ id: 'run-a', clientId: 'client-a' }) },
    { type: 'setActiveRun' as const, clientId: 'client-b', run: run({ id: 'run-b', clientId: 'client-b' }) },
    { type: 'setPendingQuestion' as const, clientId: 'client-a', pending: { question: 'A', startedAt: 't1' } },
  ].reduce(workspaceClientUiReducer, initialWorkspaceClientUiState);

  assert.equal(state.activeRunByClient['client-a'].id, 'run-a');
  assert.equal(state.activeRunByClient['client-b'].id, 'run-b');
  assert.equal(state.pendingQuestionByClient['client-a'].question, 'A');
  assert.equal(state.pendingQuestionByClient['client-b'], undefined);
});

test('workspace UI store merges thread messages without dropping existing messages', () => {
  const state = [
    {
      type: 'upsertThreadMessages' as const,
      threadId: 'thread-a',
      messages: [{ id: 'm1', threadId: 'thread-a', role: 'user' as const, content: 'Q', createdAt: '2026-05-03T00:00:00.000Z', status: 'success' as const, evidence: [] }],
    },
    {
      type: 'upsertThreadMessages' as const,
      threadId: 'thread-a',
      messages: [{ id: 'm2', threadId: 'thread-a', role: 'assistant' as const, content: 'A', createdAt: '2026-05-03T00:00:01.000Z', status: 'success' as const, evidence: [] }],
    },
  ].reduce(workspaceClientUiReducer, initialWorkspaceClientUiState);

  assert.deepEqual(state.threadMessagesById['thread-a'].map((item) => item.id), ['m1', 'm2']);
});

test('workspace UI store settles a polled assistant message from loading to success', () => {
  const loadingMessage = {
    id: 'assistant-a',
    threadId: 'thread-a',
    role: 'assistant' as const,
    content: '模型正在直接阅读原始文档资料包并生成回答。',
    createdAt: '2026-07-19T00:00:00.000Z',
    status: 'loading' as const,
    payloadProjection: 'summary' as const,
    evidence: [],
    retrievalSummary: { phase: 'generating', stageLabel: '还在继续生成' },
  };
  const completedMessage = {
    ...loadingMessage,
    content: '这是已经完成的正式回答。',
    status: 'success' as const,
    payloadProjection: 'full' as const,
    answerMode: 'grounded_answer' as const,
    evidenceStatus: 'sufficient' as const,
    evidence: [{ id: 'e-1', sourceType: 'document' as const, title: '原始资料', excerpt: '事实证据', matchedTerms: ['事实'] }],
  };

  const runningState = workspaceClientUiReducer(initialWorkspaceClientUiState, {
    type: 'upsertThreadMessages',
    threadId: 'thread-a',
    messages: [loadingMessage],
  });
  const completedState = workspaceClientUiReducer(runningState, {
    type: 'upsertThreadMessages',
    threadId: 'thread-a',
    messages: [completedMessage],
  });

  assert.equal(completedState.threadMessagesById['thread-a'][0].status, 'success');
  assert.equal(completedState.threadMessagesById['thread-a'][0].content, '这是已经完成的正式回答。');
  assert.equal(completedState.threadMessagesById['thread-a'][0].payloadProjection, 'full');
});

test('terminal analysis run atomically releases composer state and keeps the completed answer', () => {
  const loadingMessage = {
    id: 'assistant-a',
    threadId: 'thread-a',
    role: 'assistant' as const,
    content: '还在继续生成',
    createdAt: '2026-07-19T00:00:00.000Z',
    status: 'loading' as const,
    evidence: [],
  };
  const completedMessage = {
    ...loadingMessage,
    content: '完成答案',
    status: 'success' as const,
    answerMode: 'grounded_answer' as const,
    evidenceStatus: 'sufficient' as const,
  };
  const running = run({ assistantMessage: loadingMessage });
  const busyState = [
    { type: 'setActiveRun' as const, clientId: 'client-a', run: running },
    { type: 'setPendingQuestion' as const, clientId: 'client-a', pending: { question: '介绍客户', startedAt: 't1' } },
    { type: 'setOptimisticMessages' as const, threadId: 'thread-a', messages: [loadingMessage] },
    { type: 'upsertThreadMessages' as const, threadId: 'thread-a', messages: [loadingMessage] },
  ].reduce(workspaceClientUiReducer, initialWorkspaceClientUiState);

  const settled = workspaceClientUiReducer(busyState, {
    type: 'settleAnalysisRun',
    run: run({
      status: 'completed',
      progress: 100,
      assistantMessage: completedMessage,
    }),
  });

  assert.equal(settled.activeRunByClient['client-a'], undefined);
  assert.equal(settled.pendingQuestionByClient['client-a'], undefined);
  assert.equal(settled.optimisticMessagesByThread['thread-a'], undefined);
  assert.equal(settled.threadMessagesById['thread-a'][0].status, 'success');
  assert.equal(settled.threadMessagesById['thread-a'][0].content, '完成答案');
});

test('late terminal response cannot clear a newer active analysis run', () => {
  const newerRun = run({ id: 'run-2', question: '第二个问题' });
  const stateWithNewerRun = [
    { type: 'setActiveRun' as const, clientId: 'client-a', run: newerRun },
    { type: 'setPendingQuestion' as const, clientId: 'client-a', pending: { question: '第二个问题', startedAt: 't2' } },
  ].reduce(workspaceClientUiReducer, initialWorkspaceClientUiState);

  const afterLateResponse = workspaceClientUiReducer(stateWithNewerRun, {
    type: 'settleAnalysisRun',
    run: run({
      id: 'run-1',
      status: 'completed',
      assistantMessage: {
        id: 'assistant-a',
        threadId: 'thread-a',
        role: 'assistant',
        content: '第一个问题的完成答案',
        createdAt: '2026-07-19T00:00:00.000Z',
        status: 'success',
        evidence: [],
      },
    }),
  });

  assert.equal(afterLateResponse.activeRunByClient['client-a'].id, 'run-2');
  assert.equal(afterLateResponse.pendingQuestionByClient['client-a'].question, '第二个问题');
  assert.equal(afterLateResponse.threadMessagesById['thread-a'][0].content, '第一个问题的完成答案');
});

test('workspace UI store ignores unchanged thread message payloads', () => {
  const message = {
    id: 'm1',
    threadId: 'thread-a',
    role: 'user' as const,
    content: 'Q',
    createdAt: '2026-05-03T00:00:00.000Z',
    status: 'success' as const,
    evidence: [],
  };
  const state = workspaceClientUiReducer(initialWorkspaceClientUiState, {
    type: 'upsertThreadMessages',
    threadId: 'thread-a',
    messages: [message],
  });
  const nextState = workspaceClientUiReducer(state, {
    type: 'upsertThreadMessages',
    threadId: 'thread-a',
    messages: [{ ...message }],
  });

  assert.equal(nextState, state);
  assert.equal(nextState.threadMessagesById['thread-a'], state.threadMessagesById['thread-a']);
});

test('workspace summary refresh cannot erase evidence already loaded from thread detail', () => {
  const completeMessage = {
    id: 'm-full',
    threadId: 'thread-a',
    role: 'assistant' as const,
    content: '完整回答',
    createdAt: '2026-07-19T00:00:00.000Z',
    status: 'success' as const,
    payloadProjection: 'full' as const,
    evidence: [{ id: 'e-1', sourceType: 'document', title: '证据', excerpt: '完整证据', matchedTerms: ['证据'] }],
    retrievalSummary: { selectedHits: [{ id: 'hit-1' }] },
  };
  const withDetail = workspaceClientUiReducer(initialWorkspaceClientUiState, {
    type: 'upsertThreadMessages',
    threadId: 'thread-a',
    messages: [completeMessage],
  });
  const afterSummaryRefresh = workspaceClientUiReducer(withDetail, {
    type: 'upsertThreadMessages',
    threadId: 'thread-a',
    messages: [{
      ...completeMessage,
      payloadProjection: 'summary',
      evidence: [],
      retrievalSummary: {},
    }],
  });

  const preserved = afterSummaryRefresh.threadMessagesById['thread-a'][0];
  assert.deepEqual(preserved.evidence, completeMessage.evidence);
  assert.deepEqual(preserved.retrievalSummary, completeMessage.retrievalSummary);
  assert.equal(preserved.payloadProjection, 'full');
});

test('thread detail upgrades a workspace summary to the full payload', () => {
  const summary = {
    id: 'm-upgrade',
    threadId: 'thread-a',
    role: 'assistant' as const,
    content: '回答',
    createdAt: '2026-07-19T00:00:00.000Z',
    status: 'success' as const,
    payloadProjection: 'summary' as const,
    evidence: [],
    retrievalSummary: {},
  };
  const withSummary = workspaceClientUiReducer(initialWorkspaceClientUiState, {
    type: 'upsertThreadMessages',
    threadId: 'thread-a',
    messages: [summary],
  });
  const withDetail = workspaceClientUiReducer(withSummary, {
    type: 'upsertThreadMessages',
    threadId: 'thread-a',
    messages: [{
      ...summary,
      payloadProjection: 'full',
      evidence: [{ id: 'e-2', sourceType: 'document', title: '证据', excerpt: '详情证据', matchedTerms: ['证据'] }],
      retrievalSummary: { selectedHits: [{ id: 'hit-2' }] },
    }],
  });

  assert.equal(withDetail.threadMessagesById['thread-a'][0].payloadProjection, 'full');
  assert.equal(withDetail.threadMessagesById['thread-a'][0].evidence.length, 1);
});

test('workspace UI store persists file search and link import state per client', () => {
  const searchResult = {
    searchId: 'search-1',
    clientId: 'client-a',
    query: '合同',
    coverage: 1,
    matchedTerms: ['合同'],
    masterHitCount: 1,
    surrogateHitCount: 0,
    rawChunkHitCount: 0,
    drillthroughUsed: false,
    hits: [],
  } satisfies KnowledgeSearchResult;
  const linkRun = {
    runId: 'link-run-1',
    clientId: 'client-a',
    sourcePlatform: 'bilibili',
    sourceUrl: 'https://www.bilibili.com/video/BV1',
    title: '视频',
    status: 'running',
    stage: '下载临时媒体中',
    progress: 20,
    documentId: null,
    documentPath: null,
    mediaCacheStatus: 'not_downloaded',
    error: null,
    metadata: {},
    createdAt: '2026-05-03T00:00:00.000Z',
    updatedAt: '2026-05-03T00:00:01.000Z',
  } satisfies LinkMaterialImportRun;

  const state = [
    { type: 'setFileSearchQuery' as const, clientId: 'client-a', query: '合同' },
    { type: 'setFileSearchResult' as const, clientId: 'client-a', result: searchResult },
    { type: 'setLinkMaterialRun' as const, clientId: 'client-a', run: linkRun },
  ].reduce(workspaceClientUiReducer, initialWorkspaceClientUiState);

  assert.equal(state.fileSearchByClient['client-a'].query, '合同');
  assert.equal(state.fileSearchByClient['client-a'].result?.searchId, 'search-1');
  assert.equal(state.linkMaterialByClient['client-a'].run?.runId, 'link-run-1');
  assert.equal(state.fileSearchByClient['client-b'], undefined);
});

test('workspace UI store ignores unchanged default link material latest run', () => {
  const nextState = workspaceClientUiReducer(initialWorkspaceClientUiState, {
    type: 'setLatestLinkMaterialRun',
    clientId: 'client-a',
    run: null,
  });

  assert.equal(nextState, initialWorkspaceClientUiState);
  assert.equal(nextState.linkMaterialByClient['client-a'], undefined);
});

test('workspace UI store ignores unchanged link material latest run payloads', () => {
  const linkRun = {
    runId: 'link-run-1',
    clientId: 'client-a',
    sourcePlatform: 'bilibili',
    sourceUrl: 'https://www.bilibili.com/video/BV1',
    title: '视频',
    status: 'completed',
    stage: '完成',
    progress: 100,
    documentId: 'doc-1',
    documentPath: '/tmp/doc.md',
    mediaCacheStatus: 'cleaned',
    error: null,
    metadata: { pipelineMode: 'media_first' },
    createdAt: '2026-05-03T00:00:00.000Z',
    updatedAt: '2026-05-03T00:00:01.000Z',
  } satisfies LinkMaterialImportRun;
  const state = workspaceClientUiReducer(initialWorkspaceClientUiState, {
    type: 'setLatestLinkMaterialRun',
    clientId: 'client-a',
    run: linkRun,
  });
  const nextState = workspaceClientUiReducer(state, {
    type: 'setLatestLinkMaterialRun',
    clientId: 'client-a',
    run: { ...linkRun, metadata: { pipelineMode: 'media_first' } },
  });

  assert.equal(nextState, state);
  assert.equal(nextState.linkMaterialByClient['client-a'], state.linkMaterialByClient['client-a']);
});

test('workspace UI store persists selected thread, active message and surface mode per client', () => {
  const state = [
    { type: 'setSelectedThreadId' as const, clientId: 'client-a', threadId: 'thread-a' },
    { type: 'setSelectedThreadId' as const, clientId: 'client-b', threadId: 'thread-b' },
    { type: 'setActiveMessageId' as const, clientId: 'client-a', messageId: 'message-a' },
    { type: 'setSurfaceMode' as const, clientId: 'client-a', mode: 'setup' as const },
  ].reduce(workspaceClientUiReducer, initialWorkspaceClientUiState);

  assert.equal(state.selectedThreadIdByClient['client-a'], 'thread-a');
  assert.equal(state.selectedThreadIdByClient['client-b'], 'thread-b');
  assert.equal(state.activeMessageIdByClient['client-a'], 'message-a');
  assert.equal(state.surfaceModeByClient['client-a'], 'setup');
  assert.equal(state.activeMessageIdByClient['client-b'], undefined);
});

test('workspace UI store persists dialog and tool drafts per client', () => {
  const actions: WorkspaceClientUiAction[] = [
    { type: 'setAnswerActionState' as const, clientId: 'client-a', value: { message_1: 'vectorize' as const } },
    { type: 'setTextDocumentDraft' as const, clientId: 'client-a', value: { title: '文档', content: '内容' } },
    { type: 'setLinkMaterialDraft' as const, clientId: 'client-a', value: { url: 'https://example.com' } },
    { type: 'setFolderRecommendationState' as const, clientId: 'client-a', value: { open: true } },
    { type: 'setDocumentAutoRepairState' as const, clientId: 'client-a', value: { previewId: 'preview-1' } },
    { type: 'setImportDropZone' as const, clientId: 'client-a', zone: 'composer' as const },
    { type: 'setMeetingDrafts' as const, clientId: 'client-a', value: { meetingTitle: '周会' } },
  ];
  const state = actions.reduce(workspaceClientUiReducer, initialWorkspaceClientUiState);

  assert.equal(state.answerActionStateByClient['client-a'].message_1, 'vectorize');
  assert.deepEqual(state.textDocumentDraftByClient['client-a'], { title: '文档', content: '内容' });
  assert.deepEqual(state.linkMaterialDraftByClient['client-a'], { url: 'https://example.com' });
  assert.deepEqual(state.folderRecommendationStateByClient['client-a'], { open: true });
  assert.deepEqual(state.documentAutoRepairStateByClient['client-a'], { previewId: 'preview-1' });
  assert.equal(state.importDropZoneByClient['client-a'], 'composer');
  assert.deepEqual(state.meetingDraftsByClient['client-a'], { meetingTitle: '周会' });
  assert.equal(state.importDropZoneByClient['client-b'], undefined);
});

test('client workspace route no longer forces remount by current client key', () => {
  const appSource = readFileSync(appSourcePath, 'utf8');

  assert.equal(appSource.includes("key={currentClientId || 'no-client'}"), false);
  assert.equal(appSource.includes('useReducer(\n    workspaceClientUiReducer'), true);
  assert.equal(appSource.includes('const ClientWorkspaceView ='), false);
  assert.equal(appSource.includes('<ClientWorkspaceView>{renderClientWorkspaceView}</ClientWorkspaceView>'), true);
});
