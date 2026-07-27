import React from 'react';
import {
  Activity,
  ArrowUpRight,
  Building2,
  CalendarClock,
  FileText,
  Flag,
  Folder,
  GitBranch,
  Paperclip,
  Pencil,
  UserRound,
  UsersRound,
  X,
} from 'lucide-react';

import type { Task, TaskAttachment } from '../../../shared/types';
import {
  buildTaskDetailPresentation,
  type TaskDetailPermissions,
  type TaskDetailRecord,
  type TaskDetailReference,
  type TaskDetailTab,
} from './TaskDetailPresentation';

export type TaskDetailDrawerProps = {
  task: Task | null;
  permissions: TaskDetailPermissions;
  activeTab: TaskDetailTab;
  project: TaskDetailReference | null;
  eventLine: TaskDetailReference | null;
  records?: readonly TaskDetailRecord[];
  onTabChange: (tab: TaskDetailTab) => void;
  onClose: () => void;
  onOpenAttachment: (attachment: TaskAttachment) => void;
  onEdit?: () => void;
};

function cx(...classes: Array<string | false | null | undefined>) {
  return classes.filter(Boolean).join(' ');
}

function formatBytes(value: number) {
  if (!Number.isFinite(value) || value <= 0) return '大小未知';
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${Math.round((value / 1024) * 10) / 10} KB`;
  return `${Math.round((value / (1024 * 1024)) * 10) / 10} MB`;
}

function formatRecordTime(value?: string | null) {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat('zh-CN', {
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  }).format(date);
}

function attachmentKindLabel(kind: string) {
  const normalized = kind.trim().toLowerCase();
  if (normalized === 'document' || normalized === 'doc' || normalized === 'docx' || normalized === 'pdf') return '文档';
  if (normalized === 'image' || normalized === 'photo') return '图片';
  if (normalized === 'audio') return '音频';
  if (normalized === 'video') return '视频';
  return '文件';
}

const TASK_DETAIL_FOCUSABLE_SELECTOR = [
  'button:not([disabled])',
  'a[href]',
  'input:not([disabled])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(',');

function TaskDetailDrawerLifecycle({ onClose }: Pick<TaskDetailDrawerProps, 'onClose'>) {
  const onCloseRef = React.useRef(onClose);

  React.useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  React.useEffect(() => {
    if (typeof document === 'undefined') return undefined;

    const previousFocus = document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;
    const drawer = document.querySelector<HTMLElement>('[data-task-detail-drawer]');
    const dialog = drawer?.querySelector<HTMLElement>('[role="dialog"]') ?? null;
    const closeButton = drawer?.querySelector<HTMLElement>('[aria-label="关闭任务详情"]') ?? null;
    const focusInitialControl = () => closeButton?.focus();
    const animationFrame = typeof window !== 'undefined'
      ? window.requestAnimationFrame(focusInitialControl)
      : null;

    const handleDocumentKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        onCloseRef.current();
        return;
      }

      if (event.key !== 'Tab' || !drawer) return;
      const focusableElements = Array.from(
        drawer.querySelectorAll<HTMLElement>(TASK_DETAIL_FOCUSABLE_SELECTOR),
      ).filter((element) => element.getAttribute('aria-hidden') !== 'true');

      if (!focusableElements.length) {
        event.preventDefault();
        dialog?.focus();
        return;
      }

      const first = focusableElements[0];
      const last = focusableElements[focusableElements.length - 1];
      const activeElement = document.activeElement;
      if (event.shiftKey && (activeElement === first || !drawer.contains(activeElement))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };

    document.addEventListener('keydown', handleDocumentKeyDown, true);
    return () => {
      document.removeEventListener('keydown', handleDocumentKeyDown, true);
      if (animationFrame !== null && typeof window !== 'undefined') {
        window.cancelAnimationFrame(animationFrame);
      }
      if (previousFocus?.isConnected) previousFocus.focus();
    };
  }, []);

  return null;
}

export function TaskDetailDrawer({
  task,
  permissions,
  activeTab,
  project,
  eventLine,
  records = [],
  onTabChange,
  onClose,
  onOpenAttachment,
  onEdit,
}: TaskDetailDrawerProps) {
  if (!task || !permissions.readDetail) return null;

  const detail = buildTaskDetailPresentation(task, project, eventLine, records);
  const titleId = `task-detail-title-${detail.id.replace(/[^a-zA-Z0-9_-]/g, '-')}`;
  const overviewTabId = `${titleId}-overview-tab`;
  const attachmentsTabId = `${titleId}-attachments-tab`;
  const overviewPanelId = `${titleId}-overview-panel`;
  const attachmentsPanelId = `${titleId}-attachments-panel`;
  const priorityStyle = detail.priority === 'high'
    ? 'border-rose-200 bg-rose-50 text-rose-700'
    : detail.priority === 'low'
      ? 'border-slate-200 bg-slate-100 text-slate-600'
      : 'border-blue-100 bg-blue-50 text-blue-700';

  return (
    <div className="fixed inset-0 z-[80] flex justify-end" data-task-detail-drawer>
      <TaskDetailDrawerLifecycle onClose={onClose} />
      <button
        type="button"
        aria-label="关闭详情侧栏背景"
        tabIndex={-1}
        className="absolute inset-0 cursor-default bg-slate-950/20"
        onClick={onClose}
      />

      <aside
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        onKeyDown={(event) => {
          if (event.key === 'Escape') onClose();
        }}
        className="relative flex h-full w-full max-w-[560px] flex-col border-l border-slate-200 bg-[#FCFBF8] shadow-[-8px_0_24px_rgba(15,23,42,0.08)]"
      >
        <header className="border-b border-slate-200/80 bg-[#FFFEFC] px-5 pb-4 pt-5 sm:px-7">
          <div className="flex items-start gap-4">
            <div className="min-w-0 flex-1">
              <p className="text-[11px] font-semibold tracking-[0.16em] text-slate-400">任务详情</p>
              <h2 id={titleId} className="mt-2 text-xl font-semibold leading-8 text-slate-900">
                {detail.title}
              </h2>
            </div>

            <div className="flex shrink-0 items-center gap-1.5">
              {permissions.edit && onEdit ? (
                <button
                  type="button"
                  aria-label="编辑任务"
                  onClick={onEdit}
                  className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3 text-sm font-medium text-slate-700 transition-colors hover:border-[#335CFE]/30 hover:text-[#335CFE] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#335CFE]/30"
                >
                  <Pencil aria-hidden="true" className="h-3.5 w-3.5" />
                  <span className="hidden sm:inline">编辑</span>
                </button>
              ) : null}
              <button
                type="button"
                aria-label="关闭任务详情"
                autoFocus
                onClick={onClose}
                className="inline-flex h-9 w-9 items-center justify-center rounded-xl text-slate-500 transition-colors hover:bg-slate-100 hover:text-slate-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-[#335CFE]/30"
              >
                <X aria-hidden="true" className="h-4.5 w-4.5" />
              </button>
            </div>
          </div>

          <div role="tablist" aria-label="任务详情内容" className="mt-5 flex gap-1 rounded-xl bg-slate-100 p-1">
            <button
              id={overviewTabId}
              type="button"
              role="tab"
              aria-label="查看任务概览"
              aria-selected={activeTab === 'overview'}
              aria-controls={overviewPanelId}
              tabIndex={activeTab === 'overview' ? 0 : -1}
              onClick={() => onTabChange('overview')}
              className={cx(
                'flex-1 rounded-lg px-3 py-2 text-sm font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-[#335CFE]/30',
                activeTab === 'overview' ? 'bg-white text-[#335CFE] shadow-sm' : 'text-slate-500 hover:text-slate-800',
              )}
            >
              概览
            </button>
            <button
              id={attachmentsTabId}
              type="button"
              role="tab"
              aria-label="查看任务附件"
              aria-selected={activeTab === 'attachments'}
              aria-controls={attachmentsPanelId}
              tabIndex={activeTab === 'attachments' ? 0 : -1}
              onClick={() => onTabChange('attachments')}
              className={cx(
                'flex-1 rounded-lg px-3 py-2 text-sm font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-[#335CFE]/30',
                activeTab === 'attachments' ? 'bg-white text-[#335CFE] shadow-sm' : 'text-slate-500 hover:text-slate-800',
              )}
            >
              附件 <span className="ml-1 text-xs tabular-nums">{detail.attachments.length}</span>
            </button>
          </div>
        </header>

        <div className="min-h-0 flex-1 overflow-y-auto px-5 py-6 sm:px-7">
          {activeTab === 'overview' ? (
            <div
              id={overviewPanelId}
              role="tabpanel"
              aria-labelledby={overviewTabId}
              tabIndex={0}
              className="space-y-7 outline-none"
            >
              <section aria-labelledby={`${titleId}-description`}>
                <h3 id={`${titleId}-description`} className="text-xs font-semibold tracking-[0.08em] text-slate-500">说明</h3>
                <p className={cx(
                  'mt-3 whitespace-pre-wrap text-sm leading-7',
                  detail.description ? 'text-slate-700' : 'text-slate-400',
                )}>
                  {detail.description || '暂无说明'}
                </p>
              </section>

              <section aria-labelledby={`${titleId}-essentials`}>
                <h3 id={`${titleId}-essentials`} className="text-xs font-semibold tracking-[0.08em] text-slate-500">关键信息</h3>
                <div className="mt-3 grid gap-3 sm:grid-cols-2">
                  <div className="rounded-2xl border border-slate-200 bg-white px-4 py-3.5">
                    <div className="flex items-center gap-2 text-xs text-slate-400">
                      <CalendarClock aria-hidden="true" className="h-4 w-4" />
                      <span>{detail.time?.label || '时间'}</span>
                    </div>
                    <p className="mt-2 text-sm font-medium text-slate-800">
                      {detail.time ? `${detail.time.dateLabel}${detail.time.timeLabel ? ` · ${detail.time.timeLabel}` : ''}` : '未设置'}
                    </p>
                  </div>

                  <div className="rounded-2xl border border-slate-200 bg-white px-4 py-3.5">
                    <div className="flex items-center gap-2 text-xs text-slate-400">
                      <Flag aria-hidden="true" className="h-4 w-4" />
                      <span>优先级</span>
                    </div>
                    <span className={cx('mt-2 inline-flex rounded-full border px-2.5 py-1 text-xs font-medium', priorityStyle)}>
                      {detail.priorityLabel}
                    </span>
                  </div>
                </div>
              </section>

              <section aria-labelledby={`${titleId}-people`}>
                <h3 id={`${titleId}-people`} className="text-xs font-semibold tracking-[0.08em] text-slate-500">参与人员</h3>
                <div className="mt-3 divide-y divide-slate-100 rounded-2xl border border-slate-200 bg-white px-4">
                  <div className="flex items-start gap-3 py-3.5">
                    <UserRound aria-hidden="true" className="mt-0.5 h-4 w-4 text-slate-400" />
                    <div>
                      <p className="text-xs text-slate-400">负责人</p>
                      <p className="mt-1 text-sm font-medium text-slate-800">{detail.owner?.name || '未设置'}</p>
                    </div>
                  </div>
                  <div className="flex items-start gap-3 py-3.5">
                    <UsersRound aria-hidden="true" className="mt-0.5 h-4 w-4 text-slate-400" />
                    <div className="min-w-0">
                      <p className="text-xs text-slate-400">协作者</p>
                      <div className="mt-1.5 flex flex-wrap gap-1.5">
                        {detail.collaborators.length ? detail.collaborators.map((collaborator) => (
                          <span key={`${collaborator.id || 'member'}-${collaborator.name}`} className="rounded-full bg-slate-100 px-2.5 py-1 text-xs text-slate-700">
                            {collaborator.name}
                          </span>
                        )) : <span className="text-sm text-slate-400">暂无协作者</span>}
                      </div>
                    </div>
                  </div>
                </div>
              </section>

              {(detail.project || detail.businessContext || detail.eventLine) ? (
                <section aria-labelledby={`${titleId}-links`}>
                  <h3 id={`${titleId}-links`} className="text-xs font-semibold tracking-[0.08em] text-slate-500">关联内容</h3>
                  <div className="mt-3 flex flex-wrap gap-2">
                    {detail.project ? (
                      <span className="inline-flex items-center gap-1.5 rounded-full border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700">
                        <Folder aria-hidden="true" className="h-3.5 w-3.5 text-slate-400" />
                        项目 · {detail.project.label}
                      </span>
                    ) : null}
                    {detail.businessContext ? (
                      <span className="inline-flex items-center gap-1.5 rounded-full border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700">
                        <Building2 aria-hidden="true" className="h-3.5 w-3.5 text-slate-400" />
                        业务归属 · {detail.businessContext.label}
                      </span>
                    ) : null}
                    {detail.eventLine ? (
                      <span className="inline-flex items-center gap-1.5 rounded-full border border-blue-100 bg-blue-50 px-3 py-1.5 text-xs font-medium text-blue-700">
                        <GitBranch aria-hidden="true" className="h-3.5 w-3.5" />
                        事件线 · {detail.eventLine.label}
                      </span>
                    ) : null}
                  </div>
                </section>
              ) : null}

              <section aria-labelledby={`${titleId}-progress`}>
                <div className="flex items-center gap-2">
                  <Activity aria-hidden="true" className="h-4 w-4 text-[#335CFE]" />
                  <h3 id={`${titleId}-progress`} className="text-xs font-semibold tracking-[0.08em] text-slate-500">进展与记录</h3>
                </div>
                {detail.progress.length || detail.records.length ? (
                  <div className="mt-3 space-y-3">
                    {detail.progress.map((item) => (
                      <article key={item.key} className="rounded-2xl border border-slate-200 bg-white px-4 py-3.5">
                        <p className="text-xs font-medium text-slate-400">{item.label}</p>
                        <p className="mt-1.5 whitespace-pre-wrap text-sm leading-6 text-slate-700">{item.value}</p>
                      </article>
                    ))}
                    {detail.records.map((record) => (
                      <article key={record.id} className="rounded-2xl border border-slate-200 bg-white px-4 py-3.5">
                        <div className="flex items-start justify-between gap-3">
                          <p className="text-sm font-medium text-slate-800">{record.title}</p>
                          {record.createdAt ? <time dateTime={record.createdAt} className="shrink-0 text-[11px] text-slate-400">{formatRecordTime(record.createdAt)}</time> : null}
                        </div>
                        {record.detail ? <p className="mt-1.5 whitespace-pre-wrap text-sm leading-6 text-slate-600">{record.detail}</p> : null}
                        {record.actorName ? <p className="mt-2 text-xs text-slate-400">记录人 · {record.actorName}</p> : null}
                      </article>
                    ))}
                  </div>
                ) : (
                  <p className="mt-3 rounded-2xl border border-dashed border-slate-200 bg-white/60 px-4 py-6 text-center text-sm text-slate-400">暂无进展记录</p>
                )}
              </section>
            </div>
          ) : (
            <div
              id={attachmentsPanelId}
              role="tabpanel"
              aria-labelledby={attachmentsTabId}
              tabIndex={0}
              className="outline-none"
            >
              <div className="flex items-center gap-2">
                <Paperclip aria-hidden="true" className="h-4 w-4 text-[#335CFE]" />
                <h3 className="text-xs font-semibold tracking-[0.08em] text-slate-500">附件</h3>
              </div>

              {detail.attachments.length ? (
                <ul className="mt-3 space-y-3">
                  {detail.attachments.map((attachment) => (
                    <li key={attachment.id}>
                      <button
                        type="button"
                        aria-label={`打开附件：${attachment.title}`}
                        onClick={() => onOpenAttachment(attachment)}
                        className="group flex w-full items-start gap-3 rounded-2xl border border-slate-200 bg-white px-4 py-4 text-left transition-colors hover:border-[#335CFE]/25 hover:bg-blue-50/30 focus:outline-none focus-visible:ring-2 focus-visible:ring-[#335CFE]/30"
                      >
                        <span className="inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-slate-100 text-slate-500 group-hover:bg-white group-hover:text-[#335CFE]">
                          <FileText aria-hidden="true" className="h-5 w-5" />
                        </span>
                        <span className="min-w-0 flex-1">
                          <span className="block truncate text-sm font-medium text-slate-800">{attachment.title}</span>
                          <span className="mt-1 block text-xs text-slate-400">
                            {attachmentKindLabel(attachment.kind)} · {formatBytes(attachment.sizeBytes)}
                          </span>
                          {attachment.summary ? <span className="mt-2 block line-clamp-2 text-xs leading-5 text-slate-500">{attachment.summary}</span> : null}
                        </span>
                        <ArrowUpRight aria-hidden="true" className="mt-1 h-4 w-4 shrink-0 text-slate-300 group-hover:text-[#335CFE]" />
                      </button>
                    </li>
                  ))}
                </ul>
              ) : (
                <div className="mt-3 rounded-2xl border border-dashed border-slate-200 bg-white/60 px-5 py-12 text-center">
                  <Paperclip aria-hidden="true" className="mx-auto h-6 w-6 text-slate-300" />
                  <p className="mt-3 text-sm font-medium text-slate-600">还没有附件</p>
                  <p className="mt-1 text-xs text-slate-400">编辑任务时可以添加相关文件。</p>
                </div>
              )}
            </div>
          )}
        </div>
      </aside>
    </div>
  );
}

export default TaskDetailDrawer;
