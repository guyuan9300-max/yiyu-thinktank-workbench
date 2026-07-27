import {
  parseBatchTasks,
  type ParsedBatchTask,
  type SmartTaskDocumentField,
} from './batchTaskParse.js';

export interface SmartTaskDocumentContext {
  defaultYear?: number;
  /** 模型输出必须完整遵守后端冻结的十二字段顺序。旧文档默认不启用此门。 */
  requireTwelveFields?: boolean;
}

export type SmartTaskDocumentIssueCode =
  | 'no_tasks'
  | 'missing_title'
  | 'missing_date'
  | 'invalid_range'
  | 'missing_fields'
  | 'ambiguous_client_project';

export interface SmartTaskDocumentIssue {
  code: SmartTaskDocumentIssueCode;
  rowIndex: number | null;
  localId: string | null;
  message: string;
}

export interface SmartTaskDocumentInspection {
  rows: ParsedBatchTask[];
  issues: SmartTaskDocumentIssue[];
}

function displayPriority(priority: ParsedBatchTask['priority']): string {
  if (priority === 'high') return '高';
  if (priority === 'low') return '低';
  if (priority === 'normal') return '普通';
  return '';
}

export const SMART_TASK_DOCUMENT_FIELDS: ReadonlyArray<{
  field: SmartTaskDocumentField;
  label: string;
}> = [
  { field: 'title', label: '标题' },
  { field: 'background', label: '任务背景' },
  { field: 'owner', label: '负责人' },
  { field: 'collaborators', label: '协作者' },
  { field: 'startDate', label: '开始日期' },
  { field: 'dueDate', label: '截止日期' },
  { field: 'priority', label: '优先级' },
  { field: 'client', label: '客户' },
  { field: 'project', label: '项目' },
  { field: 'eventLine', label: '事件线' },
  { field: 'departmentPlan', label: '部门计划' },
  { field: 'sourceMaterial', label: '来源材料' },
];

function formatRow(row: ParsedBatchTask, index: number): string {
  return [
    `## 任务 ${index + 1}`,
    `标题：${row.title}`,
    `任务背景：${row.desc}`,
    `负责人：${row.ownerName || ''}`,
    `协作者：${row.collaboratorNames.join('、')}`,
    `开始日期：${row.startDate || ''}`,
    `截止日期：${row.dueDate || ''}`,
    `优先级：${displayPriority(row.priority)}`,
    `客户：${row.clientName || ''}`,
    `项目：${row.projectName || ''}`,
    `事件线：${row.eventLineName || ''}`,
    `部门计划：${row.departmentPlanName || ''}`,
    `来源材料：${row.sourceMaterial || ''}`,
  ].join('\n');
}

export function blankSmartTaskDocument(): string {
  return [
    '## 任务 1',
    ...SMART_TASK_DOCUMENT_FIELDS.map(({ label }) => `${label}：`),
  ].join('\n');
}

/**
 * 把 AI 已整理的标签清单统一成一张连续文档；无法可靠拆分时保留原文，避免静默改写。
 */
export function buildSmartTaskDocument(
  sourceContent: string,
  context: SmartTaskDocumentContext = {},
): string {
  const source = sourceContent.trim();
  if (!source) return blankSmartTaskDocument();
  const rows = parseBatchTasks(source, context.defaultYear);
  if (rows.length === 0) return source;
  return rows.map((row, index) => formatRow(row, index)).join('\n\n');
}

export function inspectSmartTaskDocument(
  content: string,
  context: SmartTaskDocumentContext = {},
): SmartTaskDocumentInspection {
  const rows = parseBatchTasks(content, context.defaultYear);
  const issues: SmartTaskDocumentIssue[] = [];
  if (rows.length === 0) {
    issues.push({
      code: 'no_tasks',
      rowIndex: null,
      localId: null,
      message: '没有识别到任务。请按十二字段模板编辑，客户与项目必须分别填写。',
    });
    return { rows, issues };
  }

  rows.forEach((row, index) => {
    const rowNumber = index + 1;
    if (!row.title.trim()) {
      issues.push({ code: 'missing_title', rowIndex: index, localId: row.localId, message: `第 ${rowNumber} 条任务缺少标题。` });
    }
    if (!row.dueDate) {
      issues.push({ code: 'missing_date', rowIndex: index, localId: row.localId, message: `第 ${rowNumber} 条任务缺少有效截止日期。` });
    }
    if (row.startDate && row.dueDate && row.dueDate < row.startDate) {
      issues.push({ code: 'invalid_range', rowIndex: index, localId: row.localId, message: `第 ${rowNumber} 条任务的截止日期早于开始日期。` });
    }
    if (row.ambiguousScopeName) {
      issues.push({
        code: 'ambiguous_client_project',
        rowIndex: index,
        localId: row.localId,
        message: `第 ${rowNumber} 条任务使用了含糊的“客户/项目”字段，请分别确认客户与项目。`,
      });
    }
    if (context.requireTwelveFields) {
      const present = new Set(row.presentFields || []);
      const missingLabels = SMART_TASK_DOCUMENT_FIELDS
        .filter(({ field }) => !present.has(field))
        .map(({ label }) => label);
      if (missingLabels.length > 0) {
        issues.push({
          code: 'missing_fields',
          rowIndex: index,
          localId: row.localId,
          message: `第 ${rowNumber} 条任务缺少十二字段标签：${missingLabels.join('、')}。`,
        });
      }
    }
  });
  return { rows, issues };
}
