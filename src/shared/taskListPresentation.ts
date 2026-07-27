import {
  addTaskDays,
  getTaskDisplayTime,
  getTaskExecutionDate,
  isTaskOverdue,
  startOfTaskDay,
  startOfTaskWeek,
} from './taskTime.js';
import type { Task, TaskCollaborator } from './types.js';
import type { TaskDisplayTime } from './taskTime.js';

export type TaskListStatusFilter = 'all' | 'active' | 'overdue' | 'completed';
export type TaskListPresentationStatus = Exclude<TaskListStatusFilter, 'all'>;
export type TaskListTimeGroupKey = 'earlier' | 'thisWeek' | 'later' | 'undated';

export const TASK_PROJECT_FILTER_UNLINKED = '__task_project_unlinked__';
export const TASK_PROJECT_FILTER_UNMATCHED = '__task_project_unmatched__';

export type TaskListTimeGroup = {
  key: TaskListTimeGroupKey;
  label: string;
  tasks: Task[];
};

export type TaskListCardPerson = {
  id: string | null;
  name: string;
};

export type TaskListCardReference = {
  id: string | null;
  name: string;
};

export type TaskListAvailableProject = {
  id: string;
  name: string;
};

export type TaskListAvailableEventLine = {
  id: string;
  name: string;
  status?: string | null;
  isAvailable?: boolean | null;
};

export type TaskListPresentationTask = Task & {
  viewerCapabilities?: readonly string[] | null;
};

export type TaskListCardModel = {
  id: string;
  title: string;
  time: TaskDisplayTime | null;
  owner: TaskListCardPerson | null;
  collaborators: TaskListCardPerson[];
  project: TaskListCardReference | null;
  eventLine: TaskListCardReference | null;
  priority: Task['priority'];
  completion: 'open' | 'completed';
  isOverdue: boolean;
  canReadDetail: boolean;
  attachmentCount: number;
};

type TaskStatusFilterOptions = {
  status: TaskListStatusFilter;
  hideCompleted?: boolean;
  now?: Date;
};

const TASK_LIST_TIME_GROUPS: ReadonlyArray<Pick<TaskListTimeGroup, 'key' | 'label'>> = [
  { key: 'earlier', label: '更早' },
  { key: 'thisWeek', label: '本周' },
  { key: 'later', label: '之后' },
  { key: 'undated', label: '无日期' },
];

function normalizedId(value?: string | null) {
  return (value || '').trim();
}

export function getTaskListPresentationStatus(
  task: Task,
  now = new Date(),
): TaskListPresentationStatus | null {
  if (task.status === 'inbox' || task.status === 'rejected') return null;
  if (task.status === 'done') return 'completed';
  if (isTaskOverdue(task, now)) return 'overdue';
  return 'active';
}

export function filterTasksForStatus(
  tasks: readonly Task[],
  options: TaskStatusFilterOptions,
): Task[] {
  const now = options.now ?? new Date();
  const visibleTasks = tasks.filter((task) => getTaskListPresentationStatus(task, now) !== null);

  if (options.status === 'all') {
    if (!options.hideCompleted) return visibleTasks;
    return visibleTasks.filter((task) => getTaskListPresentationStatus(task, now) !== 'completed');
  }

  return visibleTasks.filter((task) => getTaskListPresentationStatus(task, now) === options.status);
}

export function groupTasksByTime(tasks: readonly Task[], now = new Date()): TaskListTimeGroup[] {
  const grouped = new Map<TaskListTimeGroupKey, Task[]>(
    TASK_LIST_TIME_GROUPS.map(({ key }) => [key, []]),
  );
  const weekStart = startOfTaskWeek(now).getTime();
  const nextWeekStart = addTaskDays(startOfTaskWeek(now), 7).getTime();

  for (const task of tasks) {
    const executionDate = getTaskExecutionDate(task);
    let key: TaskListTimeGroupKey = 'undated';
    if (executionDate) {
      const executionDay = startOfTaskDay(executionDate).getTime();
      if (executionDay < weekStart) key = 'earlier';
      else if (executionDay < nextWeekStart) key = 'thisWeek';
      else key = 'later';
    }
    grouped.get(key)?.push(task);
  }

  return TASK_LIST_TIME_GROUPS.map(({ key, label }) => ({
    key,
    label,
    tasks: grouped.get(key) || [],
  }));
}

export function filterTasksByProjectSelection(
  tasks: readonly Task[],
  selectedProjectIds: readonly string[],
  availableProjectIds: readonly string[] = [],
): Task[] {
  const selected = new Set(selectedProjectIds.map(normalizedId).filter(Boolean));
  if (selected.size === 0) return [...tasks];

  const available = new Set(availableProjectIds.map(normalizedId).filter(Boolean));
  return tasks.filter((task) => {
    const projectId = normalizedId(task.projectContext?.clientId || task.clientId);
    if (!projectId) return selected.has(TASK_PROJECT_FILTER_UNLINKED);
    if (selected.has(projectId)) return true;
    return !available.has(projectId) && selected.has(TASK_PROJECT_FILTER_UNMATCHED);
  });
}

export function normalizeTaskListPriority(priority: unknown): Task['priority'] {
  if (priority === 'high' || priority === 'low') return priority;
  return 'normal';
}

function cardPerson(idValue?: string | null, nameValue?: string | null): TaskListCardPerson | null {
  const id = normalizedId(idValue);
  const name = (nameValue || '').trim();
  if (!id && !name) return null;
  return { id: id || null, name: name || '未命名成员' };
}

function cardCollaborator(collaborator: TaskCollaborator): TaskListCardPerson | null {
  const id = normalizedId(collaborator.userId);
  const name = (collaborator.fullName || collaborator.email || '').trim();
  if (!id && !name) return null;
  return { id: id || null, name: name || '未命名成员' };
}

function cardReference(
  idValue: string | null | undefined,
  nameValue: string | null | undefined,
  fallbackName: string,
): TaskListCardReference | null {
  const id = normalizedId(idValue);
  const name = (nameValue || '').trim();
  if (!id && !name) return null;
  return { id: id || null, name: name || fallbackName };
}

function availableEventLineReference(
  eventLineIdValue: string | null | undefined,
  availableEventLines: readonly TaskListAvailableEventLine[] | undefined,
): TaskListCardReference | null {
  const eventLineId = normalizedId(eventLineIdValue);
  if (!eventLineId || !availableEventLines) return null;

  const match = availableEventLines.find((item) => normalizedId(item.id) === eventLineId);
  if (!match || match.isAvailable === false || (match.status || '').trim().toLowerCase() === 'archived') {
    return null;
  }

  const name = match.name.trim();
  if (!name) return null;
  return { id: eventLineId, name };
}

export function buildTaskListCardModel(
  task: TaskListPresentationTask,
  now = new Date(),
  availableProjects?: readonly TaskListAvailableProject[],
  availableEventLines?: readonly TaskListAvailableEventLine[],
): TaskListCardModel {
  const ownerId = normalizedId(task.ownerId);
  const collaborators = task.collaborators
    .filter((collaborator) => (
      !collaborator.isOwner
      && (!ownerId || normalizedId(collaborator.userId) !== ownerId)
    ))
    .map(cardCollaborator)
    .filter((collaborator): collaborator is TaskListCardPerson => collaborator !== null);

  const projectId = normalizedId(task.projectContext?.clientId || task.clientId);
  const project = availableProjects
    ? (() => {
      if (!projectId) return null;
      const availableProject = availableProjects.find((item) => normalizedId(item.id) === projectId);
      return {
        id: projectId,
        name: (availableProject?.name || '').trim() || '历史／未匹配项目',
      };
    })()
    : cardReference(
      task.projectContext?.clientId || task.clientId,
      task.projectContext?.clientName || task.clientName,
      '历史项目',
    );
  const canReadDetail = Array.isArray(task.viewerCapabilities)
    && task.viewerCapabilities.includes('readDetail');

  return {
    id: task.id,
    title: task.title.trim() || '未命名任务',
    time: getTaskDisplayTime(task),
    owner: cardPerson(task.ownerId, task.ownerName),
    collaborators,
    project,
    eventLine: availableEventLineReference(task.eventLineId, availableEventLines),
    priority: normalizeTaskListPriority(task.priority),
    completion: task.status === 'done' ? 'completed' : 'open',
    isOverdue: isTaskOverdue(task, now),
    canReadDetail,
    attachmentCount: canReadDetail && Array.isArray(task.attachments) ? task.attachments.length : 0,
  };
}
