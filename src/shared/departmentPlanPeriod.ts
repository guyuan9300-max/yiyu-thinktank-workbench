export type DepartmentPlanPeriodKind = 'week' | 'month' | 'quarter' | 'year' | 'custom';

export const DEPARTMENT_PLAN_PERIOD_KIND_OPTIONS: Array<{
  value: DepartmentPlanPeriodKind;
  label: string;
}> = [
  { value: 'week', label: '周' },
  { value: 'month', label: '月' },
  { value: 'quarter', label: '季度' },
  { value: 'year', label: '年' },
  { value: 'custom', label: '自定义' },
];

type DepartmentPlanPeriodCandidate = {
  departmentId?: string | null;
  weekLabel?: string | null;
  status?: string | null;
};

type DateParts = {
  year: number;
  month: number;
  day: number;
};

function datePartsFromInput(dateText: string | null | undefined, fallbackDate: Date): DateParts {
  const match = (dateText || '').trim().match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (match) {
    const year = Number(match[1]);
    const month = Number(match[2]);
    const day = Number(match[3]);
    const candidate = new Date(Date.UTC(year, month - 1, day));
    if (
      candidate.getUTCFullYear() === year
      && candidate.getUTCMonth() === month - 1
      && candidate.getUTCDate() === day
    ) {
      return { year, month, day };
    }
  }
  return {
    year: fallbackDate.getFullYear(),
    month: fallbackDate.getMonth() + 1,
    day: fallbackDate.getDate(),
  };
}

function isoWeekParts(parts: DateParts) {
  const date = new Date(Date.UTC(parts.year, parts.month - 1, parts.day));
  const day = date.getUTCDay() || 7;
  date.setUTCDate(date.getUTCDate() + 4 - day);
  const isoYear = date.getUTCFullYear();
  const yearStart = new Date(Date.UTC(isoYear, 0, 1));
  const week = Math.ceil((((date.getTime() - yearStart.getTime()) / 86_400_000) + 1) / 7);
  return { year: isoYear, week };
}

function isoWeekMonday(year: number, week: number) {
  const januaryFourth = new Date(Date.UTC(year, 0, 4));
  const januaryFourthDay = januaryFourth.getUTCDay() || 7;
  januaryFourth.setUTCDate(januaryFourth.getUTCDate() - januaryFourthDay + 1 + ((week - 1) * 7));
  return januaryFourth;
}

export function getDepartmentPlanPeriodKind(periodKey: string | null | undefined): DepartmentPlanPeriodKind {
  const key = (periodKey || '').trim();
  if (/^\d{4}-W(?:0?[1-9]|[1-4]\d|5[0-3])$/.test(key)) return 'week';
  if (/^\d{4}-(?:0[1-9]|1[0-2])$/.test(key)) return 'month';
  if (/^\d{4}-Q[1-4]$/.test(key)) return 'quarter';
  if (/^\d{4}$/.test(key)) return 'year';
  return 'custom';
}

export function departmentPlanPeriodKeyForDate(
  kind: DepartmentPlanPeriodKind,
  dateText: string | null | undefined,
  fallbackDate = new Date(),
): string {
  const parts = datePartsFromInput(dateText, fallbackDate);
  if (kind === 'week') {
    const iso = isoWeekParts(parts);
    return `${iso.year}-W${String(iso.week).padStart(2, '0')}`;
  }
  if (kind === 'month') {
    return `${parts.year}-${String(parts.month).padStart(2, '0')}`;
  }
  if (kind === 'quarter') {
    return `${parts.year}-Q${Math.ceil(parts.month / 3)}`;
  }
  if (kind === 'year') return String(parts.year);
  return '';
}

export function chooseDepartmentPlanPeriodKey(
  plans: DepartmentPlanPeriodCandidate[],
  departmentId: string | null | undefined,
  dateText: string | null | undefined,
  fallbackDate = new Date(),
): string {
  const periodKeys = (['week', 'month', 'quarter', 'year'] as const).map(
    (kind) => departmentPlanPeriodKeyForDate(kind, dateText, fallbackDate),
  );
  const availablePeriodKeys = new Set(
    plans
      .filter((plan) => (
        plan.departmentId === departmentId
        && plan.status === 'active'
      ))
      .map((plan) => (plan.weekLabel || '').trim())
      .filter(Boolean),
  );
  return periodKeys.find((key) => availablePeriodKeys.has(key)) || periodKeys[1];
}

export function shiftDepartmentPlanPeriodKey(periodKey: string, delta: number): string {
  const key = periodKey.trim();
  const kind = getDepartmentPlanPeriodKind(key);
  if (kind === 'week') {
    const match = key.match(/^(\d{4})-W(\d{1,2})$/);
    if (!match) return key;
    const monday = isoWeekMonday(Number(match[1]), Number(match[2]));
    monday.setUTCDate(monday.getUTCDate() + (delta * 7));
    return departmentPlanPeriodKeyForDate(
      'week',
      `${monday.getUTCFullYear()}-${String(monday.getUTCMonth() + 1).padStart(2, '0')}-${String(monday.getUTCDate()).padStart(2, '0')}`,
    );
  }
  if (kind === 'month') {
    const match = key.match(/^(\d{4})-(\d{2})$/);
    if (!match) return key;
    const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1 + delta, 1));
    return `${date.getUTCFullYear()}-${String(date.getUTCMonth() + 1).padStart(2, '0')}`;
  }
  if (kind === 'quarter') {
    const match = key.match(/^(\d{4})-Q([1-4])$/);
    if (!match) return key;
    const quarterIndex = (Number(match[1]) * 4) + Number(match[2]) - 1 + delta;
    const year = Math.floor(quarterIndex / 4);
    const quarter = ((quarterIndex % 4) + 4) % 4 + 1;
    return `${year}-Q${quarter}`;
  }
  if (kind === 'year') {
    const year = Number(key);
    return Number.isFinite(year) ? String(year + delta) : key;
  }
  return key;
}

export function formatDepartmentPlanPeriodLabel(periodKey: string): string {
  const key = periodKey.trim();
  const week = key.match(/^(\d{4})-W(\d{1,2})$/);
  if (week) return `${week[1]} 年第 ${Number(week[2])} 周`;
  const month = key.match(/^(\d{4})-(\d{2})$/);
  if (month) return `${month[1]} 年 ${Number(month[2])} 月`;
  const quarter = key.match(/^(\d{4})-Q([1-4])$/);
  if (quarter) return `${quarter[1]} 年第 ${quarter[2]} 季度`;
  const year = key.match(/^(\d{4})$/);
  if (year) return `${year[1]} 年`;
  return key;
}
