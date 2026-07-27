import React, { useEffect } from 'react';
import { Calendar, CheckCircle2, Folder, Trash2, User, X } from 'lucide-react';

import type { TaskBatchActionKey } from './TaskListPresentation';

export interface TaskBatchBarProps {
  selectedCount: number;
  visibleCount: number;
  allVisibleSelected: boolean;
  onAllVisibleSelectedChange: (selected: boolean) => void;
  onExitMultiSelect: () => void;
  onComplete?: () => void | Promise<void>;
  onChangeDate?: () => void;
  onChangeProject?: () => void;
  onChangeOwner?: () => void;
  onDelete?: () => void | Promise<void>;
  disabledActions?: Partial<Record<TaskBatchActionKey, boolean>>;
  busy?: boolean;
  busyLabel?: string;
  className?: string;
}

function joinClassNames(...values: Array<string | false | null | undefined>) {
  return values.filter(Boolean).join(' ');
}

interface BatchActionButtonProps {
  label: string;
  onClick?: () => void | Promise<void>;
  disabled: boolean;
  danger?: boolean;
  children: React.ReactNode;
}

function BatchActionButton({ label, onClick, disabled, danger = false, children }: BatchActionButtonProps) {
  if (!onClick) return null;
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={() => void onClick()}
      className={joinClassNames(
        'inline-flex h-9 items-center gap-1.5 rounded-lg border px-2.5 text-[11.5px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/45 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-40',
        danger
          ? 'border-rose-200 bg-white text-rose-700 hover:bg-rose-50'
          : 'border-gray-200 bg-white text-gray-600 hover:border-gray-300 hover:bg-[#FCFCFA] hover:text-gray-900',
      )}
    >
      {children}
      <span>{label}</span>
    </button>
  );
}

export function TaskBatchBar({
  selectedCount,
  visibleCount,
  allVisibleSelected,
  onAllVisibleSelectedChange,
  onExitMultiSelect,
  onComplete,
  onChangeDate,
  onChangeProject,
  onChangeOwner,
  onDelete,
  disabledActions,
  busy = false,
  busyLabel = '正在处理所选任务…',
  className,
}: TaskBatchBarProps) {
  const hasSelection = selectedCount > 0;

  useEffect(() => {
    const exitOnEscape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || busy) return;
      event.preventDefault();
      onExitMultiSelect();
    };
    document.addEventListener('keydown', exitOnEscape);
    return () => document.removeEventListener('keydown', exitOnEscape);
  }, [busy, onExitMultiSelect]);

  const actionDisabled = (key: TaskBatchActionKey) => busy || !hasSelection || Boolean(disabledActions?.[key]);

  return (
    <aside
      aria-label="任务批量操作"
      className={joinClassNames(
        'sticky bottom-3 z-30 rounded-2xl border border-gray-200 bg-[#FCFCFA]/95 px-3 py-2.5 shadow-[0_10px_30px_rgba(15,23,42,0.08)] backdrop-blur-sm sm:px-4',
        className,
      )}
    >
      <div className="flex flex-wrap items-center gap-2.5">
        <label className="inline-flex h-9 cursor-pointer items-center gap-2 rounded-lg px-1.5 text-[12px] font-medium text-gray-700 hover:bg-white">
          <input
            type="checkbox"
            checked={allVisibleSelected}
            disabled={visibleCount === 0 || busy}
            onChange={(event) => onAllVisibleSelectedChange(event.target.checked)}
            className="h-4 w-4 rounded border-gray-300 accent-[#5B7BFE] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/45 disabled:opacity-40"
          />
          <span>全选当前</span>
        </label>

        <span aria-hidden="true" className="hidden h-5 w-px bg-gray-200 sm:block" />

        <p className="mr-auto min-w-[88px] text-[12px] text-gray-500" aria-live="polite">
          {busy ? busyLabel : hasSelection ? <>已选 <strong className="font-semibold tabular-nums text-gray-900">{selectedCount}</strong> 条</> : '请选择任务'}
        </p>

        <div className="flex flex-wrap items-center gap-1.5">
          <BatchActionButton label="完成" onClick={onComplete} disabled={actionDisabled('complete')}>
            <CheckCircle2 size={14} aria-hidden="true" />
          </BatchActionButton>
          <BatchActionButton label="改日期" onClick={onChangeDate} disabled={actionDisabled('date')}>
            <Calendar size={14} aria-hidden="true" />
          </BatchActionButton>
          <BatchActionButton label="改项目" onClick={onChangeProject} disabled={actionDisabled('project')}>
            <Folder size={14} aria-hidden="true" />
          </BatchActionButton>
          <BatchActionButton label="改负责人" onClick={onChangeOwner} disabled={actionDisabled('owner')}>
            <User size={14} aria-hidden="true" />
          </BatchActionButton>
          <BatchActionButton label="删除" onClick={onDelete} disabled={actionDisabled('delete')} danger>
            <Trash2 size={14} aria-hidden="true" />
          </BatchActionButton>
        </div>

        <button
          type="button"
          disabled={busy}
          aria-label="退出多选"
          onClick={onExitMultiSelect}
          className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-gray-400 transition-colors hover:bg-white hover:text-gray-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#5B7BFE]/45 disabled:cursor-not-allowed disabled:opacity-40"
        >
          <X size={15} aria-hidden="true" />
        </button>
      </div>
    </aside>
  );
}
