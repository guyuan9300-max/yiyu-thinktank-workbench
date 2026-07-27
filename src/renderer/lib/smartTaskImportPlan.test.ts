import { test } from 'node:test';
import assert from 'node:assert/strict';

import { parseBatchTasks } from '../../shared/batchTaskParse.js';
import {
  buildSmartTaskImportPlan,
  buildSmartTaskScheduleFields,
} from './smartTaskImportPlan.js';
import { DCCR_RELATION_EXTENSION_MANIFEST_SHA256 } from '../../shared/dataCenterContextSnapshot.js';

const dirs = {
  clients: [{ id: 'client-hsbc', name: '汇丰' }],
  eventLines: [{ id: 'event-715', name: '715上线', status: 'active' }],
  members: [
    { id: 'member-xiaolong', fullName: '晓龙' },
    { id: 'member-shuoshuo', fullName: '硕硕' },
  ],
};

test('客户工作台补齐锁定客户 ID，并精确解析负责人和协作者', () => {
  const rows = parseBatchTasks(
    '标题：锁定技术P0\n日期：7/3\n负责人：晓龙\n协作者：硕硕\n事件线：715上线\n背景：形成P0清单。',
    2026,
  );
  const plan = buildSmartTaskImportPlan(rows, dirs, {
    clientContextId: 'client-hsbc',
    clientContextName: '汇丰',
    currentUserId: 'initiator',
    currentOwnerName: '发起人',
  });
  assert.equal(plan.items[0].clientId, 'client-hsbc');
  assert.equal(plan.items[0].ownerId, 'member-xiaolong');
  assert.deepEqual(plan.items[0].collaboratorIds, ['member-xiaolong', 'member-shuoshuo']);
  assert.deepEqual(plan.items[0].blockingIssues, []);
});

test('文档明确写了负责人但名册无法识别时阻止导入，不回退给发起人', () => {
  const rows = parseBatchTasks(
    '标题：盘查合同账期\n日期：7/3\n负责人：珍妮\n客户：汇丰\n背景：形成风险表。',
    2026,
  );
  const plan = buildSmartTaskImportPlan(rows, dirs, {
    clientContextId: 'client-hsbc',
    clientContextName: '汇丰',
    currentUserId: 'initiator',
    currentOwnerName: '发起人',
  });
  assert.equal(plan.items[0].ownerId, null);
  assert.ok(plan.items[0].blockingIssues.some((issue) => issue.code === 'owner_unresolved'));
});

test('负责人留空时也保持待确认，不默认指派给发起人', () => {
  const rows = parseBatchTasks('标题：我的任务\n日期：7/3\n客户：汇丰\n背景：自己完成。', 2026);
  const plan = buildSmartTaskImportPlan(rows, dirs, {
    clientContextId: 'client-hsbc',
    clientContextName: '汇丰',
    currentUserId: 'initiator',
    currentOwnerName: '发起人',
  });
  assert.equal(plan.items[0].ownerId, null);
  assert.equal(plan.items[0].ownerName, '');
  assert.ok(plan.items[0].blockingIssues.some((issue) => issue.code === 'owner_missing'));
});

test('客户名称与当前工作台不一致时阻止跨项目导入', () => {
  const rows = parseBatchTasks('标题：错误客户\n日期：7/3\n负责人：晓龙\n客户：其它客户\n背景：错误。', 2026);
  const plan = buildSmartTaskImportPlan(rows, dirs, {
    clientContextId: 'client-hsbc',
    clientContextName: '汇丰',
    currentUserId: 'initiator',
    currentOwnerName: '发起人',
  });
  assert.ok(plan.items[0].blockingIssues.some((issue) => issue.code === 'client_mismatch'));
});

test('多日任务以起始日排期、以结束日作为 deadline', () => {
  const [row] = parseBatchTasks(
    '标题：跨日交付\n日期：7/19—7/20\n负责人：晓龙\n客户：汇丰\n背景：跨日推进。',
    2026,
  );
  const schedule = buildSmartTaskScheduleFields(row);
  assert.equal(schedule.scheduledStartAt, '2026-07-19T09:00');
  assert.equal(schedule.scheduledEndAt, '2026-07-20T18:00');
  assert.equal(schedule.dueDate, '2026-07-20');
  assert.equal(schedule.deadlineAt, '2026-07-20');
  assert.equal(schedule.ddl, '2026-07-20');
});

test('单日任务仍以当天作为 deadline，不伪造时间段', () => {
  const [row] = parseBatchTasks(
    '标题：单日交付\n日期：7/19\n负责人：晓龙\n客户：汇丰\n背景：当天完成。',
    2026,
  );
  const schedule = buildSmartTaskScheduleFields(row);
  assert.equal(schedule.scheduledStartAt, null);
  assert.equal(schedule.scheduledEndAt, null);
  assert.equal(schedule.dueDate, '2026-07-19');
  assert.equal(schedule.deadlineAt, '2026-07-19');
  assert.equal(schedule.ddl, '2026-07-19');
});

test('一旦携带 DCCS 只读补全结果，导入计划消费写入门且不再按名称绑定', () => {
  const rows = parseBatchTasks(
    '标题：锁定技术P0\n日期：7/3\n负责人：晓龙\n协作者：硕硕\n客户：汇丰\n背景：形成P0清单。',
    2026,
  );
  const plan = buildSmartTaskImportPlan(rows, dirs, {
    clientContextId: 'client-hsbc',
    clientContextName: '汇丰',
    currentUserId: 'initiator',
    currentOwnerName: '发起人',
    dataCenterContextView: {
      contractAccepted: true,
      contractManifestSha256: DCCR_RELATION_EXTENSION_MANIFEST_SHA256,
      contextState: 'ready',
      writeGate: 'locked',
      canCommit: false,
      isStale: false,
      snapshotVersion: 'snapshot-test',
      knowledgeCutoff: '2026-07-21T00:00:00Z',
      fields: [],
      issues: [],
      relationAuditDiagnostics: [],
    },
  });
  assert.ok(plan.blockingIssues.some((issue) => issue.code === 'data_center_write_locked'));
  assert.equal(plan.items[0].clientId, null);
  assert.equal(plan.items[0].ownerId, null);
  assert.deepEqual(plan.items[0].collaboratorIds, []);
});
