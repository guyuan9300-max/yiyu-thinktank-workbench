import type { ChatMessage } from './types.js';

export const TRUTH_REJECTION_REASONS = new Set([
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
]);

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

export function workspaceAnswerFailureReason(message: Pick<ChatMessage, 'failureReason' | 'retrievalSummary'>): string | null {
  const summary = asRecord(message.retrievalSummary);
  const quality = asRecord(summary.answerQuality);
  const finalization = asRecord(summary.workspaceAnswerFinalization);
  const usability = asRecord(summary.answerUsability);
  const candidates = [
    quality.reason,
    usability.failureReason,
    finalization.failureReason,
    message.failureReason,
  ];
  for (const candidate of candidates) {
    const normalized = typeof candidate === 'string' ? candidate.trim() : '';
    if (TRUTH_REJECTION_REASONS.has(normalized)) return normalized;
  }
  return null;
}

/** One frontend gate for every derivative action and projection merge. */
export function isWorkspaceAnswerDerivativeUsable(message: ChatMessage): boolean {
  if (message.role !== 'assistant') return true;
  const summary = asRecord(message.retrievalSummary);
  const usability = asRecord(summary.answerUsability);
  if (typeof usability.usableForDerivative === 'boolean') {
    return usability.usableForDerivative;
  }
  if (workspaceAnswerFailureReason(message)) return false;
  if (message.status === 'loading' || message.answerMode === 'system_failure') return false;
  return true;
}

/** Resolve persisted derivative IDs again at consumption time.
 *
 * A message may have entered a module-level export bag while it was usable and
 * later be replaced by a truth-rejected projection. Consumers must therefore
 * never trust the historic act of adding the ID to the bag.
 */
export function partitionWorkspaceAnswerDerivativeIds<T extends ChatMessage>(
  messageIds: readonly string[],
  messages: readonly T[],
): { usableMessages: T[]; usableIds: string[]; invalidIds: string[] } {
  const messageMap = new Map(messages.map((message) => [message.id, message]));
  const usableMessages: T[] = [];
  const usableIds: string[] = [];
  const invalidIds: string[] = [];
  for (const messageId of messageIds) {
    const message = messageMap.get(messageId);
    if (
      !message
      || message.role !== 'assistant'
      || !isWorkspaceAnswerDerivativeUsable(message)
    ) {
      invalidIds.push(messageId);
      continue;
    }
    usableMessages.push(message);
    usableIds.push(messageId);
  }
  return { usableMessages, usableIds, invalidIds };
}
