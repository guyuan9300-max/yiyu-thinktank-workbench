import test from 'node:test';
import assert from 'node:assert/strict';

import {
  chooseDepartmentPlanPeriodKey,
  departmentPlanPeriodKeyForDate,
  formatDepartmentPlanPeriodLabel,
  getDepartmentPlanPeriodKind,
  shiftDepartmentPlanPeriodKey,
} from './departmentPlanPeriod.js';

const fallbackDate = new Date(2026, 6, 28);

test('derives week, month, quarter and year keys from a task date', () => {
  assert.equal(departmentPlanPeriodKeyForDate('week', '2026-07-28', fallbackDate), '2026-W31');
  assert.equal(departmentPlanPeriodKeyForDate('month', '2026-07-28', fallbackDate), '2026-07');
  assert.equal(departmentPlanPeriodKeyForDate('quarter', '2026-07-28', fallbackDate), '2026-Q3');
  assert.equal(departmentPlanPeriodKeyForDate('year', '2026-07-28', fallbackDate), '2026');
});

test('uses ISO week-year at a calendar year boundary', () => {
  assert.equal(departmentPlanPeriodKeyForDate('week', '2027-01-01', fallbackDate), '2026-W53');
  assert.equal(shiftDepartmentPlanPeriodKey('2026-W53', 1), '2027-W01');
});

test('defaults to the most specific available active plan for the department', () => {
  const plans = [
    { departmentId: 'dept-a', weekLabel: '2026', status: 'active' },
    { departmentId: 'dept-a', weekLabel: '2026-Q3', status: 'active' },
    { departmentId: 'dept-a', weekLabel: '2026-07', status: 'active' },
    { departmentId: 'dept-a', weekLabel: '2026-W31', status: 'active' },
    { departmentId: 'dept-b', weekLabel: '2026-W31', status: 'active' },
  ];

  assert.equal(
    chooseDepartmentPlanPeriodKey(plans, 'dept-a', '2026-07-28', fallbackDate),
    '2026-W31',
  );
});

test('falls back from week to month, quarter and year without mixing cycles', () => {
  const monthPlans = [
    { departmentId: 'dept-a', weekLabel: '2026-07', status: 'active' },
    { departmentId: 'dept-a', weekLabel: '2026-Q3', status: 'active' },
  ];
  const quarterPlans = [
    { departmentId: 'dept-a', weekLabel: '2026-Q3', status: 'active' },
    { departmentId: 'dept-a', weekLabel: '2026', status: 'active' },
  ];
  const yearPlans = [
    { departmentId: 'dept-a', weekLabel: '2026', status: 'active' },
  ];

  assert.equal(chooseDepartmentPlanPeriodKey(monthPlans, 'dept-a', '2026-07-28', fallbackDate), '2026-07');
  assert.equal(chooseDepartmentPlanPeriodKey(quarterPlans, 'dept-a', '2026-07-28', fallbackDate), '2026-Q3');
  assert.equal(chooseDepartmentPlanPeriodKey(yearPlans, 'dept-a', '2026-07-28', fallbackDate), '2026');
});

test('ignores another department and closed plans, then preserves the month default', () => {
  const plans = [
    { departmentId: 'dept-b', weekLabel: '2026-W31', status: 'active' },
    { departmentId: 'dept-a', weekLabel: '2026-W31', status: 'closed' },
    { departmentId: 'dept-a', weekLabel: '新品发布冲刺期', status: 'active' },
  ];

  assert.equal(chooseDepartmentPlanPeriodKey(plans, 'dept-a', '2026-07-28', fallbackDate), '2026-07');
});

test('shifts and labels each supported period kind', () => {
  assert.equal(shiftDepartmentPlanPeriodKey('2026-W31', 1), '2026-W32');
  assert.equal(shiftDepartmentPlanPeriodKey('2026-12', 1), '2027-01');
  assert.equal(shiftDepartmentPlanPeriodKey('2026-Q4', 1), '2027-Q1');
  assert.equal(shiftDepartmentPlanPeriodKey('2026', -1), '2025');

  assert.equal(getDepartmentPlanPeriodKind('2026-W31'), 'week');
  assert.equal(getDepartmentPlanPeriodKind('2026-07'), 'month');
  assert.equal(getDepartmentPlanPeriodKind('2026-Q3'), 'quarter');
  assert.equal(getDepartmentPlanPeriodKind('2026'), 'year');
  assert.equal(getDepartmentPlanPeriodKind('新品发布冲刺期'), 'custom');
  assert.equal(departmentPlanPeriodKeyForDate('custom', '2026-07-28', fallbackDate), '');
  assert.equal(shiftDepartmentPlanPeriodKey('新品发布冲刺期', 1), '新品发布冲刺期');
  assert.equal(formatDepartmentPlanPeriodLabel('2026-W31'), '2026 年第 31 周');
  assert.equal(formatDepartmentPlanPeriodLabel('2026-Q3'), '2026 年第 3 季度');
  assert.equal(formatDepartmentPlanPeriodLabel('新品发布冲刺期'), '新品发布冲刺期');
});
