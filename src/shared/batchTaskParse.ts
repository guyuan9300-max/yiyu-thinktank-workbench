// ============================================================
// 批量任务确定性解析器 (batch task import · deterministic parse)
//
// 设计origin: execute+1 收敛 —— 用户粘贴的清单是半结构化的
//   "日期头行 + 标题行 + 描述段", 每条以 M/D 日期开头。
// 关键: 全程确定性 (正则), 不依赖 LLM/组织AI —— 组织AI 502 时也能跑通。
//   日期解析规则已在真实清单上实测 10/10 命中 (含区间取起止、相对词忽略)。
//
// 输出交给 BatchTaskImportPanel 渲染成可编辑预览表, 用户确认后逐条 createTask。
// ============================================================

export interface ParsedBatchTask {
  /** React key 用的临时本地 id (非任务 id)。 */
  localId: string;
  /** 原始日期头行, 供预览表溯源展示。 */
  dateLine: string;
  /** 起始日期 'YYYY-MM-DD'; 解析失败为 null (预览表会标红让用户补)。 */
  startDate: string | null;
  /** 区间结束日期 'YYYY-MM-DD'; 单日任务为 null。 */
  endDate: string | null;
  /** 权威语义上的截止日期。旧“日期”单日值也会投影到这里。 */
  dueDate: string | null;
  /** 'HH:MM' 时间提示 (今晚→20:00 / 明天中午→12:00 / 周三早上→09:00); 无则 ''。 */
  dueTime: string;
  /** 任务标题。 */
  title: string;
  /** 任务描述/背景。 */
  desc: string;
  /** 负责人姓名(原文, 未解析成 id); 无则 undefined。 */
  ownerName?: string;
  /** 协作者姓名列表(原文); 无则空数组。 */
  collaboratorNames: string[];
  /** 事件线名称(原文); 无则 undefined。 */
  eventLineName?: string;
  /** 客户/项目名称(原文); 无则 undefined。 */
  clientName?: string;
  /** 项目名称(原文); 与客户严格分槽。 */
  projectName?: string;
  /** 部门计划名称(原文); 无则 undefined。 */
  departmentPlanName?: string;
  /** 对应的来源材料短句；只保留原文，不据此创建绑定。 */
  sourceMaterial?: string;
  /** 旧“客户/项目”含糊标签的原值；禁止静默写入客户或项目。 */
  ambiguousScopeName?: string;
  /** 文档中实际出现过的十二字段标签，供结构校验。 */
  presentFields?: SmartTaskDocumentField[];
  /** 优先级; 无则 undefined(落库按 normal)。 */
  priority?: 'low' | 'normal' | 'high';
  /** 用户可在预览表取消勾选以跳过该条; 默认 true。 */
  include: boolean;
}

export type SmartTaskDocumentField =
  | 'title'
  | 'background'
  | 'owner'
  | 'collaborators'
  | 'startDate'
  | 'dueDate'
  | 'priority'
  | 'client'
  | 'project'
  | 'eventLine'
  | 'departmentPlan'
  | 'sourceMaterial';

// M/D (可选 /YYYY) —— 与后端 time_anchor_normalizer 同源正则思路。
const SLASH_RE = /(\d{1,2})\/(\d{1,2})(?:\/(\d{4}))?/g;
// 日期头行: 以 M/D 开头 (允许前导空白)。
const DATE_HEADER_RE = /^\s*\d{1,2}\/\d{1,2}/;
// 从日期头行剥掉日期 token 后剩下的"注解/内联标题"。
const LEADING_DATE_RE = /^\s*\d{1,2}\/\d{1,2}(?:\s*[—–\-~～]\s*\d{1,2}\/\d{1,2})?\s*/;

// 相对时间 → 时间提示 (仅作 dueTime 猜测, 不影响日期; 日期永远取显式 M/D)。
const TIME_HINTS: Array<[RegExp, string]> = [
  [/中午/, '12:00'],
  [/早上|早晨|上午/, '09:00'],
  [/下午/, '15:00'],
  [/傍晚|黄昏/, '18:00'],
  [/晚上|今晚|夜里/, '20:00'],
];

/** 日期头行剥掉日期后, 剩余文本是否只是"相对注解"(今天/明天中午/周三早上…) 而非标题。 */
function isAnnotationOnly(leftover: string): boolean {
  const t = leftover.trim();
  if (!t) return true;
  // 真标题通常 > 6 字 (如"整理给汇丰的资源诉求清单"=12);
  // 相对注解都很短 (今天/今晚=2, 明天中午/周三早上/周三会后=4, 周一前=3)。
  return t.length <= 6;
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function toIso(month: number, day: number, year: number): string | null {
  if (month < 1 || month > 12 || day < 1 || day > 31) return null;
  const candidate = new Date(Date.UTC(year, month - 1, day));
  if (
    candidate.getUTCFullYear() !== year
    || candidate.getUTCMonth() !== month - 1
    || candidate.getUTCDate() !== day
  ) return null;
  return `${year}-${pad2(month)}-${pad2(day)}`;
}

function inferDueTime(dateLine: string): string {
  for (const [re, time] of TIME_HINTS) {
    if (re.test(dateLine)) return time;
  }
  return '';
}

/** 从一段文字里抓 M/D → {起始, 结束}; 起止相同视为单日(结束=null)。 */
function extractDates(text: string, defaultYear: number): { startDate: string | null; endDate: string | null } {
  const matches = [...text.matchAll(SLASH_RE)];
  let startDate: string | null = null;
  let endDate: string | null = null;
  if (matches.length >= 1) {
    const [, mo, d, y] = matches[0];
    startDate = toIso(Number(mo), Number(d), y ? Number(y) : defaultYear);
  }
  if (matches.length >= 2) {
    const [, mo, d, y] = matches[1];
    let endYear = y ? Number(y) : defaultYear;
    const provisionalEnd = toIso(Number(mo), Number(d), endYear);
    if (!y && startDate && provisionalEnd && provisionalEnd < startDate) endYear += 1;
    endDate = toIso(Number(mo), Number(d), endYear);
  }
  if (endDate && endDate === startDate) endDate = null;
  return { startDate, endDate };
}

function extractSingleDate(text: string, defaultYear: number): string | null {
  const iso = text.match(/(?:^|\s)(\d{4})-(\d{1,2})-(\d{1,2})(?:\s|$)/);
  if (iso) return toIso(Number(iso[2]), Number(iso[3]), Number(iso[1]));
  return extractDates(text, defaultYear).startDate;
}

function mapPriority(v?: string): 'low' | 'normal' | 'high' | undefined {
  if (!v) return undefined;
  if (/高/.test(v)) return 'high';
  if (/低/.test(v)) return 'low';
  if (/中|普通|正常/.test(v)) return 'normal';
  return undefined;
}

// ── 标签块格式(负责人/协作者/事件线/客户/优先级/背景) ──
// 标签 → 字段。同义标签都映射到同一字段。
type ParsedLabelField = SmartTaskDocumentField | 'legacyDate' | 'ambiguousScope';

const FIELD_LABELS: Record<string, ParsedLabelField> = {
  标题: 'title', 名称: 'title', 任务: 'title',
  日期: 'legacyDate', 时间: 'legacyDate',
  开始日期: 'startDate', 起始日期: 'startDate',
  截止日期: 'dueDate', 到期日期: 'dueDate',
  负责人: 'owner', 主责: 'owner',
  协作者: 'collaborators', 协作: 'collaborators', 参与人: 'collaborators',
  事件线: 'eventLine',
  客户: 'client', 项目: 'project', '客户/项目': 'ambiguousScope',
  优先级: 'priority',
  背景: 'background', 任务背景: 'background', 描述: 'background', 说明: 'background',
  部门计划: 'departmentPlan',
  来源材料: 'sourceMaterial',
};
// 行首 "标签：值"(中英文冒号)。标签限中英文/斜杠, 1–8 字, 避免误伤正文里的冒号句。
const LABEL_LINE_RE = /^\s*(?:[-*•]\s*)?(?:\*\*)?([一-龥A-Za-z/]{1,8})(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*(.*)$/;

function readLabeledLine(line: string): { key: keyof typeof FIELD_LABELS; value: string } | null {
  const match = line.match(LABEL_LINE_RE);
  if (!match) return null;
  const label = match[1].trim();
  if (!FIELD_LABELS[label]) return null;
  return { key: label, value: match[2].trim() };
}

/** 整段是否为标签块格式(出现"标题："或"日期："即判定)。 */
function isLabeledFormat(raw: string): boolean {
  return raw.split(/\r?\n/).some((line) => {
    const labeled = readLabeledLine(line);
    return labeled ? ['title', 'legacyDate', 'startDate', 'dueDate'].includes(FIELD_LABELS[labeled.key]) : false;
  });
}

function splitByComma(v?: string): string[] {
  return (v || '').split(/[、,，;；\/]/).map((s) => s.trim()).filter(Boolean);
}

/** 解析单个标签块 → ParsedBatchTask。背景可跨多行(下一标签前的行都并入)。 */
function parseLabeledBlock(block: string, index: number, defaultYear: number): ParsedBatchTask {
  const fields: Partial<Record<string, string>> = {};
  const presentFields = new Set<SmartTaskDocumentField>();
  let curKey: string | null = null;
  for (const line of block.split(/\r?\n/)) {
    const labeled = readLabeledLine(line);
    const key = labeled ? FIELD_LABELS[labeled.key] : undefined;
    if (key) {
      fields[key] = labeled!.value;
      if (key !== 'legacyDate' && key !== 'ambiguousScope') presentFields.add(key);
      curKey = key;
    } else if (curKey && line.trim()) {
      const separator = curKey === 'background' || curKey === 'sourceMaterial' ? '\n' : ' ';
      fields[curKey] = `${fields[curKey] ? `${fields[curKey]}${separator}` : ''}${line.trim()}`;
    } else if ((curKey === 'background' || curKey === 'sourceMaterial') && fields[curKey]) {
      fields[curKey] = `${fields[curKey]}\n`;
    }
  }
  const legacyDate = fields.legacyDate || '';
  const legacyRange = extractDates(legacyDate, defaultYear);
  const explicitStartDate = extractSingleDate(fields.startDate || '', defaultYear);
  const explicitDueDate = extractSingleDate(fields.dueDate || '', defaultYear);
  const startDate = fields.startDate !== undefined
    ? explicitStartDate
    : legacyRange.startDate;
  const dueDate = fields.dueDate !== undefined
    ? explicitDueDate
    : (legacyRange.endDate || legacyRange.startDate);
  const endDate = dueDate && dueDate !== startDate ? dueDate : null;
  const dateStr = legacyDate || [fields.startDate, fields.dueDate].filter(Boolean).join('—');
  return {
    localId: `batch-${index}-${startDate || 'nodate'}`,
    dateLine: dateStr,
    startDate,
    endDate,
    dueDate,
    dueTime: inferDueTime(dateStr),
    title: (fields.title || '').trim(),
    desc: (fields.background || '').trim(),
    ownerName: fields.owner?.trim() || undefined,
    collaboratorNames: splitByComma(fields.collaborators),
    eventLineName: fields.eventLine?.trim() || undefined,
    clientName: fields.client?.trim() || undefined,
    projectName: fields.project?.trim() || undefined,
    departmentPlanName: fields.departmentPlan?.trim() || undefined,
    sourceMaterial: fields.sourceMaterial?.trim() || undefined,
    ambiguousScopeName: fields.ambiguousScope?.trim() || undefined,
    presentFields: Array.from(presentFields),
    priority: mapPriority(fields.priority),
    include: true,
  };
}

/** 标签文档以“标题：”作为新任务边界；因此背景内部可自由空行。 */
function splitLabeledBlocks(raw: string): string[] {
  const blocks: string[][] = [];
  let current: string[] = [];
  for (const line of raw.split(/\r?\n/)) {
    const labeled = readLabeledLine(line);
    const field = labeled ? FIELD_LABELS[labeled.key] : null;
    if (field === 'title' && current.some((item) => readLabeledLine(item))) {
      blocks.push(current);
      current = [];
    }
    if (current.length > 0 || labeled) current.push(line);
  }
  if (current.length > 0) blocks.push(current);
  return blocks.map((lines) => lines.join('\n').trim()).filter(Boolean);
}

interface RawBlock {
  dateLine: string;
  inlineTitle: string; // 日期头行内联标题 (单行格式); 多行格式为 ''
  restLines: string[];
}

/**
 * 把粘贴的整段文字按"日期头行"切成块。
 * 支持两种格式:
 *   多行:  "7/1 今天" \n "标题" \n "描述..."
 *   单行:  "7/2—7/3 赛夫提交第一轮选品建议：让赛夫..." (日期后直接跟长标题)
 */
function splitIntoBlocks(raw: string): RawBlock[] {
  const blocks: RawBlock[] = [];
  let cur: RawBlock | null = null;
  for (const line of raw.split(/\r?\n/)) {
    const s = line.trim();
    if (!s) continue;
    if (DATE_HEADER_RE.test(s)) {
      if (cur) blocks.push(cur);
      const leftover = s.replace(LEADING_DATE_RE, '').trim();
      cur = {
        dateLine: s,
        inlineTitle: isAnnotationOnly(leftover) ? '' : leftover,
        restLines: [],
      };
    } else if (cur) {
      cur.restLines.push(s);
    }
    // 若还没遇到任何日期头行就出现正文, 直接丢弃 (无法归属)。
  }
  if (cur) blocks.push(cur);
  return blocks;
}

/**
 * 确定性解析批量任务清单。纯函数, 无副作用、无网络。
 * @param raw 用户粘贴的整段文字
 * @param defaultYear 无显式年份时默认年 (默认取当前年)
 */
export function parseBatchTasks(
  raw: string,
  defaultYear: number = new Date().getFullYear(),
): ParsedBatchTask[] {
  if (!raw || typeof raw !== 'string') return [];
  // 标签块格式(标题：/日期：/负责人：…): 按空行切块, 逐块解析。
  if (isLabeledFormat(raw)) {
    return splitLabeledBlocks(raw).map((block, index) => parseLabeledBlock(block, index, defaultYear));
  }

  // 旧位置式格式(日期头行 + 标题 + 描述): 保留, 向后兼容。
  const blocks = splitIntoBlocks(raw);
  const tasks: ParsedBatchTask[] = [];

  blocks.forEach((block, index) => {
    // 从日期头行抓所有 M/D → 第一个=起, 第二个=止 (区间)。
    const { startDate, endDate } = extractDates(block.dateLine, defaultYear);

    // 标题: 单行格式用内联标题; 否则取第一条正文行。
    const rawTitle = block.inlineTitle || block.restLines[0] || '';
    // 描述: 内联标题格式 → 全部正文行; 多行格式 → 第一条以外的正文行。
    const rawDesc = block.inlineTitle
      ? block.restLines.join(' ')
      : block.restLines.slice(1).join(' ');

    let title = rawTitle.trim();
    let desc = rawDesc.trim();
    // 单行 "标题：描述": 无独立描述且标题含全角/半角冒号 → 按首个冒号切开。
    if (!desc && /[：:]/.test(title)) {
      const idx = title.search(/[：:]/);
      desc = title.slice(idx + 1).trim();
      title = title.slice(0, idx).trim();
    }

    tasks.push({
      localId: `batch-${index}-${startDate || 'nodate'}`,
      dateLine: block.dateLine,
      startDate,
      endDate,
      dueDate: endDate || startDate,
      dueTime: inferDueTime(block.dateLine),
      title,
      desc,
      collaboratorNames: [],
      include: true,
    });
  });

  return tasks;
}
