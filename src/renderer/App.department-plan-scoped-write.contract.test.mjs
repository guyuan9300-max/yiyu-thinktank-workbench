import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const appSource = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');
const workshopSource = readFileSync(
  new URL('./components/plan_workshop/PlanWorkshopView.tsx', import.meta.url),
  'utf8',
);

test('组织计划使用单计划受限写入，不再让负责人提交整份组织模型', () => {
  const handlerStart = appSource.indexOf('const handleSavePlanFromWorkshop');
  const handlerEnd = appSource.indexOf('const tasksViewBridgeRef', handlerStart);
  assert.ok(handlerStart >= 0 && handlerEnd > handlerStart);
  const handler = appSource.slice(handlerStart, handlerEnd);

  assert.match(handler, /updateOrgDepartmentPlan\(plan,\s*\{\s*expectedUpdatedAt\s*\}\)/);
  assert.doesNotMatch(handler, /updateOrgModelProfile\(/);
});

test('编辑、完成、删除和整单保存都携带原始 updatedAt 作为并发前提', () => {
  assert.equal(
    workshopSource.match(/onSavePlan\(updatedPlan,\s*selectedItemParentPlan\.updatedAt\)/g)?.length,
    3,
  );
  assert.match(workshopSource, /onSavePlan\(plan,\s*existingPlan\?\.updatedAt\)/);
});

test('普通成员与部门负责人使用不同的真实角色标签', () => {
  assert.match(
    workshopSource,
    /currentUser\?\.isDepartmentLead && currentUser\.departmentName/,
  );
  assert.match(workshopSource, /部门负责人视图/);
  assert.match(workshopSource, /部门成员视图/);
});
