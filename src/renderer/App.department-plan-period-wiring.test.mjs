import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const appSource = await readFile(new URL('./App.tsx', import.meta.url), 'utf8');

test('task editor derives its default plan period from task date and department plans', () => {
  assert.match(appSource, /chooseDepartmentPlanPeriodKey\(\s*orgModelState\.departmentPlans/);
  assert.match(appSource, /editingTask\.dueDate/);
});

test('task editor keeps plan items isolated to the selected exact period', () => {
  assert.match(
    appSource,
    /p\.departmentId === deptId && \(p\.weekLabel \|\| ''\)\.trim\(\) === periodKey/,
  );
});

test('task editor exposes custom periods without deriving them from a task date', () => {
  assert.match(appSource, /DEPARTMENT_PLAN_PERIOD_KIND_OPTIONS/);
  assert.match(appSource, /nextKind === 'custom'\s*\?\s*\(customPeriodKeys\[0\] \|\| ''\)/);
  assert.match(appSource, /aria-label="自定义计划周期"/);
});

test('task editor places the concrete period below the period-kind selector', () => {
  assert.match(appSource, /className="flex w-full flex-col items-stretch gap-2"/);
  assert.match(appSource, /className="flex w-full items-center gap-2"[\s\S]*上一个计划周期[\s\S]*下一个计划周期/);
});

test('an existing task link restores the owning plan period', () => {
  assert.match(
    appSource,
    /planLinkPeriodKey: \(linkedPlan\?\.weekLabel \|\| ''\)\.trim\(\) \|\| prev\.planLinkPeriodKey/,
  );
});
