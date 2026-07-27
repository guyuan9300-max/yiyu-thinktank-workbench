import type { ParsedBatchTask } from '../../shared/batchTaskParse.js';
import type { DataCenterContextConsumerResult } from '../../shared/dataCenterContextSnapshot.js';
import {
  resolveBatchTask,
  type BatchDirectories,
  type ResolvedBatchTask,
} from './batchTaskResolve.js';
import {
  buildTaskScheduleFromStartEnd,
  type TaskScheduleUpdates,
} from './taskTimeline.js';

export type SmartTaskImportBlockingIssueCode =
  | 'missing_title'
  | 'missing_date'
  | 'client_mismatch'
  | 'client_unresolved'
  | 'owner_unresolved'
  | 'owner_missing'
  | 'data_center_write_locked';

export interface SmartTaskImportBlockingIssue {
  code: SmartTaskImportBlockingIssueCode;
  message: string;
}

export interface SmartTaskImportPlanContext {
  clientContextId?: string | null;
  clientContextName?: string | null;
  currentUserId: string | null;
  currentOwnerName: string;
  /** 一旦使用 DCCS 补全，正式 Task Domain 回执前必须消费其写入门。 */
  dataCenterContextView?: DataCenterContextConsumerResult;
}

export interface SmartTaskImportPlanItem {
  row: ParsedBatchTask;
  resolved: ResolvedBatchTask;
  clientId: string | null;
  ownerId: string | null;
  ownerName: string;
  collaboratorIds: string[];
  blockingIssues: SmartTaskImportBlockingIssue[];
}

export interface SmartTaskImportPlan {
  items: SmartTaskImportPlanItem[];
  blockingIssues: SmartTaskImportBlockingIssue[];
}

export interface SmartTaskScheduleFields extends TaskScheduleUpdates {
  ddl: string;
}

function normalizeStrictName(value: string | null | undefined): string {
  return (value || '').trim().toLocaleLowerCase().replace(/\s+/g, '');
}

export function buildSmartTaskScheduleFields(row: ParsedBatchTask): SmartTaskScheduleFields {
  const deadlineDate = row.dueDate || row.endDate || row.startDate || null;
  const scheduleStartDate = row.startDate || deadlineDate || '';
  const isRange = Boolean(deadlineDate && scheduleStartDate && deadlineDate !== scheduleStartDate);
  const schedule = buildTaskScheduleFromStartEnd({
    startDate: scheduleStartDate,
    startTime: row.dueTime || (isRange ? '09:00' : ''),
    endDate: isRange ? deadlineDate || '' : '',
    endTime: isRange ? '18:00' : '',
  });
  if (!isRange) {
    return {
      ...schedule,
      dueDate: deadlineDate,
      deadlineAt: deadlineDate,
      ddl: deadlineDate || '待确认',
    };
  }
  return {
    ...schedule,
    dueDate: deadlineDate,
    deadlineAt: deadlineDate,
    ddl: deadlineDate || '待确认',
  };
}

export function buildSmartTaskImportPlan(
  rows: ParsedBatchTask[],
  directories: BatchDirectories,
  context: SmartTaskImportPlanContext,
): SmartTaskImportPlan {
  const dataCenterWriteLocked = Boolean(
    context.dataCenterContextView && !context.dataCenterContextView.canCommit,
  );
  const items = rows.filter((row) => row.include).map((row, index) => {
    // DCCS 模式禁止再走旧的“名称→编号”目录匹配旁路。当前正式写入合同未冻结，
    // 所以既不采用名称推断结果，也不把只读提案包装成可提交任务。
    const resolved: ResolvedBatchTask = dataCenterWriteLocked
      ? {
          parsed: row,
          clientId: null,
          clientMatched: null,
          eventLineId: null,
          eventLineUnmatchedName: row.eventLineName || null,
          ownerId: null,
          ownerMatched: null,
          collaborators: [],
          unmatchedPeople: [],
        }
      : resolveBatchTask(row, directories);
    const blockingIssues: SmartTaskImportBlockingIssue[] = [];
    const rowNumber = index + 1;
    const lockedClientName = normalizeStrictName(context.clientContextName);
    const rowClientName = normalizeStrictName(row.clientName);

    if (dataCenterWriteLocked) {
      blockingIssues.push({
        code: 'data_center_write_locked',
        message: `第 ${rowNumber} 条任务使用了数据中心补全；正式任务写入合同尚未解锁，当前只能编辑和确认。`,
      });
    }

    if (!row.title.trim()) {
      blockingIssues.push({ code: 'missing_title', message: `第 ${rowNumber} 条任务缺少标题。` });
    }
    if (!row.dueDate) {
      blockingIssues.push({ code: 'missing_date', message: `第 ${rowNumber} 条任务缺少有效截止日期。` });
    }
    if (lockedClientName && rowClientName && rowClientName !== lockedClientName) {
      blockingIssues.push({
        code: 'client_mismatch',
        message: `第 ${rowNumber} 条任务的客户“${row.clientName}”与当前客户“${context.clientContextName}”不一致。`,
      });
    }

    const clientId = dataCenterWriteLocked ? null : (context.clientContextId || resolved.clientId);
    if (!clientId) {
      blockingIssues.push({
        code: 'client_unresolved',
        message: `第 ${rowNumber} 条任务没有匹配到客户，请使用系统中的准确客户名称。`,
      });
    }

    let ownerId = dataCenterWriteLocked ? null : resolved.ownerId;
    let ownerName = dataCenterWriteLocked ? '' : (resolved.ownerMatched || '');
    if (row.ownerName && !ownerId) {
      blockingIssues.push({
        code: 'owner_unresolved',
        message: `第 ${rowNumber} 条任务的负责人“${row.ownerName}”无法精确识别；系统不会改派给发起人。`,
      });
    } else if (!row.ownerName) {
      ownerId = null;
      ownerName = '';
      blockingIssues.push({
        code: 'owner_missing',
        message: `第 ${rowNumber} 条任务缺少负责人；确认前不会默认指派给发起人。`,
      });
    }

    const collaboratorIds = dataCenterWriteLocked ? [] : Array.from(new Set([
      ownerId,
      ...resolved.collaborators.map((collaborator) => collaborator.id),
    ].filter(Boolean) as string[]));

    return {
      row,
      resolved,
      clientId,
      ownerId,
      ownerName,
      collaboratorIds,
      blockingIssues,
    };
  });

  return {
    items,
    blockingIssues: items.flatMap((item) => item.blockingIssues),
  };
}
