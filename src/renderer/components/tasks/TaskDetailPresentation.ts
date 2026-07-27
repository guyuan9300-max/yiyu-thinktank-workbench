import { getTaskDisplayTime } from '../../../shared/taskTime';
import type { Task, TaskAttachment } from '../../../shared/types';

export type TaskDetailTab = 'overview' | 'attachments';

export type TaskDetailPermissions = {
  readDetail: boolean;
  edit: boolean;
};

export type TaskDetailReference = {
  id: string;
  label: string;
};

export type TaskDetailRecord = {
  id: string;
  title: string;
  detail?: string | null;
  actorName?: string | null;
  createdAt?: string | null;
};

export type TaskDetailPerson = {
  id: string | null;
  name: string;
};

export type TaskDetailProgressItem = {
  key: 'recentProgress' | 'currentBlocker' | 'nextAction' | 'recentDecision' | 'note';
  label: string;
  value: string;
};

export type TaskDetailPresentation = {
  id: string;
  title: string;
  description: string;
  time: {
    label: '计划时间' | '截止时间';
    dateLabel: string;
    timeLabel: string;
  } | null;
  owner: TaskDetailPerson | null;
  collaborators: TaskDetailPerson[];
  project: TaskDetailReference | null;
  businessContext: { id: string | null; label: string } | null;
  eventLine: TaskDetailReference | null;
  priority: Task['priority'];
  priorityLabel: string;
  progress: TaskDetailProgressItem[];
  records: TaskDetailRecord[];
  attachments: TaskAttachment[];
};

function text(value?: string | null) {
  return (value || '').trim();
}

function person(idValue?: string | null, nameValue?: string | null): TaskDetailPerson | null {
  const id = text(idValue);
  const name = text(nameValue);
  if (!id && !name) return null;
  return { id: id || null, name: name || '未命名成员' };
}

function priorityLabel(priority: Task['priority']) {
  if (priority === 'high') return '高优先级';
  if (priority === 'low') return '低优先级';
  return '普通优先级';
}

function progressItems(task: Task): TaskDetailProgressItem[] {
  const candidates: TaskDetailProgressItem[] = [
    { key: 'recentProgress', label: '关联项目最新进展', value: text(task.projectContext?.recentProgress) },
    { key: 'currentBlocker', label: '当前阻碍', value: text(task.currentBlocker || task.projectContext?.currentBlocker) },
    { key: 'nextAction', label: '下一步', value: text(task.nextAction || task.projectContext?.nextAction) },
    { key: 'recentDecision', label: task.projectContext ? '关联项目近期线索' : '近期决定', value: text(task.recentDecision) },
    { key: 'note', label: '工作记录', value: text(task.note) },
  ];
  const seen = new Set<string>();
  return candidates.filter((item) => {
    if (!item.value || seen.has(item.value)) return false;
    seen.add(item.value);
    return true;
  });
}

function normalizedRecord(record: TaskDetailRecord): TaskDetailRecord | null {
  const id = text(record.id);
  const title = text(record.title);
  if (!id || !title) return null;
  return {
    id,
    title,
    detail: text(record.detail) || null,
    actorName: text(record.actorName) || null,
    createdAt: text(record.createdAt) || null,
  };
}

function normalizedReference(reference: TaskDetailReference | null): TaskDetailReference | null {
  const id = text(reference?.id);
  const label = text(reference?.label);
  if (!id || !label) return null;
  return { id, label };
}

export function buildTaskDetailPresentation(
  task: Task,
  project: TaskDetailReference | null,
  eventLine: TaskDetailReference | null,
  records: readonly TaskDetailRecord[] = [],
): TaskDetailPresentation {
  const displayTime = getTaskDisplayTime(task);
  const ownerId = text(task.ownerId);
  const collaborators = task.collaborators
    .filter((collaborator) => !collaborator.isOwner && (!ownerId || text(collaborator.userId) !== ownerId))
    .map((collaborator) => person(collaborator.userId, collaborator.fullName || collaborator.email))
    .filter((collaborator): collaborator is TaskDetailPerson => collaborator !== null);

  const businessContextId = text(task.projectContext?.clientId || task.clientId);
  const businessContextName = text(task.projectContext?.clientName || task.clientName);

  return {
    id: task.id,
    title: text(task.title) || '未命名任务',
    description: text(task.desc),
    time: displayTime
      ? {
        label: displayTime.kind === 'scheduled' ? '计划时间' : '截止时间',
        dateLabel: displayTime.dateLabel,
        timeLabel: displayTime.timeLabel,
      }
      : null,
    owner: person(task.ownerId, task.ownerName),
    collaborators,
    project: normalizedReference(project),
    businessContext: businessContextName ? { id: businessContextId || null, label: businessContextName } : null,
    eventLine: normalizedReference(eventLine),
    priority: task.priority,
    priorityLabel: priorityLabel(task.priority),
    progress: progressItems(task),
    records: records.map(normalizedRecord).filter((record): record is TaskDetailRecord => record !== null),
    attachments: task.attachments,
  };
}
