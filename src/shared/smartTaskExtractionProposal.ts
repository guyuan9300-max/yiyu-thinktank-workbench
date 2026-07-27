import {
  assertiveSmartTaskDateText,
  isCertainSmartTaskCollaboratorAssignment,
  isCertainSmartTaskOwnerValue,
  isCertainSmartTaskSingletonValue,
  isCertainSmartTaskTitleValue,
  normalizeSmartTaskStructuredLine,
  smartTaskSourceContextIsAssertive,
  smartTaskSourceLimitError,
  sourceFingerprint,
  SMART_TASK_MAX_SOURCE_CONTENT_LENGTH,
  SMART_TASK_MAX_SOURCE_LINES,
  type SmartTaskDraft,
  type SmartTaskDraftRow,
  type SmartTaskPriority,
  type SmartTaskSourceInput,
  type SmartTaskSourceRef,
} from './smartTaskDraft.js';

export const SMART_TASK_EXTRACTION_SCHEMA_VERSION = 'task07-extraction-proposal-v0.2' as const;

export type SmartTaskProposalField =
  | 'title'
  | 'background'
  | 'ownerName'
  | 'collaboratorNames'
  | 'startDate'
  | 'dueDate'
  | 'priority'
  | 'clientName'
  | 'projectName'
  | 'eventLineName'
  | 'departmentPlanName';

export type SmartTaskProposalBasis = 'explicit' | 'inferred' | 'unknown';
export type SmartTaskProposalValue = string | string[] | null;

export interface SmartTaskFieldEvidence {
  sourceStartLine: number;
  sourceEndLine: number;
  exactQuote: string;
}

export interface SmartTaskFieldProposal {
  basis: SmartTaskProposalBasis;
  value: SmartTaskProposalValue;
  evidence: SmartTaskFieldEvidence[];
  confidence?: number | null;
}

export interface SmartTaskExtractionCandidate {
  candidateKey: string;
  fields: Partial<Record<SmartTaskProposalField, SmartTaskFieldProposal>>;
}

export interface SmartTaskExtractionProposal {
  schemaVersion: typeof SMART_TASK_EXTRACTION_SCHEMA_VERSION;
  sourceFingerprint: string;
  candidates: SmartTaskExtractionCandidate[];
  omittedCandidateCount?: number;
}

export type SmartTaskExtractionErrorCode =
  | 'invalid_envelope'
  | 'unsupported_property'
  | 'unsupported_schema_version'
  | 'source_mismatch'
  | 'candidate_limit_exceeded'
  | 'resource_limit_exceeded'
  | 'invalid_candidate_key'
  | 'duplicate_candidate_key'
  | 'invalid_field_proposal'
  | 'invalid_field_value'
  | 'unknown_field_has_value'
  | 'missing_evidence'
  | 'invalid_evidence_range'
  | 'evidence_quote_mismatch'
  | 'evidence_value_mismatch'
  | 'invalid_date_range'
  | 'title_not_explicit';

export interface SmartTaskExtractionError {
  code: SmartTaskExtractionErrorCode;
  message: string;
  candidateKey?: string;
  field?: SmartTaskProposalField;
}

export interface SmartTaskExtractionSuggestion {
  candidateKey: string;
  field: SmartTaskProposalField;
  value: string | string[];
  confidence: number | null;
}

export interface SmartTaskExtractionDraftResult {
  ok: boolean;
  draft: SmartTaskDraft | null;
  errors: SmartTaskExtractionError[];
  suggestions: SmartTaskExtractionSuggestion[];
  fieldEvidence: Record<string, Partial<Record<SmartTaskProposalField, SmartTaskFieldEvidence[]>>>;
}

const PROPOSAL_KEYS = new Set(['schemaVersion', 'sourceFingerprint', 'candidates', 'omittedCandidateCount']);
const CANDIDATE_KEYS = new Set(['candidateKey', 'fields']);
const FIELD_PROPOSAL_KEYS = new Set(['basis', 'value', 'evidence', 'confidence']);
const EVIDENCE_KEYS = new Set(['sourceStartLine', 'sourceEndLine', 'exactQuote']);
const FIELD_NAMES: SmartTaskProposalField[] = [
  'title',
  'background',
  'ownerName',
  'collaboratorNames',
  'startDate',
  'dueDate',
  'priority',
  'clientName',
  'projectName',
  'eventLineName',
  'departmentPlanName',
];
const FIELD_NAME_SET = new Set<string>(FIELD_NAMES);
const MAX_EVIDENCE_PER_FIELD = 10;

const PLACEHOLDER_VALUE = /^(?:待定|待确认|待选择|待选|未知|未定|未确定|未指定|暂无|无|空|none|unknown|tbd|n\/?a|null)$/i;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function unsupportedKeys(value: Record<string, unknown>, allowed: Set<string>): string[] {
  return Object.keys(value).filter((key) => !allowed.has(key));
}

function hasUnknownValue(value: unknown): boolean {
  return value !== null && value !== undefined;
}

function validIsoDate(value: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const [year, month, day] = value.split('-').map(Number);
  const date = new Date(Date.UTC(year, month - 1, day));
  return date.getUTCFullYear() === year
    && date.getUTCMonth() === month - 1
    && date.getUTCDate() === day;
}

function validFieldValue(field: SmartTaskProposalField, value: unknown): boolean {
  if (field === 'collaboratorNames') {
    return Array.isArray(value)
      && value.length > 0
      && value.length <= 50
      && value.every((item) => (
        typeof item === 'string'
        && Boolean(item.trim())
        && item.length <= 200
        && !PLACEHOLDER_VALUE.test(item.trim())
        && isCertainSmartTaskCollaboratorAssignment(item)
        && !/[\u0000\r\n]/.test(item)
      ));
  }
  if (typeof value !== 'string') return false;
  if (field === 'priority') return ['low', 'normal', 'high'].includes(value);
  if (field === 'startDate' || field === 'dueDate') return validIsoDate(value);
  const trimmed = value.trim();
  if (!trimmed || /\u0000/.test(value)) return false;
  if (field !== 'background' && /[\r\n]/.test(value)) return false;
  if (field === 'title') {
    return value.length <= 300
      && !PLACEHOLDER_VALUE.test(trimmed)
      && isCertainSmartTaskTitleValue(trimmed);
  }
  if (field === 'background') return value.length <= 4_000;
  if (field === 'ownerName') {
    return value.length <= 300
      && !PLACEHOLDER_VALUE.test(trimmed)
      && isCertainSmartTaskOwnerValue(trimmed);
  }
  return value.length <= 300
    && !PLACEHOLDER_VALUE.test(trimmed)
    && isCertainSmartTaskSingletonValue(trimmed);
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function dateValuePattern(value: string): string {
  const [year, month, day] = value.split('-').map(Number);
  return `(?:${year}(?:[-/]0?${month}[-/]0?${day}|年0?${month}月0?${day}日?)|0?${month}/0?${day}/${year})(?!\\d)`;
}

function labeledScalarAppearsInQuote(
  field: SmartTaskProposalField,
  value: string,
  quote: string,
): boolean {
  const normalizedQuote = quote
    .split('\n')
    .map((line) => normalizeSmartTaskStructuredLine(line))
    .join('\n');
  const labels: Partial<Record<SmartTaskProposalField, string>> = {
    title: '(?:任务|待办|行动项|标题|task|todo|action\\s*item)',
    ownerName: '(?:负责人|责任人|执行人|经办人|主责人|人员|assignee|owner)',
    collaboratorNames: '(?:协作者|协作人|参与人|配合人|collaborators?|participants?)',
    clientName: '(?:客户|client)',
    projectName: '(?:项目|project)',
    eventLineName: '(?:事件线|时间线|event\\s*line|timeline)',
    departmentPlanName: '(?:部门计划|department\\s*plan)',
  };
  const label = labels[field];
  if (!label) return quote.includes(value.trim());
  const escapedValue = escapeRegExp(value.trim());
  if (field === 'collaboratorNames') {
    const match = normalizedQuote.match(new RegExp(
      `^\\s*${label}\\s*[：:=]\\s*(.+?)\\s*[。.!！]?\\s*$`,
      'iu',
    ));
    if (!match) return false;
    const assignment = match[1].replace(/[。.!！]\s*$/, '').trim();
    if (!isCertainSmartTaskCollaboratorAssignment(assignment)) return false;
    return assignment
      .split(/[、,，;；/]/)
      .map((item) => item.trim())
      .some((item) => item === value.trim());
  }
  const labeledValue = new RegExp(
    `^\\s*${label}\\s*[：:=]\\s*${escapedValue}\\s*[。.!！]?\\s*$`,
    'iu',
  );
  if (labeledValue.test(normalizedQuote)) return true;
  if (field !== 'title') return false;
  return quote.split('\n').some((line) => (
    /^\s*(?:[-*•]|•|\d+[.)、])\s*/.test(line)
    && new RegExp(`^\\s*(?:[-*•]|•|\\d+[.)、])\\s*${escapedValue}\\s*[。.!！]?$`, 'iu').test(line)
  ));
}

function titleAssignmentIsCancelled(value: string, quote: string): boolean {
  const escapedValue = escapeRegExp(value.trim());
  return new RegExp(
    `(?:取消|撤销|作废|废止|终止|停止)\\s*(?:任务|待办|行动项)\\s*[：:=]\\s*${escapedValue}|(?:任务|待办|行动项|标题)\\s*[：:=]\\s*${escapedValue}.{0,30}(?:已取消|已撤销|已作废|已废止|已终止|已停止|不再执行|不再推进)|\\b(?:cancelled|canceled|withdrawn|voided|stopped)\\s+(?:task|todo|action\\s*item)\\s*[：:=]\\s*${escapedValue}|(?:task|todo|action\\s*item)\\s*[：:=]\\s*${escapedValue}.{0,40}\\b(?:is\\s+)?(?:cancelled|canceled|withdrawn|voided|no\\s+longer\\s+(?:active|required|needed))\\b`,
    'iu',
  ).test(quote);
}

function scalarAssignmentIsNegatedOrCancelled(value: string, quote: string): boolean {
  const escapedValue = escapeRegExp(value.trim());
  return new RegExp(
    `(?:不是|并非|不再是|不属于|不要(?:设|定|选)?为?|无需(?:设|定|选)?为?|勿(?:设|定|选)?为?|非)\\s*${escapedValue}|${escapedValue}.{0,32}(?:已取消(?:关联|绑定)?|已撤销(?:关联|绑定)?|已解除(?:关联|绑定)?|已删除(?:关联|绑定)?|已作废|已废止|已失效|不再(?:有效|适用|生效|关联|绑定|负责|参与))|(?:取消|撤销|解除|删除)\\s*(?:关联|绑定|负责人|协作者|参与人)?.{0,24}${escapedValue}|\\b(?:not|no\\s+longer)\\s+${escapedValue}\\b|${escapedValue}.{0,40}\\b(?:is\\s+)?(?:cancelled|canceled|withdrawn|voided|invalid|unlinked|removed|no\\s+longer\\s+(?:valid|active|assigned|linked))\\b`,
    'iu',
  ).test(quote);
}

function dateEvidenceSupportsField(
  field: 'startDate' | 'dueDate',
  value: string,
  quote: string,
): boolean {
  const normalizedQuote = quote
    .split('\n')
    .map((line) => normalizeSmartTaskStructuredLine(line))
    .join('\n');
  if (!assertiveSmartTaskDateText(normalizedQuote)) return false;
  const date = dateValuePattern(value);
  const negatedOrCancelled = new RegExp(
    `(?:不要|无需|无须|不用|不必|不应|不得|不再|勿|取消|撤销|作废|废止).{0,40}${date}|${date}.{0,40}(?:已?取消|已?撤销|已?作废|已?废止|已?失效|不再(?:有效|适用|生效))|(?:改为|调整为|变更为|延期至|提前至|顺延至|推迟到).{0,40}${date}|${date}.{0,40}(?:改为|调整为|变更为|延期|提前|顺延|推迟)|\\b(?:do\\s+not|don't|not\\s+required\\s+to|cancel(?:led|ed)?|withdrawn|voided|rescheduled|changed|moved|postponed)\\b.{0,40}${date}|${date}.{0,40}\\b(?:cancelled|canceled|withdrawn|voided|invalid|rescheduled|changed|moved|postponed|no\\s+longer\\s+(?:valid|active|applicable))\\b`,
    'i',
  );
  if (negatedOrCancelled.test(normalizedQuote)) return false;
  const label = field === 'startDate'
    ? '(?:开始(?:日期|时间)?|起始(?:日期|时间)?|start(?:\\s*(?:date|time))?)'
    : '(?:截止(?:日期|时间)?|到期(?:日期|时间)?|最晚(?:日期|时间)?|due(?:\\s*date)?|deadline)';
  return new RegExp(`^\\s*${label}\\s*[：:=]\\s*${date}\\s*[。.!！]?\\s*$`, 'i').test(normalizedQuote);
}

function classifyPriorityEvidence(quote: string): SmartTaskPriority | null {
  const priorities = new Set<SmartTaskPriority>();
  for (const rawLine of quote.split('\n')) {
    const line = normalizeSmartTaskStructuredLine(rawLine);
    if (/^优先级\s*[：:=]\s*高(?:优先级)?\s*[。.!！]?$|^紧急程度\s*[：:=]\s*紧急\s*[。.!！]?$/i.test(line)
      || /^priority\s*[：:=]\s*high(?:\s+priority)?\s*[.!]?$/i.test(line)) {
      priorities.add('high');
    } else if (/^优先级\s*[：:=]\s*(?:低(?:优先级)?|不紧急|非紧急)\s*[。.!！]?$/i.test(line)
      || /^priority\s*[：:=]\s*(?:low(?:\s+priority)?|not\s+urgent|non[-\s]?urgent)\s*[.!]?$/i.test(line)) {
      priorities.add('low');
    } else if (/^优先级\s*[：:=]\s*(?:普通|一般|中)(?:优先级)?\s*[。.!！]?$/i.test(line)
      || /^priority\s*[：:=]\s*(?:normal|medium)(?:\s+priority)?\s*[.!]?$/i.test(line)) {
      priorities.add('normal');
    }
  }
  return priorities.size === 1 ? [...priorities][0] : null;
}

function evidenceSupportsValue(
  field: SmartTaskProposalField,
  value: SmartTaskProposalValue,
  evidence: SmartTaskFieldEvidence[],
  sourceLines: string[],
): boolean {
  const evidenceWithContext = evidence.filter((item) => (
    field === 'background'
    || smartTaskSourceContextIsAssertive(sourceLines, item.sourceStartLine, field)
  ));
  const quotes = evidenceWithContext.map((item) => item.exactQuote);
  if (field === 'collaboratorNames') {
    return Array.isArray(value)
      && value.every((name) => quotes.some((quote) => (
        !scalarAssignmentIsNegatedOrCancelled(name, quote)
        && labeledScalarAppearsInQuote(field, name, quote)
      )));
  }
  if (typeof value !== 'string') return false;
  if (field === 'startDate' || field === 'dueDate') {
    return quotes.some((quote) => dateEvidenceSupportsField(field, value, quote));
  }
  if (field === 'priority') {
    return quotes.some((quote) => classifyPriorityEvidence(quote) === value);
  }
  if (field === 'background') {
    return quotes.some((quote) => quote.includes(value.trim()));
  }
  if (field === 'title') {
    return quotes.some((quote) => (
      !titleAssignmentIsCancelled(value, quote)
      && labeledScalarAppearsInQuote(field, value, quote)
    ));
  }
  return quotes.some((quote) => (
    !scalarAssignmentIsNegatedOrCancelled(value, quote)
    && labeledScalarAppearsInQuote(field, value, quote)
  ));
}

function exactSourceLines(content: string): string[] {
  return content.replace(/\r\n?/g, '\n').split('\n');
}

function validateEvidence(
  rawEvidence: unknown,
  sourceLines: string[],
  candidateKey: string,
  field: SmartTaskProposalField,
  errors: SmartTaskExtractionError[],
): SmartTaskFieldEvidence[] {
  if (!Array.isArray(rawEvidence)) {
    errors.push({ code: 'invalid_field_proposal', message: '字段证据必须是数组。', candidateKey, field });
    return [];
  }

  if (rawEvidence.length > MAX_EVIDENCE_PER_FIELD) {
    errors.push({
      code: 'resource_limit_exceeded',
      message: `单个字段最多接收 ${MAX_EVIDENCE_PER_FIELD} 条证据。`,
      candidateKey,
      field,
    });
  }

  const evidence: SmartTaskFieldEvidence[] = [];
  for (const rawItem of rawEvidence.slice(0, MAX_EVIDENCE_PER_FIELD)) {
    if (!isRecord(rawItem)) {
      errors.push({ code: 'invalid_field_proposal', message: '字段证据格式无效。', candidateKey, field });
      continue;
    }
    const extraKeys = unsupportedKeys(rawItem, EVIDENCE_KEYS);
    if (extraKeys.length > 0) {
      errors.push({
        code: 'unsupported_property',
        message: `字段证据包含不允许的属性：${extraKeys.join('、')}。`,
        candidateKey,
        field,
      });
    }
    const start = rawItem.sourceStartLine;
    const end = rawItem.sourceEndLine;
    const quote = rawItem.exactQuote;
    if (
      !Number.isInteger(start)
      || !Number.isInteger(end)
      || (start as number) < 1
      || (end as number) < (start as number)
      || (end as number) > sourceLines.length
    ) {
      errors.push({ code: 'invalid_evidence_range', message: '证据行号超出当前来源范围。', candidateKey, field });
      continue;
    }
    const evidenceLineSpan = (end as number) - (start as number) + 1;
    const maximumLineSpan = field === 'background' ? 5 : 1;
    const quoteLineSpan = typeof quote === 'string' ? exactSourceLines(quote).length : 0;
    if (evidenceLineSpan > maximumLineSpan || quoteLineSpan !== evidenceLineSpan) {
      errors.push({
        code: 'invalid_evidence_range',
        message: field === 'background'
          ? '背景证据必须精确引用且最多覆盖 5 行。'
          : '该字段证据必须精确引用单行原文。',
        candidateKey,
        field,
      });
      continue;
    }
    if (typeof quote !== 'string' || !quote.trim() || quote.length > 1_000) {
      errors.push({ code: 'invalid_field_proposal', message: '证据原文不能为空或超过 1000 字。', candidateKey, field });
      continue;
    }
    const sourceSlice = sourceLines.slice((start as number) - 1, end as number).join('\n');
    const normalizedQuote = quote.replace(/\r\n?/g, '\n');
    if (sourceSlice !== normalizedQuote) {
      errors.push({ code: 'evidence_quote_mismatch', message: '证据必须逐字等于所声明的完整来源行。', candidateKey, field });
      continue;
    }
    evidence.push({
      sourceStartLine: start as number,
      sourceEndLine: end as number,
      exactQuote: normalizedQuote,
    });
  }
  return evidence;
}

function sourceRefForCandidate(
  source: SmartTaskSourceInput,
  fingerprint: string,
  sourceLines: string[],
  sourceIndex: number,
  fieldEvidence: Partial<Record<SmartTaskProposalField, SmartTaskFieldEvidence[]>>,
): SmartTaskSourceRef {
  const allEvidence = Object.values(fieldEvidence).flatMap((items) => items || []);
  const startLine = Math.min(...allEvidence.map((item) => item.sourceStartLine));
  const endLine = Math.max(...allEvidence.map((item) => item.sourceEndLine));
  return {
    sourceType: source.sourceType,
    sourceId: source.sourceId?.trim() || null,
    sourceTitle: source.sourceTitle,
    sourceFingerprint: fingerprint,
    sourceExcerpt: sourceLines.slice(startLine - 1, endLine).join('\n'),
    sourceIndex,
    sourceStartLine: startLine,
    sourceEndLine: endLine,
  };
}

function explicitValue(
  fields: Partial<Record<SmartTaskProposalField, SmartTaskFieldProposal>>,
  field: SmartTaskProposalField,
): SmartTaskProposalValue {
  return fields[field]?.basis === 'explicit' ? fields[field]?.value ?? null : null;
}

/**
 * Validates a provider-neutral AI proposal and converts it to an in-memory draft.
 * It never resolves authoritative IDs, opens the write gate, or performs I/O.
 */
export function buildDraftFromExtractionProposal(
  source: SmartTaskSourceInput,
  rawProposal: unknown,
): SmartTaskExtractionDraftResult {
  const errors: SmartTaskExtractionError[] = [];
  const suggestions: SmartTaskExtractionSuggestion[] = [];
  const fieldEvidence: SmartTaskExtractionDraftResult['fieldEvidence'] = {};
  const sourceContent = source?.sourceContent;
  if (typeof sourceContent !== 'string') {
    return {
      ok: false,
      draft: null,
      errors: [{ code: 'invalid_envelope', message: '来源正文格式无效。' }],
      suggestions,
      fieldEvidence,
    };
  }
  if (smartTaskSourceLimitError(sourceContent)) {
    return {
      ok: false,
      draft: null,
      errors: [{
        code: 'resource_limit_exceeded',
        message: `单次来源最多 ${SMART_TASK_MAX_SOURCE_CONTENT_LENGTH} 字、${SMART_TASK_MAX_SOURCE_LINES} 行。`,
      }],
      suggestions,
      fieldEvidence,
    };
  }
  const sourceLines = exactSourceLines(sourceContent);
  const expectedFingerprint = sourceFingerprint(sourceContent);

  if (!isRecord(rawProposal)) {
    return {
      ok: false,
      draft: null,
      errors: [{ code: 'invalid_envelope', message: 'AI 提议必须是结构化对象。' }],
      suggestions,
      fieldEvidence,
    };
  }

  const proposalExtraKeys = unsupportedKeys(rawProposal, PROPOSAL_KEYS);
  if (proposalExtraKeys.length > 0) {
    errors.push({
      code: 'unsupported_property',
      message: `AI 提议包含不允许的属性：${proposalExtraKeys.join('、')}。`,
    });
  }
  if (rawProposal.schemaVersion !== SMART_TASK_EXTRACTION_SCHEMA_VERSION) {
    errors.push({ code: 'unsupported_schema_version', message: 'AI 提议版本不受支持。' });
  }
  if (rawProposal.sourceFingerprint !== expectedFingerprint) {
    errors.push({ code: 'source_mismatch', message: '来源已经变化，请基于最新内容重新生成候选。' });
  }
  if (!Array.isArray(rawProposal.candidates)) {
    errors.push({ code: 'invalid_envelope', message: 'AI 提议缺少候选任务数组。' });
  }
  if (
    rawProposal.omittedCandidateCount !== undefined
    && (!Number.isInteger(rawProposal.omittedCandidateCount) || (rawProposal.omittedCandidateCount as number) < 0)
  ) {
    errors.push({ code: 'invalid_envelope', message: '未载入候选数量格式无效。' });
  }

  const rawCandidates = Array.isArray(rawProposal.candidates) ? rawProposal.candidates : [];
  if (rawCandidates.length === 0) {
    errors.push({ code: 'invalid_envelope', message: 'AI 提议至少需要包含一条候选任务。' });
  }
  if (rawCandidates.length > 20) {
    errors.push({ code: 'candidate_limit_exceeded', message: '单次最多接收 20 条候选任务。' });
  }

  const candidateKeys = new Set<string>();
  const validatedCandidates: Array<{
    candidateKey: string;
    fields: Partial<Record<SmartTaskProposalField, SmartTaskFieldProposal>>;
  }> = [];

  rawCandidates.slice(0, 20).forEach((rawCandidate, candidateIndex) => {
    if (!isRecord(rawCandidate)) {
      errors.push({ code: 'invalid_envelope', message: `第 ${candidateIndex + 1} 条候选格式无效。` });
      return;
    }
    const candidateExtraKeys = unsupportedKeys(rawCandidate, CANDIDATE_KEYS);
    if (candidateExtraKeys.length > 0) {
      errors.push({
        code: 'unsupported_property',
        message: `候选包含不允许的属性：${candidateExtraKeys.join('、')}。`,
      });
    }
    const candidateKey = typeof rawCandidate.candidateKey === 'string' ? rawCandidate.candidateKey : '';
    if (!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$/.test(candidateKey)) {
      errors.push({ code: 'invalid_candidate_key', message: '候选键格式无效。', candidateKey: candidateKey || undefined });
    }
    if (candidateKeys.has(candidateKey)) {
      errors.push({ code: 'duplicate_candidate_key', message: '候选键必须唯一。', candidateKey });
    }
    candidateKeys.add(candidateKey);

    if (!isRecord(rawCandidate.fields)) {
      errors.push({ code: 'invalid_envelope', message: '候选缺少字段提议。', candidateKey });
      return;
    }
    const unknownFields = Object.keys(rawCandidate.fields).filter((field) => !FIELD_NAME_SET.has(field));
    if (unknownFields.length > 0) {
      errors.push({
        code: 'unsupported_property',
        message: `候选包含不允许的字段：${unknownFields.join('、')}。`,
        candidateKey,
      });
    }

    const validatedFields: Partial<Record<SmartTaskProposalField, SmartTaskFieldProposal>> = {};
    const evidenceForCandidate: Partial<Record<SmartTaskProposalField, SmartTaskFieldEvidence[]>> = {};
    for (const field of FIELD_NAMES) {
      const rawField = rawCandidate.fields[field];
      if (rawField === undefined) continue;
      if (!isRecord(rawField)) {
        errors.push({ code: 'invalid_field_proposal', message: '字段提议格式无效。', candidateKey, field });
        continue;
      }
      const fieldExtraKeys = unsupportedKeys(rawField, FIELD_PROPOSAL_KEYS);
      if (fieldExtraKeys.length > 0) {
        errors.push({
          code: 'unsupported_property',
          message: `字段提议包含不允许的属性：${fieldExtraKeys.join('、')}。`,
          candidateKey,
          field,
        });
      }
      const basis = rawField.basis;
      if (basis !== 'explicit' && basis !== 'inferred' && basis !== 'unknown') {
        errors.push({ code: 'invalid_field_proposal', message: '字段依据类型无效。', candidateKey, field });
        continue;
      }
      const evidence = validateEvidence(rawField.evidence, sourceLines, candidateKey, field, errors);
      if (basis === 'unknown') {
        if (hasUnknownValue(rawField.value)) {
          errors.push({ code: 'unknown_field_has_value', message: '未知字段不得携带猜测值。', candidateKey, field });
        }
        if (evidence.length > 0) {
          errors.push({ code: 'invalid_field_proposal', message: '未知字段不应声明确定证据。', candidateKey, field });
        }
      } else {
        if (!validFieldValue(field, rawField.value)) {
          errors.push({ code: 'invalid_field_value', message: '字段值格式无效。', candidateKey, field });
        }
        if (evidence.length === 0) {
          errors.push({ code: 'missing_evidence', message: '明确值或推断值必须附带来源证据。', candidateKey, field });
        } else if (
          basis === 'explicit'
          && validFieldValue(field, rawField.value)
          && !evidenceSupportsValue(field, rawField.value as SmartTaskProposalValue, evidence, sourceLines)
        ) {
          errors.push({
            code: 'evidence_value_mismatch',
            message: '字段值没有被所引用的原文直接支持，应改为推断或待确认。',
            candidateKey,
            field,
          });
        }
      }
      const confidence = rawField.confidence;
      if (
        confidence !== undefined
        && confidence !== null
        && (
          typeof confidence !== 'number'
          || !Number.isFinite(confidence)
          || confidence < 0
          || confidence > 1
        )
      ) {
        errors.push({ code: 'invalid_field_proposal', message: '置信度必须在 0 到 1 之间。', candidateKey, field });
      }
      const normalizedConfidence = typeof confidence === 'number' && Number.isFinite(confidence)
        ? confidence
        : null;
      validatedFields[field] = {
        basis,
        value: rawField.value as SmartTaskProposalValue,
        evidence,
        confidence: normalizedConfidence,
      };
      evidenceForCandidate[field] = evidence;
      if (basis === 'inferred' && validFieldValue(field, rawField.value)) {
        suggestions.push({
          candidateKey,
          field,
          value: rawField.value as string | string[],
          confidence: normalizedConfidence,
        });
      }
    }

    if (validatedFields.title?.basis !== 'explicit' || !validFieldValue('title', validatedFields.title.value)) {
      errors.push({ code: 'title_not_explicit', message: '候选任务必须有来自原文的明确标题。', candidateKey, field: 'title' });
    }
    const proposedStartDate = validatedFields.startDate?.basis !== 'unknown'
      && typeof validatedFields.startDate?.value === 'string'
      && validIsoDate(validatedFields.startDate.value)
      ? validatedFields.startDate.value
      : null;
    const proposedDueDate = validatedFields.dueDate?.basis !== 'unknown'
      && typeof validatedFields.dueDate?.value === 'string'
      && validIsoDate(validatedFields.dueDate.value)
      ? validatedFields.dueDate.value
      : null;
    if (proposedStartDate && proposedDueDate && proposedStartDate > proposedDueDate) {
      errors.push({
        code: 'invalid_date_range',
        message: '开始日期不得晚于截止日期。',
        candidateKey,
      });
    }
    fieldEvidence[candidateKey] = evidenceForCandidate;
    validatedCandidates.push({ candidateKey, fields: validatedFields });
  });

  if (errors.length > 0) {
    return { ok: false, draft: null, errors, suggestions, fieldEvidence };
  }

  const rows: SmartTaskDraftRow[] = validatedCandidates.map(({ candidateKey, fields }, index) => {
    const title = explicitValue(fields, 'title') as string;
    const background = explicitValue(fields, 'background');
    const collaboratorNames = explicitValue(fields, 'collaboratorNames');
    return {
      localId: `ai-proposal-${expectedFingerprint}-${candidateKey}`,
      title: title.trim(),
      background: typeof background === 'string' ? background : '',
      ownerName: explicitValue(fields, 'ownerName') as string | null,
      collaboratorNames: Array.isArray(collaboratorNames) ? [...collaboratorNames] : [],
      startDate: explicitValue(fields, 'startDate') as string | null,
      dueDate: explicitValue(fields, 'dueDate') as string | null,
      priority: explicitValue(fields, 'priority') as SmartTaskPriority | null,
      clientName: explicitValue(fields, 'clientName') as string | null,
      projectName: explicitValue(fields, 'projectName') as string | null,
      eventLineName: explicitValue(fields, 'eventLineName') as string | null,
      departmentPlanName: explicitValue(fields, 'departmentPlanName') as string | null,
      sourceRefs: [sourceRefForCandidate(
        source,
        expectedFingerprint,
        sourceLines,
        index,
        fieldEvidence[candidateKey] || {},
      )],
      mergeConflicts: [],
    };
  });

  return {
    ok: true,
    draft: {
      source: { ...source, sourceFingerprint: expectedFingerprint },
      rows,
      omittedCandidateCount: typeof rawProposal.omittedCandidateCount === 'number'
        ? rawProposal.omittedCandidateCount
        : 0,
      writeGate: 'contract_locked',
    },
    errors,
    suggestions,
    fieldEvidence,
  };
}
