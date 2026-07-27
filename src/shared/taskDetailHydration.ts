import type { Task } from './types.js';

const SUMMARY_AUTHORITATIVE_FIELDS = [
  'title',
  'status',
  'priority',
  'listId',
  'listName',
  'listColor',
  'ddl',
  'startDate',
  'dueDate',
  'durationMinutes',
  'deadlineAt',
  'scheduledStartAt',
  'scheduledEndAt',
  'reminderMinutesBefore',
  'completedAt',
  'scopeMode',
  'clientId',
  'clientName',
  'eventLineId',
  'eventLineName',
  'projectModuleId',
  'projectModuleName',
  'projectFlowId',
  'projectFlowName',
  'ownerId',
  'ownerName',
  'sourceType',
  'sourceId',
  'businessCategory',
  'currentBlocker',
  'nextAction',
  'recentDecision',
  'evidenceCount',
  'tags',
  'collaborationSummary',
  'viewerInboxStatus',
  'viewerRoles',
  'viewerAssignmentState',
  'viewerSurfaces',
  'viewerCapabilities',
  'syncStatus',
  'localMutationSeq',
  'syncError',
  'updatedAt',
] as const satisfies readonly (keyof Task)[];

function comparableTimestamp(value: string | undefined): number {
  const timestamp = Date.parse(value || '');
  return Number.isFinite(timestamp) ? timestamp : 0;
}

/**
 * Full detail is deliberately kept outside the task-board collection. When a
 * task-board refresh or optimistic mutation is newer than an in-flight detail
 * request, only list/calendar metadata is overlaid; detail-only fields continue
 * to come from the detail endpoint.
 */
export function mergeTaskDetailWithLatestSummary(detail: Task, summary?: Task | null): Task {
  if (!summary || detail.id !== summary.id) return detail;

  const detailMutationSeq = detail.localMutationSeq || 0;
  const summaryMutationSeq = summary.localMutationSeq || 0;
  const summaryIsNewer = summaryMutationSeq > detailMutationSeq
    || (
      summaryMutationSeq === detailMutationSeq
      && comparableTimestamp(summary.updatedAt) >= comparableTimestamp(detail.updatedAt)
    );
  if (!summaryIsNewer) return detail;

  const merged: Task = { ...detail };
  for (const field of SUMMARY_AUTHORITATIVE_FIELDS) {
    (merged as Record<keyof Task, Task[keyof Task]>)[field] = summary[field];
  }
  return merged;
}
