import React, { useId, useMemo } from 'react';
import {
  Briefcase,
  Calendar,
  CheckCircle2,
  ChevronDown,
  Circle,
  Flag,
  GitMerge,
  Loader2,
  User,
  Users,
} from 'lucide-react';

import type {
  TaskListCardPresentation,
  TaskListGroupPresentation,
} from './TaskListPresentation';

function joinClassNames(...values: Array<string | false | null | undefined>) {
  return values.filter(Boolean).join(' ');
}

const PRIORITY_PRESENTATION = {
  high: {
    label: '高优先级',
    card: 'bg-rose-50/70',
    badge: 'border-rose-200/80 bg-white/70 text-rose-700',
  },
  normal: {
    label: '普通优先级',
    card: 'bg-white',
    badge: 'border-blue-100 bg-blue-50/70 text-blue-700',
  },
  low: {
    label: '低优先级',
    card: 'bg-gray-50/90',
    badge: 'border-gray-200 bg-white/70 text-gray-500',
  },
} as const;

export interface TaskListCardProps {
  task: TaskListCardPresentation;
  multiSelectMode?: boolean;
  selected?: boolean;
  onSelectedChange?: (taskId: string, selected: boolean) => void;
  onToggleCompleted?: (taskId: string, completed: boolean) => void | Promise<void>;
  onOpenTask?: (taskId: string) => void;
  onOpenEventLine?: (eventLineId: string) => void;
  className?: string;
}

export function TaskListCard({
  task,
  multiSelectMode = false,
  selected = false,
  onSelectedChange,
  onToggleCompleted,
  onOpenTask,
  onOpenEventLine,
  className,
}: TaskListCardProps) {
  const titleId = useId();
  const priority = PRIORITY_PRESENTATION[task.priority];
  const canToggleCompletion = task.canToggleCompletion !== false && Boolean(onToggleCompleted);
  const collaborators = task.collaborators ?? [];
  const collaboratorLabel = collaborators.length > 0
    ? collaborators.length <= 2
      ? collaborators.map((person) => person.label).join('、')
      : `${collaborators[0].label}等 ${collaborators.length} 人`
    : '';

  return (
    <article
      aria-labelledby={titleId}
      className={joinClassNames(
        'relative rounded-xl border px-3.5 py-3.5 transition-colors sm:px-4',
        task.completed ? 'border-gray-200 bg-[#FAFAF8]' : priority.card,
        task.isOverdue && !task.completed ? 'border-rose-300' : 'border-gray-200/90',
        selected && 'border-[#AFC0FF] bg-[#F5F7FF]',
        !task.completed && !selected && 'hover:border-gray-300',
        className,
      )}
    >
      <div className="flex items-start gap-2.5 sm:gap-3">
        {multiSelectMode && (
          <label className="-ml-1 inline-flex h-9 w-8 shrink-0 cursor-pointer items-center justify-center rounded-lg hover:bg-white/70">
            <span className="sr-only">{selected ? `取消选择任务「${task.title}」` : `选择任务「${task.title}」`}</span>
            <input
              type="checkbox"
              checked={selected}
              onChange={(event) => onSelectedChange?.(task.id, event.target.checked)}
              className="h-4 w-4 rounded border-gray-300 accent-[#5B7BFE] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/45 focus-visible:ring-offset-1"
            />
          </label>
        )}

        <button
          type="button"
          disabled={!canToggleCompletion || task.completionPending}
          aria-label={task.completed ? `将任务「${task.title}」标记为进行中` : `将任务「${task.title}」标记为已完成`}
          title={!canToggleCompletion ? '当前身份不能更新这条任务' : task.completionPending ? '正在更新任务状态' : undefined}
          onClick={() => onToggleCompleted?.(task.id, !task.completed)}
          className={joinClassNames(
            'inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/45 focus-visible:ring-offset-2',
            task.completed
              ? 'text-[#5B7BFE] hover:bg-blue-50'
              : task.isOverdue
                ? 'text-rose-500 hover:bg-rose-100/70'
                : 'text-gray-300 hover:bg-white/80 hover:text-[#5B7BFE]',
            (!canToggleCompletion || task.completionPending) && 'cursor-not-allowed opacity-50',
          )}
        >
          {task.completionPending
            ? <Loader2 size={20} aria-hidden="true" className="animate-spin" />
            : task.completed
              ? <CheckCircle2 size={21} aria-hidden="true" />
              : <Circle size={21} aria-hidden="true" />}
        </button>

        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
            {onOpenTask && task.canReadDetail ? (
              <button
                id={titleId}
                type="button"
                onClick={() => onOpenTask(task.id)}
                className={joinClassNames(
                  'min-w-0 text-left text-[14px] font-semibold leading-6 text-gray-900 underline-offset-4 hover:underline focus-visible:rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/40',
                  task.completed && 'text-gray-500 line-through decoration-gray-300',
                )}
              >
                {task.title}
              </button>
            ) : (
              <h3
                id={titleId}
                className={joinClassNames(
                  'min-w-0 text-[14px] font-semibold leading-6 text-gray-900',
                  task.completed && 'text-gray-500 line-through decoration-gray-300',
                )}
              >
                {task.title}
              </h3>
            )}

            <span className={joinClassNames(
              'inline-flex w-fit shrink-0 items-center gap-1 rounded-md border px-1.5 py-0.5 text-[10.5px] font-medium',
              priority.badge,
            )}>
              <Flag size={10} aria-hidden="true" />
              {priority.label}
            </span>
          </div>

          <div className="mt-2.5 flex flex-wrap items-center gap-x-3 gap-y-2 text-[11.5px] leading-5 text-gray-500">
            {task.schedule && (
              <span className={joinClassNames('inline-flex items-center gap-1.5', task.isOverdue && !task.completed && 'font-medium text-rose-700')}>
                <Calendar size={13} aria-hidden="true" />
                <time dateTime={task.schedule.dateTime} aria-label={task.schedule.ariaLabel}>
                  {task.isOverdue && !task.completed ? '逾期 · ' : ''}{task.schedule.label}
                </time>
              </span>
            )}

            {task.owner && (
              <span className="inline-flex min-w-0 items-center gap-1.5">
                <User size={13} aria-hidden="true" />
                <span className="max-w-[150px] truncate">负责人 · {task.owner.label}</span>
              </span>
            )}

            {collaboratorLabel && (
              <span className="inline-flex min-w-0 items-center gap-1.5">
                <Users size={13} aria-hidden="true" />
                <span className="max-w-[190px] truncate">协作 · {collaboratorLabel}</span>
              </span>
            )}

            {task.project && (
              <span className="inline-flex min-w-0 items-center gap-1.5 text-gray-600">
                <Briefcase size={13} aria-hidden="true" />
                <span className="max-w-[180px] truncate">项目 · {task.project.label}</span>
              </span>
            )}

            {task.eventLine && (onOpenEventLine ? (
              <button
                type="button"
                onClick={() => onOpenEventLine(task.eventLine!.id)}
                className="inline-flex min-w-0 items-center gap-1.5 rounded text-gray-600 underline-offset-4 hover:text-gray-900 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/40"
              >
                <GitMerge size={13} aria-hidden="true" />
                <span className="max-w-[190px] truncate">事件线 · {task.eventLine.label}</span>
              </button>
            ) : (
              <span className="inline-flex min-w-0 items-center gap-1.5 text-gray-600">
                <GitMerge size={13} aria-hidden="true" />
                <span className="max-w-[190px] truncate">事件线 · {task.eventLine.label}</span>
              </span>
            ))}
          </div>
        </div>
      </div>
    </article>
  );
}

export interface TaskListGroupProps {
  group: TaskListGroupPresentation;
  collapsed?: boolean;
  onCollapsedChange?: (groupId: string, collapsed: boolean) => void;
  multiSelectMode?: boolean;
  selectedTaskIds?: readonly string[];
  onTaskSelectedChange?: (taskId: string, selected: boolean) => void;
  onToggleTaskCompleted?: (taskId: string, completed: boolean) => void | Promise<void>;
  onOpenTask?: (taskId: string) => void;
  onOpenEventLine?: (eventLineId: string) => void;
  emptyMessage?: string;
  className?: string;
}

export function TaskListGroup({
  group,
  collapsed = false,
  onCollapsedChange,
  multiSelectMode = false,
  selectedTaskIds = [],
  onTaskSelectedChange,
  onToggleTaskCompleted,
  onOpenTask,
  onOpenEventLine,
  emptyMessage = '当前分组暂无任务',
  className,
}: TaskListGroupProps) {
  const headingId = useId();
  const listId = useId();
  const selectedIdSet = useMemo(() => new Set(selectedTaskIds), [selectedTaskIds]);
  const canCollapse = Boolean(onCollapsedChange);

  return (
    <section aria-labelledby={headingId} className={joinClassNames('space-y-2.5', className)}>
      <div className="flex min-h-9 items-center gap-3">
        {canCollapse ? (
          <h2 id={headingId} className="min-w-0">
            <button
              type="button"
              aria-expanded={!collapsed}
              aria-controls={listId}
              onClick={() => onCollapsedChange?.(group.id, !collapsed)}
              className="group/header flex min-w-0 items-center gap-2 rounded-lg py-1 pr-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/40"
            >
              <ChevronDown
                size={14}
                aria-hidden="true"
                className={joinClassNames('shrink-0 text-gray-400 transition-transform', collapsed && '-rotate-90')}
              />
              <span className="text-[13px] font-semibold tracking-[0.01em] text-gray-800">
                {group.label}
              </span>
              <span className="rounded-md bg-gray-100 px-1.5 py-0.5 text-[10px] font-medium tabular-nums text-gray-500">
                {group.tasks.length}
              </span>
            </button>
          </h2>
        ) : (
          <div className="flex min-w-0 items-center gap-2">
            <h2 id={headingId} className="text-[13px] font-semibold tracking-[0.01em] text-gray-800">
              {group.label}
            </h2>
            <span className="rounded-md bg-gray-100 px-1.5 py-0.5 text-[10px] font-medium tabular-nums text-gray-500">
              {group.tasks.length}
            </span>
          </div>
        )}
        {group.hint && <p className="hidden min-w-0 truncate text-[11px] text-gray-400 md:block">{group.hint}</p>}
        <span aria-hidden="true" className="h-px min-w-6 flex-1 bg-gray-200/80" />
      </div>

      {!collapsed && (
        <div id={listId}>
          {group.tasks.length > 0 ? (
            <ul role="list" className="space-y-2.5">
              {group.tasks.map((task) => (
                <li key={task.id}>
                  <TaskListCard
                    task={task}
                    multiSelectMode={multiSelectMode}
                    selected={selectedIdSet.has(task.id)}
                    onSelectedChange={onTaskSelectedChange}
                    onToggleCompleted={onToggleTaskCompleted}
                    onOpenTask={onOpenTask}
                    onOpenEventLine={onOpenEventLine}
                  />
                </li>
              ))}
            </ul>
          ) : (
            <div className="rounded-xl border border-dashed border-gray-200 bg-[#FCFCFA] px-4 py-7 text-center text-[12px] text-gray-400">
              {emptyMessage}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
