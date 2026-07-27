import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { Check, ChevronDown, CheckSquare, Search, X } from 'lucide-react';

import {
  TASK_LIST_STATUS_PRESENTATION,
  type TaskListProjectOption,
  type TaskListStatusCounts,
  type TaskListStatusFilter,
} from './TaskListPresentation';

export interface TaskListToolbarProps {
  statusFilter: TaskListStatusFilter;
  statusCounts?: TaskListStatusCounts;
  onStatusFilterChange: (status: TaskListStatusFilter) => void;
  projects: readonly TaskListProjectOption[];
  /** An empty selection represents all projects. */
  selectedProjectIds: readonly string[];
  onSelectedProjectIdsChange: (projectIds: string[]) => void;
  hideCompleted: boolean;
  onHideCompletedChange: (hidden: boolean) => void;
  hideCompletedDisabled?: boolean;
  searchValue: string;
  onSearchValueChange: (value: string) => void;
  searchPlaceholder?: string;
  multiSelectMode: boolean;
  onMultiSelectModeChange: (active: boolean) => void;
  disabled?: boolean;
  className?: string;
}

function joinClassNames(...values: Array<string | false | null | undefined>) {
  return values.filter(Boolean).join(' ');
}

export interface TaskProjectFilterProps {
  projects: readonly TaskListProjectOption[];
  selectedProjectIds: readonly string[];
  onChange: (projectIds: string[]) => void;
  disabled?: boolean;
}

export function TaskProjectFilter({ projects, selectedProjectIds, onChange, disabled }: TaskProjectFilterProps) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelId = useId();
  const selectedIdSet = useMemo(() => new Set(selectedProjectIds), [selectedProjectIds]);
  const selectedOptions = useMemo(
    () => projects.filter((project) => selectedIdSet.has(project.id)),
    [projects, selectedIdSet],
  );

  const selectionLabel = selectedProjectIds.length === 0
    ? '全部项目'
    : selectedOptions.length === 1
      ? selectedOptions[0].label
      : `已选 ${selectedProjectIds.length} 个项目`;

  useEffect(() => {
    if (!open) return;
    const closeOnOutsidePointer = (event: PointerEvent) => {
      if (event.target instanceof Node && !rootRef.current?.contains(event.target)) {
        setOpen(false);
      }
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      setOpen(false);
      triggerRef.current?.focus();
    };
    document.addEventListener('pointerdown', closeOnOutsidePointer);
    document.addEventListener('keydown', closeOnEscape);
    return () => {
      document.removeEventListener('pointerdown', closeOnOutsidePointer);
      document.removeEventListener('keydown', closeOnEscape);
    };
  }, [open]);

  useEffect(() => {
    if (disabled) setOpen(false);
  }, [disabled]);

  const toggleProject = (projectId: string, checked: boolean) => {
    if (checked) {
      onChange(Array.from(new Set([...selectedProjectIds, projectId])));
      return;
    }
    onChange(selectedProjectIds.filter((id) => id !== projectId));
  };

  return (
    <div ref={rootRef} className="relative">
      <button
        ref={triggerRef}
        type="button"
        disabled={disabled}
        aria-expanded={open}
        aria-controls={panelId}
        aria-haspopup="dialog"
        onClick={() => setOpen((current) => !current)}
        className="inline-flex h-10 max-w-[240px] items-center gap-2 rounded-xl border border-gray-200 bg-white px-3 text-[12.5px] font-medium text-gray-700 transition-colors hover:border-gray-300 hover:bg-[#FCFCFA] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/45 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50"
      >
        <span className="shrink-0 text-[10px] font-medium uppercase tracking-[0.14em] text-gray-400">项目</span>
        <span className="truncate">{selectionLabel}</span>
        <ChevronDown
          size={14}
          aria-hidden="true"
          className={joinClassNames('shrink-0 text-gray-400 transition-transform', open && 'rotate-180')}
        />
      </button>

      {open && (
        <div
          id={panelId}
          role="dialog"
          aria-label="筛选项目"
          className="absolute right-0 z-50 mt-2 w-[min(320px,calc(100vw-2.5rem))] overflow-hidden rounded-xl border border-gray-200 bg-white shadow-[0_14px_36px_rgba(15,23,42,0.10)]"
        >
          <div className="border-b border-gray-100 px-3.5 py-3">
            <p className="text-[12px] font-semibold text-gray-800">选择项目</p>
            <p className="mt-0.5 text-[11px] leading-5 text-gray-400">可单选或多选，任务列表和日历将共用此范围。</p>
          </div>
          <fieldset className="max-h-72 overflow-y-auto p-2 workspace-thin-scroll">
            <legend className="sr-only">项目范围</legend>
            <label className="flex min-h-10 cursor-pointer items-center gap-3 rounded-lg px-2.5 py-2 text-[12.5px] text-gray-700 hover:bg-gray-50">
              <input
                type="checkbox"
                checked={selectedProjectIds.length === 0}
                onChange={() => onChange([])}
                className="h-4 w-4 rounded border-gray-300 accent-[#5B7BFE] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/40"
              />
              <span className="flex-1 font-medium">全部项目</span>
              {selectedProjectIds.length === 0 && <Check size={14} aria-hidden="true" className="text-[#5B7BFE]" />}
            </label>
            <div className="my-1 h-px bg-gray-100" />
            {projects.length > 0 ? projects.map((project) => {
              const checked = selectedIdSet.has(project.id);
              return (
                <label
                  key={project.id}
                  className={joinClassNames(
                    'flex min-h-10 items-center gap-3 rounded-lg px-2.5 py-2 text-[12.5px] transition-colors',
                    project.disabled ? 'cursor-not-allowed text-gray-300' : 'cursor-pointer text-gray-700 hover:bg-gray-50',
                    checked && !project.disabled && 'bg-[#F5F7FF]',
                  )}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    disabled={project.disabled}
                    onChange={(event) => toggleProject(project.id, event.target.checked)}
                    className="h-4 w-4 rounded border-gray-300 accent-[#5B7BFE] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/40 disabled:opacity-40"
                  />
                  <span className="min-w-0 flex-1 truncate font-medium">{project.label}</span>
                  {typeof project.count === 'number' && (
                    <span className="shrink-0 text-[10.5px] tabular-nums text-gray-400">{project.count}</span>
                  )}
                </label>
              );
            }) : (
              <p className="px-3 py-6 text-center text-[12px] text-gray-400">当前工作空间暂无可筛选项目</p>
            )}
          </fieldset>
          {selectedProjectIds.length > 0 && (
            <div className="flex justify-end border-t border-gray-100 px-3 py-2">
              <button
                type="button"
                onClick={() => onChange([])}
                className="rounded-lg px-2.5 py-1.5 text-[11.5px] font-medium text-gray-500 transition-colors hover:bg-gray-50 hover:text-gray-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/40"
              >
                清除项目筛选
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function TaskListToolbar({
  statusFilter,
  statusCounts,
  onStatusFilterChange,
  projects,
  selectedProjectIds,
  onSelectedProjectIdsChange,
  hideCompleted,
  onHideCompletedChange,
  hideCompletedDisabled = false,
  searchValue,
  onSearchValueChange,
  searchPlaceholder = '搜索任务…',
  multiSelectMode,
  onMultiSelectModeChange,
  disabled = false,
  className,
}: TaskListToolbarProps) {
  const searchInputId = useId();

  return (
    <section
      aria-label="任务列表筛选"
      className={joinClassNames(
        'rounded-2xl border border-gray-200/80 bg-[#FCFCFA] p-3 lg:p-3.5',
        className,
      )}
    >
      <div className="flex flex-col gap-3 xl:flex-row xl:items-center xl:justify-between">
        <div className="min-w-0 overflow-x-auto scrollbar-hide">
          <div role="group" aria-label="按任务状态筛选" className="inline-flex min-w-max items-center gap-1 rounded-xl bg-gray-100/80 p-1">
            {TASK_LIST_STATUS_PRESENTATION.map((option) => {
              const active = statusFilter === option.value;
              const count = statusCounts?.[option.value];
              return (
                <button
                  key={option.value}
                  type="button"
                  disabled={disabled}
                  aria-pressed={active}
                  onClick={() => onStatusFilterChange(option.value)}
                  className={joinClassNames(
                    'inline-flex h-8 items-center gap-1.5 rounded-lg px-3 text-[12px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/45 focus-visible:ring-offset-1 disabled:cursor-not-allowed disabled:opacity-50',
                    active
                      ? 'bg-white text-[#3652C9] ring-1 ring-inset ring-[#D9E1FF]'
                      : 'text-gray-500 hover:bg-white/70 hover:text-gray-800',
                  )}
                >
                  <span>{option.label}</span>
                  {typeof count === 'number' && (
                    <span className={joinClassNames('text-[10px] tabular-nums', active ? 'text-[#5B7BFE]' : 'text-gray-400')}>
                      {count}
                    </span>
                  )}
                </button>
              );
            })}
          </div>
        </div>

        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <label htmlFor={searchInputId} className="sr-only">搜索任务</label>
          <div className="flex h-10 min-w-[180px] flex-1 items-center gap-2 rounded-xl border border-gray-200 bg-white px-3 sm:max-w-[260px]">
            <Search size={14} aria-hidden="true" className="shrink-0 text-gray-400" />
            <input
              id={searchInputId}
              type="search"
              value={searchValue}
              disabled={disabled}
              onChange={(event) => onSearchValueChange(event.target.value)}
              placeholder={searchPlaceholder}
              className="min-w-0 flex-1 bg-transparent text-[12.5px] text-gray-800 outline-none placeholder:text-gray-400 disabled:cursor-not-allowed"
            />
            {searchValue && !disabled && (
              <button
                type="button"
                aria-label="清除搜索"
                onClick={() => onSearchValueChange('')}
                className="-mr-1 inline-flex h-7 w-7 items-center justify-center rounded-lg text-gray-400 transition-colors hover:bg-gray-50 hover:text-gray-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/40"
              >
                <X size={13} aria-hidden="true" />
              </button>
            )}
          </div>

          <TaskProjectFilter
            projects={projects}
            selectedProjectIds={selectedProjectIds}
            onChange={onSelectedProjectIdsChange}
            disabled={disabled}
          />

          <button
            type="button"
            role="switch"
            aria-checked={hideCompleted}
            disabled={disabled || hideCompletedDisabled}
            onClick={() => onHideCompletedChange(!hideCompleted)}
            className="inline-flex h-10 items-center gap-2 rounded-xl border border-gray-200 bg-white px-3 text-[12px] font-medium text-gray-600 transition-colors hover:border-gray-300 hover:bg-[#FCFCFA] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/45 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-45"
          >
            <span
              aria-hidden="true"
              className={joinClassNames(
                'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full transition-colors',
                hideCompleted ? 'bg-[#5B7BFE]' : 'bg-gray-300',
              )}
            >
              <span
                className={joinClassNames(
                  'h-3.5 w-3.5 rounded-full bg-white transition-transform',
                  hideCompleted ? 'translate-x-[18px]' : 'translate-x-[3px]',
                )}
              />
            </span>
            <span className="whitespace-nowrap">隐藏已完成</span>
          </button>

          <button
            type="button"
            disabled={disabled}
            aria-pressed={multiSelectMode}
            onClick={() => onMultiSelectModeChange(!multiSelectMode)}
            className={joinClassNames(
              'inline-flex h-10 items-center gap-2 rounded-xl border px-3 text-[12px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/45 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50',
              multiSelectMode
                ? 'border-[#C9D5FF] bg-[#F5F7FF] text-[#3652C9]'
                : 'border-gray-200 bg-white text-gray-600 hover:border-gray-300 hover:bg-[#FCFCFA]',
            )}
          >
            <CheckSquare size={14} aria-hidden="true" />
            <span className="whitespace-nowrap">{multiSelectMode ? '退出多选' : '多选'}</span>
          </button>
        </div>
      </div>
    </section>
  );
}
