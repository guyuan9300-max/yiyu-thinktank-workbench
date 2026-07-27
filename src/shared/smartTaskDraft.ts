export type SmartTaskSourceType =
  | 'ai_answer'
  | 'meeting_minutes'
  | 'monthly_plan'
  | 'smart_document'
  | 'pasted_list';

export type SmartTaskPriority = 'low' | 'normal' | 'high';
export type SmartTaskWriteGate = 'contract_locked';

/**
 * Smart Task 的正式写入门只允许从这里读取，避免前台组件各自声明并意外漂移。
 * 当前绑定的是唯一用户决定包；该决定包仍是 partial_contract_unfrozen，
 * 因而这里只能支持只读生成、编辑和预检，不能表示数据库写入已获授权。
 */
export const SMART_TASK_WRITE_GATE: SmartTaskWriteGate = 'contract_locked';
export const SMART_TASK_DOMAIN_CONTRACT_ID =
  'TASK-DOMAIN-USER-DECISIONS-v0.1.0-manifest-20260721';
export const SMART_TASK_DOMAIN_CONTRACT_LABEL = 'Task Domain 用户决定 v0.1.0（未冻结）';

export interface SmartTaskSourceInput {
  sourceType: SmartTaskSourceType;
  sourceId?: string | null;
  sourceTitle: string;
  sourceContent: string;
  clientContextName?: string | null;
}

export interface SmartTaskSourceRef {
  sourceType: SmartTaskSourceType;
  sourceId: string | null;
  sourceTitle: string;
  sourceFingerprint: string;
  sourceExcerpt: string;
  sourceIndex: number;
  sourceStartLine: number;
  sourceEndLine: number;
}

export type SmartTaskMergeConflictField =
  | 'title'
  | 'ownerName'
  | 'startDate'
  | 'dueDate'
  | 'priority'
  | 'clientName'
  | 'projectName'
  | 'eventLineName'
  | 'departmentPlanName';

export interface SmartTaskMergeConflict {
  field: SmartTaskMergeConflictField;
  label: string;
  values: string[];
}

export interface SmartTaskDraftRow {
  localId: string;
  title: string;
  background: string;
  ownerName: string | null;
  collaboratorNames: string[];
  startDate: string | null;
  dueDate: string | null;
  priority: SmartTaskPriority | null;
  clientName: string | null;
  projectName: string | null;
  eventLineName: string | null;
  departmentPlanName: string | null;
  sourceRefs: SmartTaskSourceRef[];
  mergeConflicts: SmartTaskMergeConflict[];
}

export interface SmartTaskDraft {
  source: SmartTaskSourceInput & { sourceFingerprint: string };
  rows: SmartTaskDraftRow[];
  omittedCandidateCount: number;
  writeGate: SmartTaskWriteGate;
}

export const SMART_TASK_SOURCE_LABELS: Record<SmartTaskSourceType, string> = {
  ai_answer: 'AI 回答',
  meeting_minutes: '会议纪要',
  monthly_plan: '月度计划',
  smart_document: '智能编辑文档',
  pasted_list: '粘贴任务清单',
};

export const SMART_TASK_WRITE_GATE_MESSAGE =
  '数据库写入合同尚未冻结：当前可完成候选生成、编辑、删除、合并和来源核对，但不会写入任务库。';

export const SMART_TASK_MAX_SOURCE_CONTENT_LENGTH = 500_000;
export const SMART_TASK_MAX_SOURCE_LINES = 20_000;

export function smartTaskSourceLimitError(content: string): string | null {
  if (content.length > SMART_TASK_MAX_SOURCE_CONTENT_LENGTH) {
    return `来源内容超过 ${SMART_TASK_MAX_SOURCE_CONTENT_LENGTH.toLocaleString('zh-CN')} 字，请拆分后再整理。`;
  }
  let lineCount = 1;
  for (let index = 0; index < content.length; index += 1) {
    if (content[index] === '\n') {
      lineCount += 1;
    } else if (content[index] === '\r') {
      lineCount += 1;
      if (content[index + 1] === '\n') index += 1;
    }
    if (lineCount > SMART_TASK_MAX_SOURCE_LINES) {
      return `来源内容超过 ${SMART_TASK_MAX_SOURCE_LINES.toLocaleString('zh-CN')} 行，请拆分后再整理。`;
    }
  }
  return null;
}

export function retainedSmartTaskSourceId(
  original: Pick<SmartTaskSourceInput, 'sourceType' | 'sourceId' | 'sourceTitle' | 'sourceContent'>,
  edited: Pick<SmartTaskSourceInput, 'sourceType' | 'sourceTitle' | 'sourceContent'>,
): string | null {
  if (original.sourceType !== edited.sourceType) return null;
  if (original.sourceTitle.trim() !== edited.sourceTitle.trim()) return null;
  // 来源归因必须比较规范化后的原文；32 位摘要只适合界面草稿标识，不能决定业务身份。
  if (normalizeContent(original.sourceContent) !== normalizeContent(edited.sourceContent)) return null;
  return original.sourceId?.trim() || null;
}

function normalizeContent(value: string): string {
  return (value || '')
    .replace(/\r\n?/g, '\n')
    .split('\n')
    .map((line) => line.trim().replace(/\s+/g, ' '))
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

/** FNV-1a：这里用于稳定草稿摘要，不承担加密或鉴权用途。 */
export function sourceFingerprint(content: string): string {
  const normalized = normalizeContent(content);
  let hash = 0x811c9dc5;
  for (let index = 0; index < normalized.length; index += 1) {
    hash ^= normalized.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return `fnv1a-${(hash >>> 0).toString(16).padStart(8, '0')}`;
}

function pad2(value: number): string {
  return String(value).padStart(2, '0');
}

function validIsoDate(year: number, month: number, day: number): string | null {
  const date = new Date(Date.UTC(year, month - 1, day));
  if (
    date.getUTCFullYear() !== year
    || date.getUTCMonth() !== month - 1
    || date.getUTCDate() !== day
  ) return null;
  return `${year}-${pad2(month)}-${pad2(day)}`;
}

function extractDates(value: string): string[] {
  const matches = [...value.matchAll(/(?<!\d)(?:(\d{4})[-\/\u5e74](\d{1,2})[-\/\u6708](\d{1,2})\u65e5?|(\d{1,2})\/(\d{1,2})\/(\d{4}))(?!\d)/g)];
  const dates = matches.map((match) => match[1]
    ? validIsoDate(Number(match[1]), Number(match[2]), Number(match[3]))
    : validIsoDate(Number(match[6]), Number(match[4]), Number(match[5])));
  return dates.filter((date): date is string => Boolean(date));
}

function extractDateRange(value: string): { startDate: string | null; dueDate: string | null } {
  const validDates = extractDates(value);
  return {
    // 单一日期只可解释为截止日；不能替用户猜测开始日。
    startDate: validDates.length >= 2 ? validDates[0] : null,
    dueDate: validDates[1] || validDates[0] || null,
  };
}

const UNCERTAIN_VALUE_CONTEXT = /[?？]|(?:暂定|待(?:最终|进一步)?确认|待定|候选|备选|建议|预计|可能|未定|未(?:最终)?确认|尚未确认|需(?:进一步)?确认|尚待确定|暂未确定|未确定|尚未确定|讨论|供讨论|草案|拟定)|^(?:不是|并非|不再是|不属于|不关联|无需|无须|不要|勿|取消|撤销|解除|删除|已取消)|(?:已改为|改为|调整为|变更为|已取消|现已取消|被取消|已经?撤销|已撤销|已作废|已删除|已失效|现已暂停|已搁置|不再(?:有效|适用|关联|负责|参与))|\b(?:tentative|tbd|to\s+be\s+confirmed|pending(?:\s+confirmation)?|unconfirmed|proposed|candidate|estimated|maybe|draft|discuss(?:ed|ing)?|cancelled|canceled|withdrawn|changed\s+to|no\s+longer)\b/i;

const ALTERNATIVE_VALUE_CONTEXT = /(?:二选一|多选一|还是|或者|或)|\b(?:or|either)\b/i;
const SINGLE_VALUE_SEPARATOR = /[/／、,，;；]/;

const NON_ASSERTIVE_DATE_CONTEXT = /[?？、]|(?:讨论(?:是否)?|是否|约|大约|左右|前后|原计划|原定|原为|原是|旧计划|曾计划|预计|建议|候选|可能|暂定|待(?:最终|进一步)?确认|待定|未定|未(?:最终)?确认|尚未确认|需(?:进一步)?确认|尚待确定|暂未确定|不要|无需|无须|不用|不应|不得|取消|撤销|作废|废止)|(?:已取消|现已取消|已撤销|已作废|已失效|不再有效|已改为|后改到|改为|改成|改到|调整为|调整到|变更为|延期|推迟|提前)|\b(?:tentative|pending(?:\s+confirmation)?|unconfirmed|proposed|candidate|estimated|approximately|maybe|discuss(?:ed|ing)?|whether|originally|formerly|cancelled|canceled|withdrawn|changed|rescheduled|postponed)\b/i;

const TERMINAL_TASK_TITLE_SUFFIX = /(?:^|[（(【]\s*|[,，;；]\s*|\s+)(?:(?:现已|已(?:经)?|被)?(?:取消|撤销|作废|废止|终止|失效|删除)|(?:现已|已)?暂停(?:执行)?|停止(?:执行|推进)?|暂不(?:推进|执行)|不再(?:执行|推进|需要)|无需(?:执行|再做)?|(?:已)?搁置|供讨论)\s*[）)】]?\s*$/i;
const OWNER_CONJUNCTION = /(?:和|与|及)|\band\b/i;

export function isCertainSmartTaskSingletonValue(value: string | undefined): boolean {
  const trimmed = value?.trim() || '';
  return Boolean(trimmed)
    && !UNCERTAIN_VALUE_CONTEXT.test(trimmed)
    && !ALTERNATIVE_VALUE_CONTEXT.test(trimmed)
    && !SINGLE_VALUE_SEPARATOR.test(trimmed);
}

export function isCertainSmartTaskCollaboratorAssignment(value: string | undefined): boolean {
  const trimmed = value?.trim() || '';
  return Boolean(trimmed)
    && !UNCERTAIN_VALUE_CONTEXT.test(trimmed)
    && !ALTERNATIVE_VALUE_CONTEXT.test(trimmed)
    && !OWNER_CONJUNCTION.test(trimmed);
}

export function isCertainSmartTaskOwnerValue(value: string | undefined): boolean {
  return isCertainSmartTaskSingletonValue(value)
    && !OWNER_CONJUNCTION.test(value?.trim() || '');
}

export function isCertainSmartTaskTitleValue(value: string | undefined): boolean {
  const trimmed = value?.trim() || '';
  if (!trimmed || /[?？]/.test(trimmed)) return false;
  if (/^(?:是否|能否|要不要|需不需要|是否需要)/.test(trimmed)) return false;
  if (/^(?:候选|备选|暂定|待确认|草案|拟定)(?:任务|事项|行动项)\s*[:：]/.test(trimmed)) return false;
  if (/(?:[（(【]\s*(?:暂定|待确认|待定|候选|备选|建议|预计|可能|未确定|草案|拟定)\s*[）)】]|[,，;；]\s*(?:暂定|待确认|待定|候选|备选|建议|预计|可能|未确定|草案|拟定))\s*$/.test(trimmed)) return false;
  if (/(?:\((?:tentative|tbd|proposed|candidate|estimated|draft)\)|[,;]\s*(?:tentative|tbd|proposed|candidate|estimated|draft))\s*$/i.test(trimmed)) return false;
  return !TERMINAL_TASK_TITLE_SUFFIX.test(trimmed);
}

export function assertiveSmartTaskDateText(value: string | undefined): string {
  const trimmed = value?.trim() || '';
  return trimmed && !NON_ASSERTIVE_DATE_CONTEXT.test(trimmed) && !UNCERTAIN_VALUE_CONTEXT.test(trimmed)
    ? trimmed
    : '';
}

export type SmartTaskCertaintyField =
  | 'title'
  | 'ownerName'
  | 'collaboratorNames'
  | 'startDate'
  | 'dueDate'
  | 'priority'
  | 'clientName'
  | 'projectName'
  | 'eventLineName'
  | 'departmentPlanName';

const CONTEXT_FIELD_LABELS: Record<SmartTaskCertaintyField, RegExp> = {
  title: /(?:任务|待办|行动项|标题)/i,
  ownerName: /(?:负责人|责任人|执行人|经办人|主责人|人员|owner|assignee)/i,
  collaboratorNames: /(?:协作者|协作人|参与人|配合人|collaborator|participant)/i,
  startDate: /(?:开始|起始|日期|时间|期限|排期|计划|start)/i,
  dueDate: /(?:截止|到期|最晚|日期|时间|期限|排期|计划|deadline|due)/i,
  priority: /(?:优先级|紧急程度|priority)/i,
  clientName: /(?:客户|归属|client)/i,
  projectName: /(?:项目|归属|project)/i,
  eventLineName: /(?:事件线|时间线|event\s*line|timeline)/i,
  departmentPlanName: /(?:部门计划|计划|department\s*plan)/i,
};

const NON_ASSERTIVE_SECTION = /(?:候选|备选|讨论|待(?:最终|进一步)?确认|待定|暂定|预计|可能|草案|拟定|尚待确定|暂未确定|变更前|原(?:定|计划|排期|负责人|责任人|人员|协作者|客户|项目|归属|事件线|部门计划|日期|时间)?|旧(?:计划|排期|负责人|责任人|人员|协作者|客户|项目|归属|事件线|部门计划|日期|时间)?|历史|取消|被取消|已经?(?:撤销|作废)|已撤销|已作废|已废止|已删除|已失效|停止(?:执行|推进)|无需(?:执行|再做)|暂不(?:执行|推进|安排)|暂缓|现已暂停|暂停|已搁置|搁置|仅供(?:讨论|参考)|不再执行|不再推进)|\b(?:candidate|proposed|tentative|pending(?:\s+confirmation)?|unconfirmed|draft|discussion|original|former|cancelled|canceled|withdrawn|voided|paused|suspended|stopped|not\s+required)\b/i;
const ASSERTIVE_SECTION = /(?:最终确认|已确认|正式确认|定稿|当前生效|现行有效)|\b(?:final|confirmed|approved|effective)\b/i;
const ALL_CERTAINTY_FIELDS = Object.keys(CONTEXT_FIELD_LABELS) as SmartTaskCertaintyField[];
const LABELED_CONTEXT_ASSIGNMENT = /^\s*(?:标题|任务|待办|行动项|背景|描述|说明|负责人|责任人|执行人|经办人|主责人|人员|协作者|协作人|参与人|配合人|开始日期|起始日期|截止日期|到期日期|日期|排期|优先级|紧急程度|客户\s*[\/／]\s*项目|客户或项目|客户|项目|归属|事件线|时间线|部门计划|task|todo|action\s*item|background|description|owner|assignee|collaborators?|participants?|start(?:\s*(?:date|time))?|due(?:\s*date)?|deadline|priority|client|project|event\s*line|timeline|department\s*plan)\s*[:：=]/i;

type SemanticSectionUpdate = {
  assertive: boolean;
  global: boolean;
  fields: SmartTaskCertaintyField[];
};

const STANDALONE_SECTION_TOKENS = /(?:待最终确认|待进一步确认|最终确认|正式确认|当前生效|现行有效|已确认|定稿|候选|备选|讨论|待确认|待定|暂定|预计|可能|草案|拟定|尚待确定|暂未确定|变更前|原|旧|历史|已经撤销|已经作废|已撤销|已作废|已废止|已删除|已失效|已取消|被取消|取消|停止执行|停止推进|无需执行|无需再做|暂不执行|暂不推进|暂不安排|暂缓|现已暂停|暂停|已搁置|搁置|仅供讨论|仅供参考|不再执行|不再推进|以下|下述|本次|本节|本|全部|均|为|的|后|现|但|且|和|与|同时|信息|如下|列表|清单|标题|任务|待办|行动项|事项|工作|安排|计划|负责人|责任人|执行人|经办人|主责人|人员|协作者|协作人|参与人|配合人|开始日期|起始日期|截止日期|到期日期|日期|时间|期限|排期|优先级|紧急程度|客户|项目|归属|事件线|时间线|部门计划)|\b(?:final|confirmed|approved|effective|candidate|proposed|tentative|pending|confirmation|unconfirmed|draft|discussion|original|former|cancelled|canceled|withdrawn|voided|paused|suspended|stopped|not|required|but|and|tasks?|todos?|action\s*items?|work|plans?|owners?|assignees?|collaborators?|participants?|dates?|deadlines?|priorit(?:y|ies)|clients?|projects?|event\s*lines?|timelines?|department\s*plans?)\b/giu;
const SECTION_NUMBER_PREFIX = /^(?:(?:第\s*[0-9一二三四五六七八九十百]+\s*(?:部分|章|节|项))|(?:[（(]\s*[0-9一二三四五六七八九十百]+\s*[）)])|(?:[0-9一二三四五六七八九十百]+\s*[.．、)]))\s*/;
const SECTION_BULLET_PREFIX = /^(?:[-*•])\s+/;

/**
 * 只移除结构化标签前的常见 Markdown/列表装饰，不改动业务值本身。
 * AI 回答、会议纪要和智能文档共用此入口，避免三套标签支持集漂移。
 */
export function normalizeSmartTaskStructuredLine(rawLine: string): string {
  let line = rawLine.trim();
  for (let iteration = 0; iteration < 4; iteration += 1) {
    const previous = line;
    line = line
      .replace(/^>\s?/, '')
      .replace(/^#{1,6}\s+/, '')
      .replace(SECTION_NUMBER_PREFIX, '')
      .replace(SECTION_BULLET_PREFIX, '')
      .trim()
      .replace(/^\*\*(.+)\*\*$/, '$1')
      .replace(/^__(.+)__$/, '$1')
      .replace(/^\*\*([^*\n]+)\*\*\s*([:：=])\s*/, '$1$2 ')
      .replace(/^__([^_\n]+)__\s*([:：=])\s*/, '$1$2 ')
      .replace(/^\*\*([^*\n]+[:：=])\*\*\s*/, '$1 ')
      .replace(/^__([^_\n]+[:：=])__\s*/, '$1 ')
      .trim();
    if (line === previous) break;
  }
  return line;
}

function normalizeSemanticHeading(rawLine: string): string {
  let line = normalizeSmartTaskStructuredLine(rawLine)
    .replace(/^#{1,6}\s*/, '')
    .replace(/\s*#{1,6}$/, '')
    .replace(SECTION_NUMBER_PREFIX, '')
    .replace(SECTION_BULLET_PREFIX, '')
    .trim();
  for (let iteration = 0; iteration < 2; iteration += 1) {
    const unwrapped = line
      .replace(/^\*\*(.+)\*\*$/, '$1')
      .replace(/^__(.+)__$/, '$1')
      .replace(/^【(.+)】$/, '$1')
      .replace(/^\[(.+)]$/, '$1')
      .trim();
    if (unwrapped === line) break;
    line = unwrapped;
  }
  return line
    .replace(SECTION_NUMBER_PREFIX, '')
    .replace(SECTION_BULLET_PREFIX, '')
    .trim();
}

function isStandaloneSemanticHeading(line: string): boolean {
  if (!line || /[。.!！?？,，;；]\s*$/.test(line)) return false;
  const residual = line
    .replace(STANDALONE_SECTION_TOKENS, '')
    .replace(/[\s:：/／()（）【】\[\]{}<>《》“”'"`·_—-]/g, '');
  return residual.length === 0;
}

function semanticSectionUpdate(rawLine: string): SemanticSectionUpdate | null {
  const raw = rawLine.trim();
  const line = normalizeSemanticHeading(raw);
  if (!line || line.length > 160) return null;
  if (LABELED_CONTEXT_ASSIGNMENT.test(line)) return null;

  // 冲突标题一律以非肯定语义优先，例如“最终确认但已取消”。
  const assertive = NON_ASSERTIVE_SECTION.test(line)
    ? false
    : ASSERTIVE_SECTION.test(line)
      ? true
      : null;
  if (assertive === null) return null;
  const headingLike = /[:：]\s*$/.test(line)
    || /(?:如下|列表|清单)\s*$/.test(line)
    || isStandaloneSemanticHeading(line);
  if (!headingLike) return null;

  const segments = line.split(/[，,；;、。]/).map((item) => item.trim()).filter(Boolean);
  const fields = ALL_CERTAINTY_FIELDS.filter((field) => (
    segments.some((segment) => CONTEXT_FIELD_LABELS[field].test(segment))
  ));
  const globalTaskContext = /(?:任务|待办|行动项|事项|清单|工作|安排|tasks?|todos?|action\s*items?|work)/i.test(line)
    || /^本(?:次|节)?计划/.test(line);
  return {
    assertive,
    global: globalTaskContext || fields.length === 0,
    fields,
  };
}

function isSemanticSectionHeading(line: string): boolean {
  return semanticSectionUpdate(line) !== null;
}

type SemanticContextIndex = Record<SmartTaskCertaintyField, boolean[]>;
const semanticContextCache = new WeakMap<string[], SemanticContextIndex>();

function buildSemanticContextIndex(sourceLines: string[]): SemanticContextIndex {
  const cached = semanticContextCache.get(sourceLines);
  if (cached) return cached;
  const index = Object.fromEntries(
    ALL_CERTAINTY_FIELDS.map((field) => [field, [] as boolean[]]),
  ) as SemanticContextIndex;
  let globalState = true;
  const fieldStates = new Map<SmartTaskCertaintyField, boolean>();

  sourceLines.forEach((line, lineIndex) => {
    for (const field of ALL_CERTAINTY_FIELDS) {
      index[field][lineIndex] = fieldStates.get(field) ?? globalState;
    }
    const update = semanticSectionUpdate(line);
    if (!update) return;
    if (update.global) {
      globalState = update.assertive;
      fieldStates.clear();
      return;
    }
    for (const field of update.fields) fieldStates.set(field, update.assertive);
  });
  semanticContextCache.set(sourceLines, index);
  return index;
}

/**
 * 语义段落状态持续到下一个明确段落标题；字段级标题只改变对应字段。
 * 状态索引一次线性构建，避免长会议纪要按候选反复回扫。
 */
export function smartTaskSourceContextIsAssertive(
  sourceLines: string[],
  sourceLine: number,
  field: SmartTaskCertaintyField,
): boolean {
  const lineIndex = Math.max(0, Math.min(sourceLines.length - 1, sourceLine - 1));
  return buildSemanticContextIndex(sourceLines)[field][lineIndex] ?? true;
}

function certainStructuredValue(value: string | undefined): string | null {
  const trimmed = value?.trim() || '';
  return isCertainSmartTaskSingletonValue(trimmed) ? trimmed : null;
}

function certainOwnerValue(value: string | undefined): string | null {
  const trimmed = value?.trim() || '';
  return isCertainSmartTaskOwnerValue(trimmed) ? trimmed : null;
}

function certainCollaboratorValue(value: string | undefined): string | null {
  const trimmed = value?.trim() || '';
  return isCertainSmartTaskCollaboratorAssignment(trimmed) ? trimmed : null;
}

function certainTaskTitle(value: string | undefined): string {
  const trimmed = value?.trim() || '';
  return isCertainSmartTaskTitleValue(trimmed) ? trimmed : '';
}

function assertiveDateText(value: string | undefined): string {
  return assertiveSmartTaskDateText(value);
}

function priorityFromText(value: string): SmartTaskPriority | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  if (UNCERTAIN_VALUE_CONTEXT.test(trimmed)
    || /(?:不是|并非|无需|无须|不要|不应|不得|讨论|是否|原(?:计划|定)|旧计划)/.test(trimmed)
    || /\b(?:not|do\s+not|don't|whether|discuss(?:ed|ing)?|originally|formerly)\b/i.test(trimmed)) {
    return null;
  }

  const priorities = new Set<SmartTaskPriority>();
  for (const rawLine of trimmed.split('\n')) {
    const line = rawLine.trim().replace(/^(?:[-*•]|\d+[.)、])\s*/, '');
    if (/^(?:高(?:优先级)?|high(?:\s+priority)?|urgent|P0|P1)$/i.test(line)
      || /^优先级\s*[:：=]\s*高(?:优先级)?\s*[。.!！]?$/i.test(line)
      || /[（(【](?:高优先级|P0|P1)[）)】]/i.test(line)) {
      priorities.add('high');
    } else if (/^(?:低(?:优先级)?|不紧急|非紧急|low(?:\s+priority)?|P3)$/i.test(line)
      || /^优先级\s*[:：=]\s*(?:低(?:优先级)?|不紧急|非紧急)\s*[。.!！]?$/i.test(line)
      || /[（(【](?:低优先级|不紧急|非紧急|P3)[）)】]/i.test(line)) {
      priorities.add('low');
    } else if (/^(?:(?:普通|一般|正常|中)(?:优先级)?|(?:normal|medium)(?:\s+priority)?|P2)$/i.test(line)
      || /^优先级\s*[:：=]\s*(?:普通|一般|正常|中)(?:优先级)?\s*[。.!！]?$/i.test(line)
      || /[（(【](?:(?:普通|一般|正常|中)优先级|P2)[）)】]/i.test(line)) {
      priorities.add('normal');
    }
  }
  return priorities.size === 1 ? [...priorities][0] : null;
}

function splitNames(value: string): string[] {
  return value.split(/[、,，;；/]/).map((item) => item.trim()).filter(Boolean);
}

type CandidateSeed = {
  title: string;
  background: string;
  raw: string;
  ownerName?: string | null;
  collaboratorNames?: string[];
  startDate?: string | null;
  dueDate?: string | null;
  priority?: SmartTaskPriority | null;
  clientName?: string | null;
  projectName?: string | null;
  eventLineName?: string | null;
  departmentPlanName?: string | null;
  sourceStartLine: number;
  sourceEndLine: number;
};

const LABELED_LINE = /^(标题|任务|待办|行动项|背景|描述|说明|负责人|责任人|执行人|经办人|主责人|人员|协作者|协作人|参与人|配合人|开始日期|起始日期|截止日期|到期日期|日期|排期|优先级|紧急程度|客户\s*[\/／]\s*项目|客户或项目|客户|项目|归属|事件线|时间线|部门计划|task|title|todo|action\s*item|background|description|owner|assignee|collaborators?|participants?|start(?:\s*(?:date|time))?|due(?:\s*date)?|deadline|priority|client|project|event\s*line|timeline|department\s*plan)\s*[:：=]\s*(.*)$/i;
const LIST_LINE = /^\s*(?:(?:\d{1,3})[.、)]|[-•]\s+|\*(?!\*)\s+)(.+?)\s*$/;
const MAX_VISIBLE_CANDIDATES = 20;
const MAX_PARSED_CANDIDATES = MAX_VISIBLE_CANDIDATES + 1;

type ParsedLabeledLine = { key: string; value: string };
const TASK_HEADING_KEYS = new Set(['标题', '任务', '待办', '行动项']);

function canonicalSmartTaskLabel(rawLabel: string): string {
  const label = rawLabel.trim().replace(/\s+/g, ' ').toLowerCase();
  if (label === 'task') return '任务';
  if (label === 'title') return '标题';
  if (label === 'todo') return '待办';
  if (label === 'action item') return '行动项';
  if (label === 'background' || label === 'description') return '背景';
  if (label === 'owner' || label === 'assignee') return '负责人';
  if (/^(?:collaborators?|participants?)$/.test(label)) return '协作者';
  if (/^start(?:\s*(?:date|time))?$/.test(label)) return '开始日期';
  if (/^(?:due(?:\s*date)?|deadline)$/.test(label)) return '截止日期';
  if (label === 'priority') return '优先级';
  if (label === 'client') return '客户';
  if (label === 'project') return '项目';
  if (/^(?:event line|timeline)$/.test(label)) return '事件线';
  if (label === 'department plan') return '部门计划';
  if (/^客户\s*[\/／]\s*项目$/.test(rawLabel) || rawLabel.trim() === '客户或项目') return '客户/项目';
  return rawLabel.trim();
}

function parseSmartTaskLabeledLine(rawLine: string): ParsedLabeledLine | null {
  const match = normalizeSmartTaskStructuredLine(rawLine).match(LABELED_LINE);
  if (!match) return null;
  return { key: canonicalSmartTaskLabel(match[1]), value: match[2].trim() };
}

function containsSmartTaskHeadingLine(content: string): boolean {
  return content.split(/\r?\n/).some((line) => {
    const parsed = parseSmartTaskLabeledLine(line);
    return Boolean(parsed && TASK_HEADING_KEYS.has(parsed.key));
  });
}

function parseLabeledCandidates(content: string): CandidateSeed[] {
  if (!containsSmartTaskHeadingLine(content)) return [];
  const sourceLines = content.split('\n');
  const blocks: Array<Array<{ text: string; line: number }>> = [];
  let current: Array<{ text: string; line: number }> = [];
  let hasTaskHeading = false;
  const flush = () => {
    if (current.length > 0 && hasTaskHeading) blocks.push(current);
    current = [];
    hasTaskHeading = false;
  };
  sourceLines.forEach((text, index) => {
    const match = parseSmartTaskLabeledLine(text);
    const isTaskHeading = Boolean(match && TASK_HEADING_KEYS.has(match.key));
    if (isTaskHeading && hasTaskHeading) flush();
    if (isTaskHeading) hasTaskHeading = true;
    // 段落标题参与全局状态机，但不属于任一任务，也不能被拼入标题或背景。
    if (hasTaskHeading && !isSemanticSectionHeading(text)) current.push({ text, line: index + 1 });
  });
  flush();

  return blocks
    .slice(0, MAX_PARSED_CANDIDATES)
    .map((lines) => {
      const values = new Map<string, string>();
      const valueLines = new Map<string, number>();
      const implicitBackground: string[] = [];
      let activeKey = '';
      for (const { text, line } of lines) {
        const match = parseSmartTaskLabeledLine(text);
        if (match) {
          activeKey = match.key;
          const nextValue = match.value;
          values.set(activeKey, [values.get(activeKey), nextValue].filter(Boolean).join('\n'));
          if (!valueLines.has(activeKey)) valueLines.set(activeKey, line);
        } else if (text.trim()) {
          if (isSemanticSectionHeading(text)) {
            activeKey = '';
          } else if (['标题', '任务', '待办', '行动项', '__implicit_background__'].includes(activeKey)) {
            implicitBackground.push(text.trim());
            activeKey = '__implicit_background__';
          } else if (['背景', '描述', '说明'].includes(activeKey)) {
            values.set(activeKey, `${values.get(activeKey) || ''}\n${text.trim()}`.trim());
          } else {
            // 负责人、日期、项目等标量字段禁止无标签续行，避免跨字段拼接。
            activeKey = '';
          }
        }
      }
      const firstKey = (...keys: string[]): string | null => keys.find((key) => values.has(key)) || null;
      const valueFor = (...keys: string[]): string | undefined => {
        const key = firstKey(...keys);
        return key ? values.get(key) : undefined;
      };
      const contextFor = (field: SmartTaskCertaintyField, ...keys: string[]): boolean => {
        const key = firstKey(...keys);
        const line = key ? valueLines.get(key) : null;
        return line ? smartTaskSourceContextIsAssertive(sourceLines, line, field) : true;
      };
      const structuredFor = (field: SmartTaskCertaintyField, ...keys: string[]): string | null => (
        contextFor(field, ...keys) ? certainStructuredValue(valueFor(...keys)) : null
      );
      const explicitStart = values.get('开始日期');
      const explicitDue = values.get('截止日期');
      const startIsAssertive = contextFor('startDate', '开始日期') && Boolean(assertiveDateText(explicitStart));
      const dueIsAssertive = contextFor('dueDate', '截止日期') && Boolean(assertiveDateText(explicitDue));
      const genericDateText = contextFor('dueDate', '日期') ? assertiveDateText(values.get('日期')) : '';
      const explicitStartDates = extractDates(startIsAssertive ? explicitStart || '' : '');
      const explicitDueDates = extractDates(dueIsAssertive ? explicitDue || '' : '');
      const genericDates = extractDateRange(genericDateText);
      const title = contextFor('title', '标题', '任务', '待办', '行动项')
        ? certainTaskTitle(valueFor('标题', '任务', '待办', '行动项'))
        : '';
      const collaboratorValue = contextFor('collaboratorNames', '协作者', '协作人', '参与人', '配合人')
        ? certainCollaboratorValue(valueFor('协作者', '协作人', '参与人', '配合人'))
        : null;
      const priorityValue = contextFor('priority', '优先级', '紧急程度')
        ? priorityFromText(valueFor('优先级', '紧急程度') || '')
        : null;
      const explicitBackground = ['背景', '描述', '说明']
        .map((key) => values.get(key))
        .filter((value): value is string => Boolean(value));
      return {
        title,
        background: [...explicitBackground, ...implicitBackground].join('\n'),
        raw: lines.map(({ text }) => text).join('\n').trim(),
        ownerName: contextFor('ownerName', '负责人', '责任人', '执行人', '经办人', '主责人', '人员')
          ? certainOwnerValue(valueFor('负责人', '责任人', '执行人', '经办人', '主责人', '人员'))
          : null,
        collaboratorNames: splitNames(collaboratorValue || ''),
        startDate: explicitStart && startIsAssertive ? explicitStartDates[0] || null : genericDates.startDate,
        dueDate: explicitDue && dueIsAssertive ? explicitDueDates[0] || null : genericDates.dueDate,
        priority: priorityValue,
        // “客户或项目 / 客户/项目 / 归属”无法证明关系类型，必须留空等待人确认。
        clientName: structuredFor('clientName', '客户'),
        projectName: structuredFor('projectName', '项目'),
        eventLineName: structuredFor('eventLineName', '事件线', '时间线'),
        departmentPlanName: structuredFor('departmentPlanName', '部门计划'),
        sourceStartLine: lines[0].line,
        sourceEndLine: lines[lines.length - 1].line,
      };
    })
    .filter((seed) => seed.title.trim());
}

function splitTaskTitleAndBackground(value: string): { title: string; background: string } {
  const separator = value.match(/(?<!\d)[：:](?!\d)/);
  const separatorIndex = separator?.index ?? -1;
  return {
    title: separatorIndex >= 0 ? value.slice(0, separatorIndex).trim() : value.trim(),
    background: separatorIndex >= 0 ? value.slice(separatorIndex + 1).trim() : '',
  };
}

function parseListCandidates(content: string): CandidateSeed[] {
  const seeds: CandidateSeed[] = [];
  let current: CandidateSeed | null = null;
  const flush = () => {
    if (current?.title.trim()) seeds.push(current);
    current = null;
  };
  const lines = content.split(/\r?\n/);
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];
    const trimmed = line.trim();
    if (!trimmed) continue;
    // 段落标题只切换语义状态，不能自己成为列表任务或上一任务的背景。
    if (isSemanticSectionHeading(trimmed)) {
      flush();
      continue;
    }
    const match = trimmed.match(LIST_LINE);
    if (match) {
      flush();
      if (seeds.length >= MAX_PARSED_CANDIDATES) break;
      const item = match[1].trim();
      const structuredItem = parseSmartTaskLabeledLine(item);
      if (structuredItem && !TASK_HEADING_KEYS.has(structuredItem.key)) continue;
      const split = splitTaskTitleAndBackground(item);
      const title = smartTaskSourceContextIsAssertive(lines, index + 1, 'title')
        ? certainTaskTitle(split.title)
        : '';
      if (!title) continue;
      const background = split.background;
      const dateText = smartTaskSourceContextIsAssertive(lines, index + 1, 'dueDate')
        ? assertiveDateText(item)
        : '';
      const dates = extractDateRange(dateText);
      current = {
        title,
        background,
        raw: trimmed,
        startDate: dates.startDate,
        dueDate: dates.dueDate,
        priority: priorityFromText(item),
        sourceStartLine: index + 1,
        sourceEndLine: index + 1,
      };
    } else if (current) {
      if (parseSmartTaskLabeledLine(trimmed)) continue;
      current.background = [current.background, trimmed].filter(Boolean).join('\n');
      current.raw = `${current.raw}\n${trimmed}`;
      current.sourceEndLine = index + 1;
    }
  }
  flush();
  return seeds.slice(0, MAX_PARSED_CANDIDATES);
}

const DATE_LED_PREFIX = /^(?:\d{4}[-\/年]\d{1,2}[-\/月]\d{1,2}日?|\d{1,2}\/\d{1,2}(?:\/\d{4})?)/;

function parseDateLedCandidates(content: string): CandidateSeed[] {
  const sourceLines = content.split(/\r?\n/);
  const lines = sourceLines
    .map((text, index) => ({ text: text.trim(), line: index + 1 }))
    .filter(({ text }) => Boolean(text));
  const seeds: CandidateSeed[] = [];
  for (let index = 0; index < lines.length && seeds.length < MAX_PARSED_CANDIDATES; index += 1) {
    const line = lines[index];
    if (isSemanticSectionHeading(line.text)) continue;
    if (!DATE_LED_PREFIX.test(line.text)) continue;
    const dateText = smartTaskSourceContextIsAssertive(sourceLines, line.line, 'dueDate')
      ? assertiveDateText(line.text)
      : '';
    const dates = extractDateRange(dateText);
    const inline = line.text.replace(DATE_LED_PREFIX, '').replace(/^\s*[—\-~～]?\s*/, '').trim();
    const nextLine = lines[index + 1];
    const next = nextLine
      && !DATE_LED_PREFIX.test(nextLine.text)
      && !isSemanticSectionHeading(nextLine.text)
      && !parseSmartTaskLabeledLine(nextLine.text)
      ? nextLine.text
      : '';
    // 只要日期后的内联动作非空，就必须在本行判定；不能用字符长度猜测标题，
    // 也不能在内联值不确定时越过它借用下一段文字。
    const proposedTitle = inline || next;
    const titleLine = inline ? line.line : (nextLine?.line || line.line);
    const title = smartTaskSourceContextIsAssertive(sourceLines, titleLine, 'title')
      ? certainTaskTitle(proposedTitle)
      : '';
    if (!title) continue;
    const titleIndex = inline ? index : index + 1;
    const backgroundLine = lines[titleIndex + 1];
    const background = backgroundLine
      && !DATE_LED_PREFIX.test(backgroundLine.text)
      && !isSemanticSectionHeading(backgroundLine.text)
      && !parseSmartTaskLabeledLine(backgroundLine.text)
      ? backgroundLine.text
      : '';
    const endLine = background
      ? lines[titleIndex + 1].line
      : (lines[titleIndex]?.line || line.line);
    seeds.push({
      title,
      background,
      raw: [line.text, inline ? '' : title, background].filter(Boolean).join('\n'),
      startDate: dates.startDate,
      dueDate: dates.dueDate,
      priority: priorityFromText(`${title}\n${background}`),
      sourceStartLine: line.line,
      sourceEndLine: endLine,
    });
  }
  return seeds;
}

function parseCandidates(content: string): CandidateSeed[] {
  const normalized = content.replace(/\r\n?/g, '\n');
  if (!normalized.trim()) return [];
  const labeled = parseLabeledCandidates(normalized);
  // 已识别为结构化任务后，即使因“不确定/已取消”被全部拒绝，也不能再由宽松兜底重新生成。
  if (containsSmartTaskHeadingLine(normalized)) return labeled;
  const listed = parseListCandidates(normalized);
  if (listed.length > 0) return listed;
  const dateLed = parseDateLedCandidates(normalized);
  if (dateLed.length > 0) return dateLed;

  const originalLines = normalized.split('\n');
  const firstNonEmptyIndex = originalLines.findIndex((line) => Boolean(line.trim()));
  const nonEmptyLines = originalLines.map((line) => line.trim()).filter(Boolean);
  if (nonEmptyLines.length !== 1 || nonEmptyLines[0].length > 120) return [];
  const firstLine = nonEmptyLines[0];
  if (isSemanticSectionHeading(firstLine)) return [];
  if (parseSmartTaskLabeledLine(firstLine)) return [];
  const split = splitTaskTitleAndBackground(firstLine);
  const title = certainTaskTitle(split.title);
  if (!title) return [];
  const background = split.background;
  return [{
    title,
    background,
    raw: firstLine,
    ...extractDateRange(assertiveDateText(firstLine)),
    priority: priorityFromText(firstLine),
    sourceStartLine: firstNonEmptyIndex + 1,
    sourceEndLine: firstNonEmptyIndex + 1,
  }];
}

export function buildSmartTaskDraft(
  input: SmartTaskSourceInput,
  _defaultYear?: number,
): SmartTaskDraft {
  const sourceTitle = input.sourceTitle.trim() || SMART_TASK_SOURCE_LABELS[input.sourceType];
  // 资源上限必须先于规范化、摘要和候选解析，防止 DEV 本地路径绕开正式提议校验器。
  if (smartTaskSourceLimitError(input.sourceContent)) {
    return {
      source: {
        ...input,
        sourceTitle,
        sourceFingerprint: 'resource-limit-exceeded',
      },
      rows: [],
      omittedCandidateCount: 0,
      writeGate: SMART_TASK_WRITE_GATE,
    };
  }
  const fingerprint = sourceFingerprint(input.sourceContent);
  const seeds = parseCandidates(input.sourceContent);
  const rows = seeds.slice(0, MAX_VISIBLE_CANDIDATES).map((seed, index): SmartTaskDraftRow => ({
    localId: `candidate-${fingerprint}-${index + 1}`,
    title: seed.title.trim(),
    background: seed.background.trim(),
    ownerName: seed.ownerName?.trim() || null,
    collaboratorNames: seed.collaboratorNames || [],
    startDate: seed.startDate || null,
    dueDate: seed.dueDate || null,
    priority: seed.priority || null,
    clientName: seed.clientName?.trim() || null,
    projectName: seed.projectName?.trim() || null,
    eventLineName: seed.eventLineName?.trim() || null,
    departmentPlanName: seed.departmentPlanName?.trim() || null,
    sourceRefs: [{
      sourceType: input.sourceType,
      sourceId: input.sourceId?.trim() || null,
      sourceTitle,
      sourceFingerprint: fingerprint,
      sourceExcerpt: seed.raw.slice(0, 500),
      sourceIndex: index + 1,
      sourceStartLine: seed.sourceStartLine,
      sourceEndLine: seed.sourceEndLine,
    }],
    mergeConflicts: [],
  }));
  return {
    source: {
      ...input,
      sourceTitle,
      sourceFingerprint: fingerprint,
    },
    rows,
    omittedCandidateCount: Math.max(0, seeds.length - MAX_VISIBLE_CANDIDATES),
    writeGate: SMART_TASK_WRITE_GATE,
  };
}

export function collectSmartTaskIssues(row: SmartTaskDraftRow): string[] {
  const issues: string[] = [];
  if (!row.title.trim()) issues.push('待定任务标题');
  if (!row.ownerName) issues.push('待选负责人');
  if (!row.startDate || !row.dueDate) issues.push('待定日期');
  if (!row.priority) issues.push('待定优先级');
  if (!row.clientName) issues.push('未关联客户');
  if (!row.projectName) issues.push('未关联项目');
  if (!row.eventLineName) issues.push('未关联事件线');
  if (!row.departmentPlanName) issues.push('未关联计划');
  return issues;
}

function duplicateKey(row: SmartTaskDraftRow): string {
  return [row.title.trim().toLocaleLowerCase(), row.startDate || '', row.dueDate || ''].join('|');
}

export function findDuplicateSmartTaskRows(rows: SmartTaskDraftRow[]): string[] {
  const seen = new Set<string>();
  const duplicates: string[] = [];
  for (const row of rows) {
    const key = duplicateKey(row);
    if (seen.has(key)) duplicates.push(row.localId);
    else seen.add(key);
  }
  return duplicates;
}

function uniqueStrings(values: string[]): string[] {
  const seen = new Set<string>();
  return values.filter((value) => {
    const normalized = value.trim();
    if (!normalized || seen.has(normalized)) return false;
    seen.add(normalized);
    return true;
  });
}

function mergeNullableValue<T extends string>(values: Array<T | null>): T | null {
  const present = values.filter((value): value is T => Boolean(value));
  if (present.length === 0) return null;
  const unique = new Set(present.map((value) => value.trim()));
  return unique.size === 1 ? present[0] : null;
}

const MERGE_CONFLICT_LABELS: Record<SmartTaskMergeConflictField, string> = {
  title: '任务标题',
  ownerName: '负责人',
  startDate: '开始日期',
  dueDate: '截止日期',
  priority: '优先级',
  clientName: '客户',
  projectName: '项目',
  eventLineName: '事件线',
  departmentPlanName: '部门计划',
};

function createMergeConflict(
  field: SmartTaskMergeConflictField,
  values: Array<string | null>,
): SmartTaskMergeConflict | null {
  const unique = uniqueStrings(values.filter((value): value is string => Boolean(value)));
  return unique.length > 1 ? { field, label: MERGE_CONFLICT_LABELS[field], values: unique } : null;
}

function collectMergeFieldValues<T extends string>(
  candidates: SmartTaskDraftRow[],
  field: SmartTaskMergeConflictField,
  currentValues: Array<T | null>,
): Array<T | null> {
  return candidates.flatMap((row, index) => [
    currentValues[index],
    ...row.mergeConflicts
      .filter((conflict) => conflict.field === field)
      .flatMap((conflict) => conflict.values as T[]),
  ]);
}

export function mergeSmartTaskRows(
  rows: SmartTaskDraftRow[],
  selectedIds: string[],
): SmartTaskDraftRow[] {
  const selected = new Set(selectedIds);
  const candidates = rows.filter((row) => selected.has(row.localId));
  if (candidates.length < 2) return rows;
  const first = candidates[0];
  const titleValues = collectMergeFieldValues(candidates, 'title', candidates.map((row) => row.title));
  const ownerValues = collectMergeFieldValues(candidates, 'ownerName', candidates.map((row) => row.ownerName));
  const startDateValues = collectMergeFieldValues(candidates, 'startDate', candidates.map((row) => row.startDate));
  const dueDateValues = collectMergeFieldValues(candidates, 'dueDate', candidates.map((row) => row.dueDate));
  const priorityValues = collectMergeFieldValues(candidates, 'priority', candidates.map((row) => row.priority));
  const clientValues = collectMergeFieldValues(candidates, 'clientName', candidates.map((row) => row.clientName));
  const projectValues = collectMergeFieldValues(candidates, 'projectName', candidates.map((row) => row.projectName));
  const eventLineValues = collectMergeFieldValues(candidates, 'eventLineName', candidates.map((row) => row.eventLineName));
  const departmentPlanValues = collectMergeFieldValues(candidates, 'departmentPlanName', candidates.map((row) => row.departmentPlanName));
  const detectedConflicts = ([
    ['title', titleValues],
    ['ownerName', ownerValues],
    ['startDate', startDateValues],
    ['dueDate', dueDateValues],
    ['priority', priorityValues],
    ['clientName', clientValues],
    ['projectName', projectValues],
    ['eventLineName', eventLineValues],
    ['departmentPlanName', departmentPlanValues],
  ] as Array<[SmartTaskMergeConflictField, Array<string | null>]>).map(([field, values]) => (
    createMergeConflict(field, values)
  ));
  const merged: SmartTaskDraftRow = {
    ...first,
    // 合并是用户主动操作；标题保留首项，所有不同候选仍进入冲突清单供人工确认。
    // 不能像负责人/日期那样清空，否则合并后会失去这组任务的可识别锚点。
    title: first.title.trim() || mergeNullableValue(titleValues) || '',
    background: uniqueStrings(candidates.map((row) => row.background)).join('\n\n'),
    ownerName: mergeNullableValue(ownerValues),
    collaboratorNames: uniqueStrings(candidates.flatMap((row) => row.collaboratorNames)),
    startDate: mergeNullableValue(startDateValues),
    dueDate: mergeNullableValue(dueDateValues),
    priority: mergeNullableValue(priorityValues),
    clientName: mergeNullableValue(clientValues),
    projectName: mergeNullableValue(projectValues),
    eventLineName: mergeNullableValue(eventLineValues),
    departmentPlanName: mergeNullableValue(departmentPlanValues),
    sourceRefs: candidates.flatMap((row) => row.sourceRefs),
    mergeConflicts: detectedConflicts.filter(
      (conflict): conflict is SmartTaskMergeConflict => Boolean(conflict),
    ),
  };
  const insertionIndex = rows.findIndex((row) => row.localId === first.localId);
  const remaining = rows.filter((row) => !selected.has(row.localId));
  remaining.splice(Math.min(insertionIndex, remaining.length), 0, merged);
  return remaining;
}
