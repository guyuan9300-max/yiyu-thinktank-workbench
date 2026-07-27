import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('未连接组织时组织计划明确说明边界并提供连接入口', () => {
  assert.match(app, /function OrganizationPlanConnectionBoundary/);
  assert.match(app, /组织计划属于组织工作空间数据/);
  assert.match(app, /不会用空白占位内容冒充组织现状/);
  assert.match(app, /onConnect=\{\(\) => openCloudAuthModal\('login'\)\}/);
});

test('任务页与独立计划页只在 cloud 会话挂载真实计划组件', () => {
  const taskPlanStart = app.indexOf("{taskViewMode === 'plan'");
  const eventLineStart = app.indexOf("{taskViewMode === 'event_lines'", taskPlanStart);
  assert.ok(taskPlanStart >= 0 && eventLineStart > taskPlanStart);
  const taskPlan = app.slice(taskPlanStart, eventLineStart);
  assert.match(taskPlan, /authState\.sessionMode === 'cloud'/);
  assert.match(taskPlan, /<PlanWorkshopView/);
  assert.match(taskPlan, /<OrganizationPlanConnectionBoundary/);

  const standaloneStart = app.indexOf("plan_workshop: authState.sessionMode === 'cloud'");
  const settingsStart = app.indexOf('settings:', standaloneStart);
  assert.ok(standaloneStart >= 0 && settingsStart > standaloneStart);
  const standalonePlan = app.slice(standaloneStart, settingsStart);
  assert.match(standalonePlan, /<PlanWorkshopView/);
  assert.match(standalonePlan, /<OrganizationPlanConnectionBoundary/);
});
