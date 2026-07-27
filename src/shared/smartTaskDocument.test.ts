import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  buildSmartTaskDocument,
  inspectSmartTaskDocument,
} from './smartTaskDocument.js';

test('AI 标签清单打开后统一为十二字段 Word 式任务文档，不猜填客户或项目归属', () => {
  const document = buildSmartTaskDocument(
    '标题：完成页面交付\n日期：7/4—7/6\n负责人：蚊子\n优先级：高\n背景：周末完成页面。',
    { defaultYear: 2026 },
  );
  assert.match(document, /^## 任务 1/m);
  assert.match(document, /标题：完成页面交付/);
  assert.match(document, /任务背景：周末完成页面。/);
  assert.match(document, /开始日期：2026-07-04/);
  assert.match(document, /截止日期：2026-07-06/);
  assert.match(document, /客户：\n/);
  assert.match(document, /项目：\n/);
  assert.match(document, /部门计划：\n/);
  assert.match(document, /来源材料：$/m);
});

test('客户字段只保留来源明确内容，不把工作台上下文变成已确认绑定', () => {
  const result = inspectSmartTaskDocument(
    '标题：待确认归属\n日期：7/3\n负责人：晓龙\n客户：其它客户\n背景：归属仍需用户确认。',
    { defaultYear: 2026 },
  );
  assert.equal(result.rows.length, 1);
  assert.equal(result.rows[0].clientName, '其它客户');
  assert.equal(result.rows[0].projectName, undefined);
  assert.equal(result.issues.length, 0);
});

test('单日表示 deadline，区间保留开始与截止日期', () => {
  const result = inspectSmartTaskDocument(
    '标题：单日任务\n日期：7/3\n背景：单日\n\n标题：区间任务\n日期：7/3—7/6\n背景：区间',
    { defaultYear: 2026 },
  );
  assert.equal(result.rows[0].startDate, '2026-07-03');
  assert.equal(result.rows[0].dueDate, '2026-07-03');
  assert.equal(result.rows[0].endDate, null);
  assert.equal(result.rows[1].startDate, '2026-07-03');
  assert.equal(result.rows[1].dueDate, '2026-07-06');
  assert.equal(result.rows[1].endDate, '2026-07-06');
});

test('缺标题或日期会给出可定位的阻断问题', () => {
  const result = inspectSmartTaskDocument(
    '标题：\n日期：7/3\n背景：缺标题\n\n标题：缺日期\n日期：\n背景：缺日期',
    { defaultYear: 2026 },
  );
  assert.deepEqual(
    result.issues.map((issue) => issue.code).sort(),
    ['missing_date', 'missing_title'],
  );
});

test('严格模式要求十二标签齐全，并拒绝含糊的客户/项目字段', () => {
  const result = inspectSmartTaskDocument(
    '标题：含糊归属\n日期：7/3\n负责人：晓龙\n客户/项目：汇丰\n背景：待确认。',
    { defaultYear: 2026, requireTwelveFields: true },
  );
  assert.ok(result.issues.some((issue) => issue.code === 'ambiguous_client_project'));
  assert.ok(result.issues.some((issue) => issue.code === 'missing_fields'));
  assert.equal(result.rows[0].clientName, undefined);
  assert.equal(result.rows[0].projectName, undefined);
});

test('完整十二字段通过结构检查，开始日期与 deadline 分离', () => {
  const result = inspectSmartTaskDocument(
    `## 任务 1
标题：完成页面交付
任务背景：周末完成页面
负责人：蚊子
协作者：硕硕
开始日期：2026-07-04
截止日期：2026-07-06
优先级：高
客户：汇丰
项目：715活动
事件线：715上线
部门计划：产品交付
来源材料：周末必须完成主要页面`,
    { defaultYear: 2026, requireTwelveFields: true },
  );
  assert.deepEqual(result.issues, []);
  assert.equal(result.rows[0].clientName, '汇丰');
  assert.equal(result.rows[0].projectName, '715活动');
  assert.equal(result.rows[0].startDate, '2026-07-04');
  assert.equal(result.rows[0].dueDate, '2026-07-06');
});
