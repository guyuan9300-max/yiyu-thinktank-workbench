import type { ChatMessage } from './types.js';
import { isWorkspaceAnswerDerivativeUsable } from './workspaceAnswerUsability.js';

export type SequencedWorkspaceChatMessage = ChatMessage & {
  /**
   * Renderer-only monotonic sequence. It is deliberately not persisted or sent
   * to the backend; it only orders concurrently requested summary/detail data.
   */
  projectionRequestSequence?: number;
};

const MESSAGE_SUMMARY_FRESHNESS_FIELDS = [
  'id',
  'threadId',
  'role',
  'content',
  'createdAt',
  'status',
  'modelRoute',
  'llmInvoked',
  'providerUsed',
  'answerMode',
  'evidenceStatus',
  'failureReason',
] as const satisfies ReadonlyArray<keyof ChatMessage>;

const WORKSPACE_LIST_KEYS = [
  'folders', 'documents', 'documentCards', 'imports', 'knowledgeJobs',
  'recentReclassEvents', 'memoryCards', 'threads', 'recentMessages',
  'analysisRuns', 'meetings', 'goals', 'dnaModules', 'projectModules',
  'projectFlows', 'dnaTerms', 'relatedTasks', 'latestJudgments',
  'latestTopics', 'latestConflicts', 'latestOpenQuestions', 'latestRunLogs',
] as const;

function areMessageSummariesEqual(left: unknown, right: unknown): boolean {
  const leftMessages = Array.isArray(left) ? left as Array<Record<string, unknown>> : [];
  const rightMessages = Array.isArray(right) ? right as Array<Record<string, unknown>> : [];
  if (leftMessages.length !== rightMessages.length) return false;
  for (let index = 0; index < leftMessages.length; index += 1) {
    const leftMessage = leftMessages[index];
    const rightMessage = rightMessages[index];
    for (const field of MESSAGE_SUMMARY_FRESHNESS_FIELDS) {
      if (leftMessage[field] !== rightMessage[field]) return false;
    }
  }
  return true;
}

/**
 * Cheap workspace refresh guard. It keeps the old O(list count) fast path for
 * large/heavy collections, but compares every lightweight message field that
 * can change what the chat UI shows. This catches same-count state/content
 * changes without JSON-stringifying evidence and retrieval payloads.
 */
export function isWorkspaceProjectionStructurallyUnchanged(
  previous: Record<string, any> | null | undefined,
  incoming: Record<string, any> | null | undefined,
): boolean {
  if (previous === incoming) return true;
  if (!previous || !incoming) return false;
  if (previous.client?.id !== incoming.client?.id) return false;
  for (const key of WORKSPACE_LIST_KEYS) {
    const left = previous[key];
    const right = incoming[key];
    const leftLength = Array.isArray(left) ? left.length : 0;
    const rightLength = Array.isArray(right) ? right.length : 0;
    if (leftLength !== rightLength) return false;
  }
  if (!areMessageSummariesEqual(previous.recentMessages, incoming.recentMessages)) return false;
  if (previous.surrogateCount !== incoming.surrogateCount) return false;
  if (previous.memoryDocCount !== incoming.memoryDocCount) return false;
  if (previous.knowledgeStatus?.lastIndexedAt !== incoming.knowledgeStatus?.lastIndexedAt) return false;
  if (previous.knowledgeStatus?.totalDocs !== incoming.knowledgeStatus?.totalDocs) return false;
  if (previous.knowledgeStatus?.pendingDocs !== incoming.knowledgeStatus?.pendingDocs) return false;
  if (previous.notebookSummary?.updatedAt !== incoming.notebookSummary?.updatedAt) return false;
  if (previous.latestContextPack?.id !== incoming.latestContextPack?.id) return false;
  if (previous.judgmentBundle?.updatedAt !== incoming.judgmentBundle?.updatedAt) return false;
  return true;
}

export function sequenceWorkspaceMessages<T extends ChatMessage>(
  messages: T[],
  projectionRequestSequence: number,
): Array<T & SequencedWorkspaceChatMessage> {
  return messages.map((message) => ({ ...message, projectionRequestSequence }));
}

export function isWorkspaceProjectionResponseStale(
  requestSequence: number,
  latestRequestSequence: number,
): boolean {
  return requestSequence < latestRequestSequence;
}

function applySummaryMetadata<T extends SequencedWorkspaceChatMessage>(target: T, source: T): T {
  return {
    ...target,
    content: source.content,
    createdAt: source.createdAt,
    status: source.status,
    modelRoute: source.modelRoute,
    llmInvoked: source.llmInvoked,
    providerUsed: source.providerUsed,
    answerMode: source.answerMode,
    evidenceStatus: source.evidenceStatus,
    failureReason: source.failureReason,
    projectionRequestSequence: source.projectionRequestSequence,
  };
}

/**
 * Merge a message from the workspace navigation bundle with a previously loaded
 * thread-detail message.  A summary's empty collections mean "not loaded" and
 * must never erase full evidence.
 */
export function mergeWorkspaceMessageProjection<T extends SequencedWorkspaceChatMessage>(
  existing: T | undefined,
  incoming: T,
): T {
  const existingSequence = existing?.projectionRequestSequence || 0;
  const incomingSequence = incoming.projectionRequestSequence || 0;
  const incomingIsKnownStale = Boolean(existing && existingSequence && incomingSequence && incomingSequence < existingSequence);

  if (existing && incomingIsKnownStale) {
    // A stale summary has no deep fields worth importing. A stale full response
    // is also rejected as a unit so its evidence cannot be paired with newer
    // answer text/status. The caller will re-request detail with a newer token.
    return existing;
  }
  if (existing?.role === 'assistant' && existing.status !== 'loading' && incoming.status === 'loading') {
    // Message lifecycle is monotonic. A delayed workspace summary or an older
    // in-flight poll must not reopen a message that already reached a terminal
    // state, otherwise the UI goes back to "still generating" indefinitely.
    return existing;
  }
  const incomingIsTerminalRejection = incoming.status !== 'loading' && !isWorkspaceAnswerDerivativeUsable(incoming);
  if (incomingIsTerminalRejection) {
    // A newer rejection is authoritative as a unit. Do not merge old full
    // evidence/material/actions back under the safe compact failure text.
    return incoming;
  }
  const existingIsTerminalRejection = Boolean(
    existing
    && existing.status !== 'loading'
    && !isWorkspaceAnswerDerivativeUsable(existing),
  );
  if (existing && existingIsTerminalRejection) {
    // A stale/legacy usable payload cannot revive a message already known to
    // have failed the truth gate.
    return existing;
  }
  if (existing && incoming.payloadProjection === 'summary' && existing.payloadProjection !== 'summary') {
    return applySummaryMetadata({
      ...incoming,
      ...existing,
    }, incoming);
  }
  return {
    ...(existing || {}),
    ...incoming,
  } as T;
}
