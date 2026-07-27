import type { Priority } from '../../../shared/types';
import type { TaskListStatusFilter } from '../../../shared/taskListPresentation';

/**
 * The renderer shares the same canonical status vocabulary as the pure
 * presentation model so filtering, counts, and labels cannot drift apart.
 */
export type { TaskListStatusFilter } from '../../../shared/taskListPresentation';

export const TASK_LIST_STATUS_PRESENTATION = [
  { value: 'all', label: '全部' },
  { value: 'active', label: '进行中' },
  { value: 'overdue', label: '逾期' },
  { value: 'completed', label: '已完成' },
] as const satisfies ReadonlyArray<{ value: TaskListStatusFilter; label: string }>;

export type TaskListStatusCounts = Partial<Record<TaskListStatusFilter, number>>;

export interface TaskListProjectOption {
  id: string;
  label: string;
  count?: number;
  disabled?: boolean;
}

export interface TaskListPersonPresentation {
  id: string;
  label: string;
}

export interface TaskListReferencePresentation {
  id: string;
  label: string;
}

export interface TaskListSchedulePresentation {
  label: string;
  /** ISO date or datetime used by the semantic time element. */
  dateTime?: string;
  ariaLabel?: string;
}

/**
 * Whitelisted card fields. Legacy list/source/sync fields are intentionally
 * absent so they cannot leak into the default task card by accident.
 */
export interface TaskListCardPresentation {
  id: string;
  title: string;
  completed: boolean;
  priority: Priority;
  isOverdue?: boolean;
  schedule?: TaskListSchedulePresentation | null;
  owner?: TaskListPersonPresentation | null;
  collaborators?: readonly TaskListPersonPresentation[];
  project?: TaskListReferencePresentation | null;
  eventLine?: TaskListReferencePresentation | null;
  canReadDetail?: boolean;
  canToggleCompletion?: boolean;
  completionPending?: boolean;
}

export interface TaskListGroupPresentation {
  id: string;
  label: string;
  hint?: string;
  tasks: readonly TaskListCardPresentation[];
}

export type TaskBatchActionKey = 'complete' | 'date' | 'project' | 'owner' | 'delete';
