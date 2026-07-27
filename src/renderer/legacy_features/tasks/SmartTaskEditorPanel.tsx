import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckSquare2,
  ChevronDown,
  FileText,
  GitMerge,
  LockKeyhole,
  RefreshCw,
  RotateCcw,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react';

import {
  SMART_TASK_SOURCE_LABELS,
  SMART_TASK_DOMAIN_CONTRACT_LABEL,
  SMART_TASK_WRITE_GATE,
  buildSmartTaskDraft,
  collectSmartTaskIssues,
  findDuplicateSmartTaskRows,
  mergeSmartTaskRows,
  smartTaskSourceLimitError,
  type SmartTaskDraftRow,
  type SmartTaskMergeConflictField,
  type SmartTaskPriority,
  type SmartTaskSourceInput,
  type SmartTaskSourceType,
} from '../../../shared/smartTaskDraft';

const OPEN_SMART_TASK_EDITOR_EVENT = 'yiyu:open-smart-task-editor';
const SOURCE_TYPES = Object.keys(SMART_TASK_SOURCE_LABELS) as SmartTaskSourceType[];
const PRIORITY_LABELS: Record<SmartTaskPriority, string> = {
  high: '高',
  normal: '普通',
  low: '低',
};

const MERGE_CONFLICT_FIELDS = new Set<SmartTaskMergeConflictField>([
  'title',
  'ownerName',
  'startDate',
  'dueDate',
  'priority',
  'clientName',
  'projectName',
  'eventLineName',
  'departmentPlanName',
]);

interface SourceSnapshot {
  sourceType: SmartTaskSourceType;
  sourceTitle: string;
  sourceId: string | null;
  sourceContent: string;
}

interface DeletedRowsSnapshot {
  rows: SmartTaskDraftRow[];
  selectedIds: string[];
  deletedCount: number;
}

export interface SmartTaskEditorOpenRequest extends SmartTaskSourceInput {
  clientContextName?: string | null;
}

export function openSmartTaskEditor(request: SmartTaskEditorOpenRequest): void {
  window.dispatchEvent(new CustomEvent<SmartTaskEditorOpenRequest>(OPEN_SMART_TASK_EDITOR_EVENT, {
    detail: request,
  }));
}

const DEV_SAMPLE = `标题：锁定技术P0与运营后台
日期：7/3
负责人：晓龙
协作者：硕硕、袁丽
事件线：715上线
客户：汇丰
优先级：高
背景：715前技术目标不是做完整电商后台，而是保证基础交易和运营链路可用。

标题：推进第三方权益资源池
日期：7/3—7/6
负责人：顾源源
协作者：晓宇
事件线：第三方权益
客户：汇丰
优先级：高
背景：形成715可上线权益清单和即将上线权益清单。`;

function nullableText(value: string): string | null {
  return value.trim() || null;
}

function collaboratorNames(value: string): string[] {
  const seen = new Set<string>();
  return value
    .split(/[、,，;；\n]/)
    .map((item) => item.trim())
    .filter((item) => {
      if (!item || seen.has(item)) return false;
      seen.add(item);
      return true;
    });
}

function conciseSourceSummary(excerpt: string): string {
  const normalized = excerpt.replace(/\s+/g, ' ').trim();
  if (!normalized) return '来源没有可显示的文字摘要';
  return normalized.length > 96 ? `${normalized.slice(0, 96)}…` : normalized;
}

export function SmartTaskEditorHost() {
  const [request, setRequest] = useState<SmartTaskEditorOpenRequest | null>(null);
  const [sourceType, setSourceType] = useState<SmartTaskSourceType>('pasted_list');
  const [sourceTitle, setSourceTitle] = useState('');
  const [sourceId, setSourceId] = useState<string | null>(null);
  const [sourceContent, setSourceContent] = useState('');
  const [sourceSnapshot, setSourceSnapshot] = useState<SourceSnapshot | null>(null);
  const [rows, setRows] = useState<SmartTaskDraftRow[]>([]);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [omittedCandidateCount, setOmittedCandidateCount] = useState(0);
  const [sourceIssue, setSourceIssue] = useState<string | null>(null);
  const [candidatesStale, setCandidatesStale] = useState(false);
  const [lastDeleted, setLastDeleted] = useState<DeletedRowsSnapshot | null>(null);
  const [dirty, setDirty] = useState(false);
  const sourceEditorRef = useRef<HTMLDivElement | null>(null);
  const dialogRef = useRef<HTMLElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const openedDevFixtureRef = useRef(false);

  const duplicateIds = useMemo(() => new Set(findDuplicateSmartTaskRows(rows)), [rows]);
  const rowIssueMap = useMemo(() => new Map(
    rows.map((row) => [row.localId, collectSmartTaskIssues(row)]),
  ), [rows]);
  const missingIssueCount = useMemo(
    () => Array.from(rowIssueMap.values()).reduce((sum, current) => sum + current.length, 0),
    [rowIssueMap],
  );
  const conflictCount = useMemo(
    () => rows.reduce((sum, row) => sum + row.mergeConflicts.length, 0),
    [rows],
  );

  const writeSourceEditorText = (value: string) => {
    if (sourceEditorRef.current) sourceEditorRef.current.textContent = value;
  };

  const buildRowsFromSource = (input: SourceSnapshot) => {
    const limitIssue = smartTaskSourceLimitError(input.sourceContent);
    setSourceIssue(limitIssue);
    if (limitIssue) {
      setRows([]);
      setOmittedCandidateCount(0);
      return;
    }
    const draft = buildSmartTaskDraft({
      sourceType: input.sourceType,
      sourceTitle: input.sourceTitle,
      sourceId: input.sourceId,
      sourceContent: input.sourceContent,
    }, new Date().getFullYear());
    setRows(draft.rows);
    setOmittedCandidateCount(draft.omittedCandidateCount);
  };

  const openRequest = (next: SmartTaskEditorOpenRequest) => {
    previousFocusRef.current = document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;
    const snapshot: SourceSnapshot = {
      sourceType: next.sourceType,
      sourceTitle: next.sourceTitle,
      sourceId: next.sourceId?.trim() || null,
      sourceContent: next.sourceContent || '',
    };
    setRequest(next);
    setSourceType(snapshot.sourceType);
    setSourceTitle(snapshot.sourceTitle);
    setSourceId(snapshot.sourceId);
    setSourceContent(snapshot.sourceContent);
    setSourceSnapshot(snapshot);
    buildRowsFromSource(snapshot);
    setSelectedIds([]);
    setLastDeleted(null);
    setCandidatesStale(false);
    setDirty(false);
  };

  useEffect(() => {
    const listener = (event: Event) => {
      openRequest((event as CustomEvent<SmartTaskEditorOpenRequest>).detail);
    };
    window.addEventListener(OPEN_SMART_TASK_EDITOR_EVENT, listener);
    return () => window.removeEventListener(OPEN_SMART_TASK_EDITOR_EVENT, listener);
  }, []);

  // The editable source node does not exist until the dialog has rendered. Sync only
  // when a new open request arrives so a late mount cannot lose the source text and
  // ordinary user edits are never overwritten by this effect.
  useEffect(() => {
    if (!request) return;
    writeSourceEditorText(request.sourceContent || '');
  }, [request]);

  useEffect(() => {
    if (!import.meta.env.DEV || openedDevFixtureRef.current) return;
    if (new URLSearchParams(window.location.search).get('task07') !== '1') return;
    openedDevFixtureRef.current = true;
    openRequest({
      sourceType: 'meeting_minutes',
      sourceTitle: '智能编辑 DEV 校对',
      sourceContent: DEV_SAMPLE,
      clientContextName: '汇丰',
    });
  }, []);

  useEffect(() => {
    if (!request) return;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    window.requestAnimationFrame(() => closeButtonRef.current?.focus());
    const trapFocus = (event: KeyboardEvent) => {
      if (event.key !== 'Tab' || !dialogRef.current) return;
      const focusable = Array.from(dialogRef.current.querySelectorAll<HTMLElement>(
        'button:not([disabled]), [contenteditable="true"], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])',
      )).filter((element) => !element.hasAttribute('hidden'));
      if (focusable.length === 0) {
        event.preventDefault();
        dialogRef.current.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && (document.activeElement === first || !dialogRef.current.contains(document.activeElement))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener('keydown', trapFocus);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener('keydown', trapFocus);
    };
  }, [request]);

  const closeEditor = () => {
    const hasUnsavedDraft = dirty;
    if (hasUnsavedDraft
      && !window.confirm('关闭后将丢弃本次尚未保存的智能编辑文档，确定关闭吗？')) {
      return;
    }
    const previousFocus = previousFocusRef.current;
    setRequest(null);
    window.setTimeout(() => {
      if (previousFocus?.isConnected) previousFocus.focus();
    }, 0);
  };

  useEffect(() => {
    if (!request) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeEditor();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [dirty, request, rows.length, sourceContent]);

  const generateCandidates = () => {
    buildRowsFromSource({ sourceType, sourceTitle, sourceId, sourceContent });
    setSelectedIds([]);
    setLastDeleted(null);
    setCandidatesStale(false);
    setDirty(true);
  };

  const restoreSourceSnapshot = () => {
    if (!sourceSnapshot) return;
    setSourceType(sourceSnapshot.sourceType);
    setSourceTitle(sourceSnapshot.sourceTitle);
    setSourceId(sourceSnapshot.sourceId);
    setSourceContent(sourceSnapshot.sourceContent);
    writeSourceEditorText(sourceSnapshot.sourceContent);
    buildRowsFromSource(sourceSnapshot);
    setSelectedIds([]);
    setLastDeleted(null);
    setCandidatesStale(false);
    setDirty(true);
  };

  const updateRow = <K extends keyof SmartTaskDraftRow,>(
    localId: string,
    field: K,
    value: SmartTaskDraftRow[K],
  ) => {
    setRows((current) => current.map((row) => {
      if (row.localId !== localId) return row;
      const next = { ...row, [field]: value } as SmartTaskDraftRow;
      if (MERGE_CONFLICT_FIELDS.has(field as SmartTaskMergeConflictField)) {
        next.mergeConflicts = row.mergeConflicts.filter((conflict) => conflict.field !== field);
      }
      return next;
    }));
    setLastDeleted(null);
    setDirty(true);
  };

  const toggleRow = (localId: string) => {
    setSelectedIds((current) => (
      current.includes(localId)
        ? current.filter((id) => id !== localId)
        : [...current, localId]
    ));
  };

  const deleteRows = (ids: string[]) => {
    if (ids.length === 0) return;
    const deletionSet = new Set(ids);
    setLastDeleted({ rows, selectedIds, deletedCount: ids.length });
    setRows((current) => current.filter((row) => !deletionSet.has(row.localId)));
    setSelectedIds((current) => current.filter((id) => !deletionSet.has(id)));
    setDirty(true);
  };

  const undoDelete = () => {
    if (!lastDeleted) return;
    setRows(lastDeleted.rows);
    setSelectedIds(lastDeleted.selectedIds);
    setLastDeleted(null);
    setDirty(true);
  };

  const mergeSelectedRows = () => {
    if (selectedIds.length < 2) return;
    const firstSelectedId = rows.find((row) => selectedIds.includes(row.localId))?.localId;
    setRows((current) => mergeSmartTaskRows(current, selectedIds));
    setSelectedIds(firstSelectedId ? [firstSelectedId] : []);
    setLastDeleted(null);
    setDirty(true);
  };

  const conflictFor = (row: SmartTaskDraftRow, field: SmartTaskMergeConflictField) => (
    row.mergeConflicts.find((conflict) => conflict.field === field)
  );

  const conflictNotice = (row: SmartTaskDraftRow, field: SmartTaskMergeConflictField) => {
    const conflict = conflictFor(row, field);
    if (!conflict) return null;
    return (
      <p className="mt-1 rounded-lg bg-rose-50 px-2 py-1 text-[10px] leading-4 text-rose-700">
        合并冲突：{conflict.values.join(' / ')}。填写一个确认值即可解除。
      </p>
    );
  };

  if (!request) return null;

  const allSelected = rows.length > 0 && selectedIds.length === rows.length;

  return (
    <section
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-label="智能编辑候选任务"
      tabIndex={-1}
      className="fixed inset-0 z-[9600] flex min-h-0 flex-col bg-[#F4F6F3] text-slate-800"
    >
      <header className="z-10 flex min-h-16 shrink-0 items-center justify-between border-b border-slate-200/80 bg-white/95 px-5 py-3 shadow-sm backdrop-blur-xl">
        <div className="flex min-w-0 items-center gap-3">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-teal-50 text-teal-700">
            <Sparkles size={18} />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="text-[15px] font-bold tracking-tight text-slate-900">智能编辑候选任务</h1>
              <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] font-semibold text-slate-600">
                {SMART_TASK_SOURCE_LABELS[sourceType]}
              </span>
              {request.clientContextName ? (
                <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] font-semibold text-slate-600">
                  来源上下文：{request.clientContextName}
                </span>
              ) : null}
            </div>
            <p className="mt-0.5 max-w-[70vw] truncate text-[11px] text-slate-500">
              先核对来源，再逐项补齐；这里的所有操作都只保存在当前页面内存中
            </p>
          </div>
        </div>
        <button
          ref={closeButtonRef}
          type="button"
          onClick={closeEditor}
          className="rounded-xl p-2 text-slate-400 transition hover:bg-slate-100 hover:text-slate-700 focus:outline-none focus:ring-2 focus:ring-teal-500/30"
          aria-label="关闭智能编辑"
        >
          <X size={19} />
        </button>
      </header>

      <main className="min-h-0 flex-1 overflow-y-auto px-4 py-5 sm:px-7">
        <div className="mx-auto max-w-[1280px] space-y-4">
          <section className="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-[0_12px_36px_rgba(15,23,42,0.06)]">
            <div className="grid gap-3 border-b border-slate-100 px-4 py-4 sm:grid-cols-[180px_minmax(220px,1fr)_auto] sm:px-5">
              <label className="text-[11px] font-semibold text-slate-600">
                来源类型
                <select
                  value={sourceType}
                  onChange={(event) => {
                    setSourceType(event.target.value as SmartTaskSourceType);
                    setSourceId(null);
                    setCandidatesStale(true);
                    setDirty(true);
                  }}
                  className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition focus:border-teal-400 focus:ring-2 focus:ring-teal-500/10"
                >
                  {SOURCE_TYPES.map((type) => (
                    <option key={type} value={type}>{SMART_TASK_SOURCE_LABELS[type]}</option>
                  ))}
                </select>
              </label>
              <label className="text-[11px] font-semibold text-slate-600">
                来源标题
                <input
                  value={sourceTitle}
                  onChange={(event) => {
                    setSourceTitle(event.target.value);
                    setSourceId(null);
                    setCandidatesStale(true);
                    setDirty(true);
                  }}
                  placeholder="例如：7 月项目例会纪要"
                  className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition placeholder:text-slate-400 focus:border-teal-400 focus:ring-2 focus:ring-teal-500/10"
                />
              </label>
              <div className="flex items-end gap-2">
                <button
                  type="button"
                  onClick={restoreSourceSnapshot}
                  disabled={!sourceSnapshot}
                  className="flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3 py-2 text-[11px] font-semibold text-slate-600 transition hover:border-slate-300 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <RefreshCw size={13} />
                  还原打开时快照
                </button>
                <button
                  type="button"
                  onClick={generateCandidates}
                  className="flex items-center gap-1.5 rounded-xl bg-teal-700 px-4 py-2 text-[11px] font-bold text-white shadow-sm transition hover:bg-teal-800 focus:outline-none focus:ring-2 focus:ring-teal-500/30"
                >
                  <Sparkles size={13} />
                  生成候选
                </button>
              </div>
            </div>

            <div className="px-4 py-4 sm:px-5">
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <div>
                  <p className="text-[11px] font-bold text-slate-700">粘贴内容 / 当前来源快照</p>
                  <p className="mt-0.5 text-[10px] text-slate-400">
                    {sourceId ? `来源 ID：${sourceId}` : '未绑定来源 ID；人工修改内容后不会沿用旧 ID'}
                  </p>
                </div>
                <span className="rounded-full bg-slate-100 px-2 py-1 text-[10px] text-slate-500">
                  {sourceContent.length.toLocaleString('zh-CN')} 字
                </span>
              </div>
              <div
                ref={sourceEditorRef}
                contentEditable
                role="textbox"
                aria-multiline="true"
                aria-label="任务来源内容"
                suppressContentEditableWarning
                spellCheck={false}
                onInput={(event) => {
                  setSourceContent(event.currentTarget.textContent || '');
                  setSourceId(null);
                  setSourceIssue(null);
                  setCandidatesStale(true);
                  setDirty(true);
                }}
                data-placeholder="粘贴 AI 回答、会议纪要、月度计划、智能编辑文档或任务清单…"
                className="min-h-28 max-h-64 overflow-y-auto whitespace-pre-wrap rounded-xl border border-slate-200 bg-slate-50 px-4 py-3 text-[12px] leading-6 text-slate-700 outline-none transition empty:before:pointer-events-none empty:before:text-slate-400 empty:before:content-[attr(data-placeholder)] focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
              />
              {sourceIssue ? (
                <div className="mt-3 flex items-start gap-2 rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] text-amber-900">
                  <AlertTriangle size={14} className="mt-0.5 shrink-0" />
                  <span>{sourceIssue}</span>
                </div>
              ) : null}
              {candidatesStale ? (
                <div className="mt-3 flex items-start gap-2 rounded-xl border border-sky-200 bg-sky-50 px-3 py-2 text-[11px] text-sky-900">
                  <RefreshCw size={14} className="mt-0.5 shrink-0" />
                  <span>来源已修改，下面的候选仍对应上一次生成快照。请点击“生成候选”后再继续核对。</span>
                </div>
              ) : null}
            </div>
          </section>

          <section className="rounded-2xl border border-slate-200 bg-white px-4 py-3 shadow-[0_8px_24px_rgba(15,23,42,0.04)] sm:px-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap items-center gap-2 text-[10px] font-semibold">
                <span className="rounded-full bg-teal-50 px-2.5 py-1 text-teal-800">候选 {rows.length}</span>
                <span className={`rounded-full px-2.5 py-1 ${missingIssueCount > 0 ? 'bg-amber-50 text-amber-800' : 'bg-emerald-50 text-emerald-700'}`}>
                  缺失项 {missingIssueCount}
                </span>
                <span className={`rounded-full px-2.5 py-1 ${duplicateIds.size > 0 ? 'bg-rose-50 text-rose-700' : 'bg-slate-100 text-slate-500'}`}>
                  重复 {duplicateIds.size}
                </span>
                <span className={`rounded-full px-2.5 py-1 ${conflictCount > 0 ? 'bg-rose-50 text-rose-700' : 'bg-slate-100 text-slate-500'}`}>
                  合并冲突 {conflictCount}
                </span>
                <span className={`rounded-full px-2.5 py-1 ${omittedCandidateCount > 0 ? 'bg-amber-50 text-amber-800' : 'bg-slate-100 text-slate-500'}`}>
                  截断 {omittedCandidateCount}
                </span>
                {candidatesStale ? (
                  <span className="rounded-full bg-sky-50 px-2.5 py-1 text-sky-800">来源待刷新</span>
                ) : null}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {lastDeleted ? (
                  <button
                    type="button"
                    onClick={undoDelete}
                    className="flex items-center gap-1.5 rounded-lg border border-slate-200 px-2.5 py-1.5 text-[10px] font-semibold text-slate-600 hover:bg-slate-50"
                  >
                    <RotateCcw size={12} />
                    撤销删除 {lastDeleted.deletedCount} 条
                  </button>
                ) : null}
                {rows.length > 0 ? (
                  <button
                    type="button"
                    onClick={() => setSelectedIds(allSelected ? [] : rows.map((row) => row.localId))}
                    className="flex items-center gap-1.5 rounded-lg border border-slate-200 px-2.5 py-1.5 text-[10px] font-semibold text-slate-600 hover:bg-slate-50"
                  >
                    <CheckSquare2 size={12} />
                    {allSelected ? '取消全选' : '全选'}
                  </button>
                ) : null}
                <button
                  type="button"
                  onClick={mergeSelectedRows}
                  disabled={selectedIds.length < 2}
                  className="flex items-center gap-1.5 rounded-lg border border-slate-200 px-2.5 py-1.5 text-[10px] font-semibold text-slate-600 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  <GitMerge size={12} />
                  合并所选 {selectedIds.length > 1 ? `(${selectedIds.length})` : ''}
                </button>
                <button
                  type="button"
                  onClick={() => deleteRows(selectedIds)}
                  disabled={selectedIds.length === 0}
                  className="flex items-center gap-1.5 rounded-lg border border-rose-200 px-2.5 py-1.5 text-[10px] font-semibold text-rose-700 hover:bg-rose-50 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  <Trash2 size={12} />
                  删除所选
                </button>
              </div>
            </div>
          </section>

          {rows.length === 0 ? (
            <section className="flex min-h-64 flex-col items-center justify-center rounded-2xl border border-dashed border-slate-300 bg-white/70 px-6 text-center">
              <div className="flex h-11 w-11 items-center justify-center rounded-2xl bg-slate-100 text-slate-500">
                <FileText size={20} />
              </div>
              <h2 className="mt-3 text-sm font-bold text-slate-800">还没有候选任务</h2>
              <p className="mt-1 max-w-md text-[11px] leading-5 text-slate-500">
                {sourceContent.trim()
                  ? '当前内容尚未生成候选，或没有识别到明确任务。请核对文字后点击“生成候选”。'
                  : '请先选择来源类型并粘贴内容。系统只会形成当前页面内的可编辑候选，不会直接创建任务。'}
              </p>
            </section>
          ) : (
            <div className="space-y-3 pb-4">
              {rows.map((row, index) => {
                const rowIssues = rowIssueMap.get(row.localId) || [];
                const selected = selectedIds.includes(row.localId);
                const duplicated = duplicateIds.has(row.localId);
                return (
                  <article
                    key={row.localId}
                    className={`overflow-hidden rounded-2xl border bg-white shadow-[0_8px_26px_rgba(15,23,42,0.05)] transition ${selected ? 'border-teal-400 ring-2 ring-teal-500/10' : duplicated ? 'border-rose-300' : 'border-slate-200'}`}
                  >
                    <div className="flex items-start gap-3 border-b border-slate-100 px-4 py-3 sm:px-5">
                      <label className="mt-0.5 flex shrink-0 items-center gap-2 text-[11px] font-bold text-slate-500">
                        <input
                          type="checkbox"
                          checked={selected}
                          onChange={() => toggleRow(row.localId)}
                          aria-label={`选择第 ${index + 1} 条候选任务`}
                          className="h-4 w-4 rounded border-slate-300 text-teal-700 focus:ring-teal-500"
                        />
                        {String(index + 1).padStart(2, '0')}
                      </label>
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="text-[11px] font-bold text-slate-700">候选任务</span>
                          {rowIssues.map((issue) => (
                            <span key={issue} className="rounded-full bg-amber-50 px-2 py-0.5 text-[9px] font-semibold text-amber-800">{issue}</span>
                          ))}
                          {duplicated ? (
                            <span className="rounded-full bg-rose-50 px-2 py-0.5 text-[9px] font-semibold text-rose-700">疑似重复</span>
                          ) : null}
                          {row.mergeConflicts.length > 0 ? (
                            <span className="rounded-full bg-rose-50 px-2 py-0.5 text-[9px] font-semibold text-rose-700">{row.mergeConflicts.length} 项合并冲突</span>
                          ) : null}
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => deleteRows([row.localId])}
                        className="rounded-lg p-1.5 text-slate-400 transition hover:bg-rose-50 hover:text-rose-700"
                        aria-label={`删除第 ${index + 1} 条候选任务`}
                      >
                        <Trash2 size={14} />
                      </button>
                    </div>

                    <div className="grid gap-4 px-4 py-4 sm:px-5 lg:grid-cols-12">
                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-8">
                        任务标题
                        <input
                          value={row.title}
                          onChange={(event) => updateRow(row.localId, 'title', event.target.value)}
                          placeholder="待定任务标题"
                          className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] font-semibold text-slate-800 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        />
                        {conflictNotice(row, 'title')}
                      </label>
                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-4">
                        优先级
                        <select
                          value={row.priority || ''}
                          onChange={(event) => updateRow(row.localId, 'priority', (event.target.value || null) as SmartTaskPriority | null)}
                          className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        >
                          <option value="">待定优先级</option>
                          {(Object.keys(PRIORITY_LABELS) as SmartTaskPriority[]).map((priority) => (
                            <option key={priority} value={priority}>{PRIORITY_LABELS[priority]}</option>
                          ))}
                        </select>
                        {conflictNotice(row, 'priority')}
                      </label>

                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-12">
                        任务背景
                        <textarea
                          value={row.background}
                          onChange={(event) => updateRow(row.localId, 'background', event.target.value)}
                          placeholder="保留任务为什么要做、交付标准和上下文；无法判断时可以留空"
                          rows={2}
                          className="mt-1.5 w-full resize-y rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] leading-5 text-slate-700 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        />
                      </label>

                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-3">
                        负责人
                        <input
                          value={row.ownerName || ''}
                          onChange={(event) => updateRow(row.localId, 'ownerName', nullableText(event.target.value))}
                          placeholder="待选负责人"
                          className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        />
                        {conflictNotice(row, 'ownerName')}
                      </label>
                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-5">
                        协作者
                        <input
                          value={row.collaboratorNames.join('、')}
                          onChange={(event) => updateRow(row.localId, 'collaboratorNames', collaboratorNames(event.target.value))}
                          placeholder="多人用顿号或逗号分隔"
                          className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        />
                      </label>
                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-2">
                        开始日期
                        <input
                          value={row.startDate || ''}
                          onChange={(event) => updateRow(row.localId, 'startDate', nullableText(event.target.value))}
                          placeholder="YYYY-MM-DD"
                          inputMode="numeric"
                          className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        />
                        {conflictNotice(row, 'startDate')}
                      </label>
                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-2">
                        截止日期
                        <input
                          value={row.dueDate || ''}
                          onChange={(event) => updateRow(row.localId, 'dueDate', nullableText(event.target.value))}
                          placeholder="YYYY-MM-DD"
                          inputMode="numeric"
                          className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        />
                        {conflictNotice(row, 'dueDate')}
                      </label>

                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-3">
                        所属客户
                        <input
                          value={row.clientName || ''}
                          onChange={(event) => updateRow(row.localId, 'clientName', nullableText(event.target.value))}
                          placeholder="未关联客户"
                          className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        />
                        {conflictNotice(row, 'clientName')}
                      </label>
                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-3">
                        所属项目
                        <input
                          value={row.projectName || ''}
                          onChange={(event) => updateRow(row.localId, 'projectName', nullableText(event.target.value))}
                          placeholder="未关联项目"
                          className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        />
                        {conflictNotice(row, 'projectName')}
                      </label>
                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-3">
                        所属事件线
                        <input
                          value={row.eventLineName || ''}
                          onChange={(event) => updateRow(row.localId, 'eventLineName', nullableText(event.target.value))}
                          placeholder="未关联事件线"
                          className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        />
                        {conflictNotice(row, 'eventLineName')}
                      </label>
                      <label className="text-[10px] font-semibold text-slate-500 lg:col-span-3">
                        所属部门计划
                        <input
                          value={row.departmentPlanName || ''}
                          onChange={(event) => updateRow(row.localId, 'departmentPlanName', nullableText(event.target.value))}
                          placeholder="未关联计划"
                          className="mt-1.5 w-full rounded-xl border border-slate-200 bg-slate-50 px-3 py-2 text-[12px] text-slate-800 outline-none transition focus:border-teal-400 focus:bg-white focus:ring-2 focus:ring-teal-500/10"
                        />
                        {conflictNotice(row, 'departmentPlanName')}
                      </label>
                    </div>

                    <details className="group border-t border-slate-100 bg-slate-50/70 px-4 py-3 sm:px-5">
                      <summary className="flex cursor-pointer list-none items-center justify-between text-[10px] font-semibold text-slate-600 outline-none focus:text-teal-700">
                        <span>查看来源依据（{row.sourceRefs.length}）</span>
                        <ChevronDown size={13} className="transition group-open:rotate-180" />
                      </summary>
                      <div className="mt-3 grid gap-2 md:grid-cols-2">
                        {row.sourceRefs.map((sourceRef, sourceIndex) => (
                          <div key={`${sourceRef.sourceFingerprint}-${sourceRef.sourceIndex}-${sourceIndex}`} className="rounded-xl border border-slate-200 bg-white p-3 text-[10px] leading-5 text-slate-600">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="rounded-full bg-teal-50 px-2 py-0.5 font-semibold text-teal-800">
                                {SMART_TASK_SOURCE_LABELS[sourceRef.sourceType]}
                              </span>
                              <strong className="text-slate-700">{sourceRef.sourceTitle}</strong>
                            </div>
                            <dl className="mt-2 grid grid-cols-[58px_1fr] gap-x-2">
                              <dt className="text-slate-400">来源 ID</dt>
                              <dd className="break-all">{sourceRef.sourceId || '未提供'}</dd>
                              <dt className="text-slate-400">原文行号</dt>
                              <dd>第 {sourceRef.sourceStartLine}–{sourceRef.sourceEndLine} 行</dd>
                              <dt className="text-slate-400">来源摘要</dt>
                              <dd>{conciseSourceSummary(sourceRef.sourceExcerpt)}</dd>
                              <dt className="text-slate-400">摘要 ID</dt>
                              <dd className="break-all font-mono">{sourceRef.sourceFingerprint}</dd>
                            </dl>
                            <div className="mt-2 rounded-lg bg-slate-50 px-2.5 py-2">
                              <p className="mb-1 font-semibold text-slate-400">原文片段</p>
                              <p className="whitespace-pre-wrap text-slate-600">{sourceRef.sourceExcerpt || '无可显示片段'}</p>
                            </div>
                          </div>
                        ))}
                      </div>
                    </details>
                  </article>
                );
              })}
            </div>
          )}
        </div>
      </main>

      <footer className="z-10 flex min-h-16 shrink-0 items-center justify-between gap-4 border-t border-slate-200 bg-white/95 px-5 py-3 shadow-[0_-8px_24px_rgba(15,23,42,0.05)] backdrop-blur-xl">
        <div className="min-w-0 text-[11px] text-slate-500">
          <p>候选 {rows.length} 条 · 已选择 {selectedIds.length} 条 · 当前只在内存中编辑，不会写入任务库</p>
          <p className="mt-0.5 text-amber-700">{SMART_TASK_DOMAIN_CONTRACT_LABEL}，正式导入暂未开放</p>
        </div>
        <button
          type="button"
          disabled
          aria-disabled="true"
          data-write-gate={SMART_TASK_WRITE_GATE}
          title="Task Domain Contract v1 尚未冻结，正式导入暂未开放"
          className="flex shrink-0 cursor-not-allowed items-center gap-2 rounded-xl bg-slate-300 px-5 py-2.5 text-[12px] font-bold text-white opacity-80"
        >
          <LockKeyhole size={15} />
          确认并导入（合同锁定）
        </button>
      </footer>
    </section>
  );
}
