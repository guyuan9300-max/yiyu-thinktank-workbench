import test from 'node:test';
import assert from 'node:assert/strict';

import {
  buildFiniteMonthWeekStarts,
  canDisplayTaskOnSurface,
  formatCalendarDateKey,
  getTaskCalendarVisualTokens,
  parseLocalCalendarDateInput,
  resolveCalendarScrollTop,
} from './taskCalendarPresentation.js';

test('date picker values are parsed as local calendar dates without UTC drift', () => {
  const date = parseLocalCalendarDateInput('2026-08-30');

  assert.ok(date);
  assert.equal(date.getFullYear(), 2026);
  assert.equal(date.getMonth(), 7);
  assert.equal(date.getDate(), 30);
  assert.equal(formatCalendarDateKey(date), '2026-08-30');
  assert.equal(parseLocalCalendarDateInput('2026-02-30'), null);
});

test('finite month range keeps one complete context week before and after the month grid', () => {
  const weeks = buildFiniteMonthWeekStarts(new Date(2026, 7, 30));

  assert.ok(weeks.length >= 6 && weeks.length <= 8);
  assert.equal(formatCalendarDateKey(weeks[0]), '2026-07-20');
  assert.equal(formatCalendarDateKey(weeks.at(-1)!), '2026-09-07');
});

test('calendar scroll target places the selected week near the viewport middle and clamps safely', () => {
  assert.equal(resolveCalendarScrollTop({
    currentScrollTop: 200,
    viewportHeight: 800,
    stickyHeaderHeight: 140,
    targetTop: 900,
    targetHeight: 160,
    maxScrollTop: 1400,
  }), 710);

  assert.equal(resolveCalendarScrollTop({
    currentScrollTop: 0,
    viewportHeight: 800,
    stickyHeaderHeight: 140,
    targetTop: 40,
    targetHeight: 160,
    maxScrollTop: 1400,
  }), 0);
});

test('task calendar colors match task-list priority semantics and never need project colors', () => {
  assert.deepEqual(getTaskCalendarVisualTokens({ priority: 'high', completed: false, overdue: false }), {
    backgroundColor: '#FFF1F2',
    borderColor: '#E5E7EB',
    color: '#9F1239',
  });
  assert.deepEqual(getTaskCalendarVisualTokens({ priority: 'normal', completed: false, overdue: true }), {
    backgroundColor: '#FFFFFF',
    borderColor: '#FDA4AF',
    color: '#374151',
  });
  assert.deepEqual(getTaskCalendarVisualTokens({ priority: 'low', completed: false, overdue: false }), {
    backgroundColor: '#F9FAFB',
    borderColor: '#E5E7EB',
    color: '#6B7280',
  });
  assert.deepEqual(getTaskCalendarVisualTokens({ priority: 'high', completed: true, overdue: true }), {
    backgroundColor: '#FAFAF8',
    borderColor: '#E5E7EB',
    color: '#9CA3AF',
  });
});

test('server tasks require an affirmative backend surface projection', () => {
  const task = { id: 'server-1', viewerSurfaces: { taskList: false, calendar: true } };

  assert.equal(canDisplayTaskOnSurface(task, 'calendar'), true);
  assert.equal(canDisplayTaskOnSurface(task, 'taskList'), false);
  assert.equal(canDisplayTaskOnSurface({ id: 'legacy-server-task' }, 'calendar'), false);
  assert.equal(canDisplayTaskOnSurface({ id: 'local-draft:1' }, 'calendar'), true);
});

test('creator-only receipt does not enter personal task list or calendar without an affirmative surface grant', () => {
  const creatorOnlyTask = {
    id: 'task-created-by-viewer-only',
    viewerSurfaces: { taskList: false, calendar: false },
  };

  assert.equal(canDisplayTaskOnSurface(creatorOnlyTask, 'taskList'), false);
  assert.equal(canDisplayTaskOnSurface(creatorOnlyTask, 'calendar'), false);
});
