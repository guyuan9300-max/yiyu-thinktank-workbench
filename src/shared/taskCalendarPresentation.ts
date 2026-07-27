import type { Priority, TaskViewerSurfaces } from './types.js';

export type CalendarDisplayMode = 'month' | 'week';
export type CalendarNavigationSource =
  | 'entry'
  | 'today'
  | 'datePicker'
  | 'monthArrow'
  | 'adjacentDay'
  | 'modeSwitch'
  | 'taskFocus';

export interface CalendarNavigationRequest {
  requestId: number;
  targetDateKey: string;
  targetMode: CalendarDisplayMode;
  source: CalendarNavigationSource;
  behavior: ScrollBehavior;
}

export function formatCalendarDateKey(date: Date) {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

export function parseLocalCalendarDateInput(value: string) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value.trim());
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const date = new Date(year, month - 1, day);
  if (
    date.getFullYear() !== year
    || date.getMonth() !== month - 1
    || date.getDate() !== day
  ) return null;
  return date;
}

export function startOfMondayWeek(date: Date) {
  const result = new Date(date.getFullYear(), date.getMonth(), date.getDate());
  result.setDate(result.getDate() - ((result.getDay() + 6) % 7));
  result.setHours(0, 0, 0, 0);
  return result;
}

function addCalendarDays(date: Date, amount: number) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate() + amount);
}

export function buildFiniteMonthWeekStarts(anchorDate: Date) {
  const monthStart = new Date(anchorDate.getFullYear(), anchorDate.getMonth(), 1);
  const monthEnd = new Date(anchorDate.getFullYear(), anchorDate.getMonth() + 1, 0);
  const firstGridWeek = startOfMondayWeek(monthStart);
  const lastGridWeek = startOfMondayWeek(monthEnd);
  const rangeStart = addCalendarDays(firstGridWeek, -7);
  const rangeEnd = addCalendarDays(lastGridWeek, 7);
  const weeks: Date[] = [];
  for (let cursor = rangeStart; cursor.getTime() <= rangeEnd.getTime(); cursor = addCalendarDays(cursor, 7)) {
    weeks.push(cursor);
  }
  return weeks;
}

type CalendarScrollMetrics = {
  currentScrollTop: number;
  viewportHeight: number;
  stickyHeaderHeight: number;
  targetTop: number;
  targetHeight: number;
  maxScrollTop: number;
};

export function resolveCalendarScrollTop({
  currentScrollTop,
  viewportHeight,
  stickyHeaderHeight,
  targetTop,
  targetHeight,
  maxScrollTop,
}: CalendarScrollMetrics) {
  const availableHeight = Math.max(viewportHeight - stickyHeaderHeight, 0);
  const idealTop = stickyHeaderHeight + Math.max((availableHeight - targetHeight) / 2, 0);
  const requested = currentScrollTop + targetTop - idealTop;
  return Math.min(Math.max(Math.round(requested), 0), Math.max(maxScrollTop, 0));
}

type CalendarTaskVisualInput = {
  priority: Priority | string | null | undefined;
  completed: boolean;
  overdue: boolean;
};

export function getTaskCalendarVisualTokens({ priority, completed, overdue }: CalendarTaskVisualInput) {
  if (completed) {
    return {
      backgroundColor: '#FAFAF8',
      borderColor: '#E5E7EB',
      color: '#9CA3AF',
    };
  }
  const normalizedPriority = priority === 'high' || priority === 'low' ? priority : 'normal';
  const presentation = {
    high: { backgroundColor: '#FFF1F2', color: '#9F1239' },
    normal: { backgroundColor: '#FFFFFF', color: '#374151' },
    low: { backgroundColor: '#F9FAFB', color: '#6B7280' },
  }[normalizedPriority];
  return {
    backgroundColor: presentation.backgroundColor,
    borderColor: overdue ? '#FDA4AF' : '#E5E7EB',
    color: presentation.color,
  };
}

type SurfaceTask = {
  id: string;
  viewerSurfaces?: Pick<TaskViewerSurfaces, 'taskList' | 'calendar'>;
};

export function canDisplayTaskOnSurface(task: SurfaceTask, surface: 'taskList' | 'calendar') {
  if (task.id.startsWith('local-draft:')) return true;
  return task.viewerSurfaces?.[surface] === true;
}
