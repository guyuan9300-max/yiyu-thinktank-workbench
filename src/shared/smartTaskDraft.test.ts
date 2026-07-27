import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  SMART_TASK_DOMAIN_CONTRACT_ID,
  SMART_TASK_WRITE_GATE,
  buildSmartTaskDraft,
  collectSmartTaskIssues,
  findDuplicateSmartTaskRows,
  mergeSmartTaskRows,
  retainedSmartTaskSourceId,
  sourceFingerprint,
  smartTaskSourceLimitError,
} from './smartTaskDraft.js';

test('所有 Smart Task 草稿绑定同一未冻结合同和写入门', () => {
  assert.equal(SMART_TASK_WRITE_GATE, 'contract_locked');
  assert.equal(
    SMART_TASK_DOMAIN_CONTRACT_ID,
    'TASK-DOMAIN-USER-DECISIONS-v0.1.0-manifest-20260721',
  );
});

const TWENTY_ITEM_MINUTES = Array.from(
  { length: 20 },
  (_, index) => `${index + 1}. 完成第 ${index + 1} 项工作`,
).join('\n');

test('20 项会议纪要生成 10—20 条候选且确认前只是草稿', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '7 月推进会纪要',
    sourceContent: TWENTY_ITEM_MINUTES,
  }, 2026);

  assert.equal(draft.rows.length, 20);
  assert.equal(draft.rows[0].title, '完成第 1 项工作');
  assert.equal(draft.rows[19].title, '完成第 20 项工作');
  assert.equal(draft.writeGate, 'contract_locked');
});

test('本地实际入口在摘要和草稿生成前阻断超长或超行来源', () => {
  const oversizedSources = [
    `${'字'.repeat(500_001)}\n1. 不应生成`,
    `${'\n'.repeat(20_000)}1. 不应生成`,
  ];

  for (const sourceContent of oversizedSources) {
    assert.ok(smartTaskSourceLimitError(sourceContent));
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '超限来源',
      sourceContent,
    });
    assert.equal(draft.rows.length, 0);
    assert.equal(draft.source.sourceFingerprint, 'resource-limit-exceeded');
  }
});

test('五类来源共用同一候选模型和写入安全门', () => {
  const sourceTypes = [
    'ai_answer',
    'meeting_minutes',
    'monthly_plan',
    'smart_document',
    'pasted_list',
  ] as const;

  for (const sourceType of sourceTypes) {
    const draft = buildSmartTaskDraft({
      sourceType,
      sourceTitle: `${sourceType} 来源`,
      sourceContent: '1. 完成统一候选任务',
    }, 2026);

    assert.equal(draft.rows.length, 1);
    assert.equal(draft.rows[0].title, '完成统一候选任务');
    assert.equal(draft.rows[0].sourceRefs[0].sourceType, sourceType);
    assert.equal(draft.writeGate, 'contract_locked');
  }
});

test('AI 不确定的字段保持为空并给出人类可读提示', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'pasted_list',
    sourceTitle: '临时清单',
    sourceContent: '- 跟进合作方案',
  }, 2026);
  const row = draft.rows[0];

  assert.equal(row.ownerName, null);
  assert.equal(row.startDate, null);
  assert.equal(row.dueDate, null);
  assert.equal(row.clientName, null);
  assert.equal(row.projectName, null);
  assert.equal(row.departmentPlanName, null);
  assert.deepEqual(collectSmartTaskIssues(row), [
    '待选负责人',
    '待定日期',
    '待定优先级',
    '未关联客户',
    '未关联项目',
    '未关联事件线',
    '未关联计划',
  ]);
});

test('客户与项目使用独立槽位，含糊归属标签不得猜测类型', () => {
  const explicit = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '明确归属',
    sourceContent: [
      '任务：准备项目复盘',
      '客户：益语智库',
      '项目：桌面版升级',
      '事件线：7 月交付',
      '部门计划：产品稳定性',
    ].join('\n'),
  });
  assert.equal(explicit.rows[0].clientName, '益语智库');
  assert.equal(explicit.rows[0].projectName, '桌面版升级');
  assert.equal(explicit.rows[0].eventLineName, '7 月交付');
  assert.equal(explicit.rows[0].departmentPlanName, '产品稳定性');

  for (const ambiguousLabel of ['客户或项目', '客户/项目', '归属']) {
    const ambiguous = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '含糊归属',
      sourceContent: `任务：准备项目复盘\n${ambiguousLabel}：益语智库升级`,
    });
    assert.equal(ambiguous.rows[0].clientName, null);
    assert.equal(ambiguous.rows[0].projectName, null);
  }
});

test('来源摘要规范化空白，但保留会影响任务分段的空行', () => {
  assert.equal(
    sourceFingerprint(' AI 回答\n第一项  '),
    sourceFingerprint('AI 回答\n第一项'),
  );
  assert.notEqual(sourceFingerprint('标题：甲\n\n标题：乙'), sourceFingerprint('标题：甲\n标题：乙'));
  assert.notEqual(sourceFingerprint('第一项'), sourceFingerprint('第二项'));
});

test('来源身份只在类型、标题和正文都未改动时保留', () => {
  const original = {
    sourceType: 'ai_answer' as const,
    sourceId: ' message-1 ',
    sourceTitle: '原回答',
    sourceContent: '任务：准备材料',
  };
  assert.equal(retainedSmartTaskSourceId(original, {
    sourceType: 'ai_answer',
    sourceTitle: '原回答',
    sourceContent: '任务：准备材料',
  }), 'message-1');
  assert.equal(retainedSmartTaskSourceId(original, {
    sourceType: 'meeting_minutes',
    sourceTitle: '原回答',
    sourceContent: '任务：准备材料',
  }), null);
  assert.equal(retainedSmartTaskSourceId(original, {
    sourceType: 'ai_answer',
    sourceTitle: '已改标题',
    sourceContent: '任务：准备材料',
  }), null);
  assert.equal(retainedSmartTaskSourceId(original, {
    sourceType: 'ai_answer',
    sourceTitle: '原回答',
    sourceContent: '任务：已改内容',
  }), null);
});

test('来源身份比较规范化正文原文，不受 32 位摘要碰撞影响', () => {
  const first = '任务：us43811ddzmvn1l2w2lx';
  const second = '任务：er7zw21najjs28zzcet';
  assert.equal(sourceFingerprint(first), sourceFingerprint(second));
  assert.equal(retainedSmartTaskSourceId({
    sourceType: 'ai_answer',
    sourceId: 'message-1',
    sourceTitle: '原回答',
    sourceContent: first,
  }, {
    sourceType: 'ai_answer',
    sourceTitle: '原回答',
    sourceContent: second,
  }), null);
});

test('不擅自为无年份日期补年，明确年份才能进入草稿', () => {
  const uncertain = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '任务：准备发布\n日期：7/18',
  }, 2099);
  const explicit = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '任务：准备发布\n日期：2026年7月18日',
  }, 2099);

  assert.equal(uncertain.rows[0].dueDate, null);
  assert.equal(uncertain.rows[0].startDate, null);
  assert.equal(explicit.rows[0].dueDate, '2026-07-18');
  assert.equal(explicit.rows[0].startDate, null);
});

test('单独开始日期只进入开始字段，单独截止日期只进入截止字段', () => {
  const startOnly = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '任务：准备发布\n开始日期：2026-07-18',
  });
  const dueOnly = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '任务：准备发布\n截止日期：2026-07-20',
  });
  assert.equal(startOnly.rows[0].startDate, '2026-07-18');
  assert.equal(startOnly.rows[0].dueDate, null);
  assert.equal(dueOnly.rows[0].startDate, null);
  assert.equal(dueOnly.rows[0].dueDate, '2026-07-20');
});

test('日期行中的短动作标题必须保留，且不得跨语义段落借标题或背景', () => {
  const inline = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '2026-07-22 提交报告',
  });
  assert.equal(inline.rows.length, 1);
  assert.equal(inline.rows[0].title, '提交报告');
  assert.equal(inline.rows[0].dueDate, '2026-07-22');

  const nextLine = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '2026-07-20\n完成任务甲',
  });
  assert.equal(nextLine.rows.length, 1);
  assert.equal(nextLine.rows[0].title, '完成任务甲');

  const bounded = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '2026-07-20 — 完成任务甲\n## 已取消任务\n旧任务说明',
  });
  assert.equal(bounded.rows.length, 1);
  assert.equal(bounded.rows[0].title, '完成任务甲');
  assert.equal(bounded.rows[0].background, '');
});

test('中文英文标签及编号 Markdown 装饰共用同一结构化解析合同', () => {
  const cases = [
    { sourceContent: '待办：完成说明书\n负责人：张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '行动项：完成说明书\n负责人：张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '1. 任务：完成说明书\n负责人：张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '- 任务：完成说明书\n负责人：张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '**任务：完成说明书**\n负责人：张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '- **任务：完成说明书**\n负责人：张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '**任务：** 完成说明书\n**负责人：** 张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '**任务**：完成说明书\n**负责人**：张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '- __任务__：完成说明书\n- __负责人__：张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '> 任务：完成说明书\n> 负责人：张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '### 任务：完成说明书\n负责人：张三', title: '完成说明书', owner: '张三' },
    { sourceContent: '1. Task: Finish handbook\nOwner: Alice', title: 'Finish handbook', owner: 'Alice' },
    { sourceContent: '- Todo: Finish handbook\nAssignee: Alice', title: 'Finish handbook', owner: 'Alice' },
    { sourceContent: 'Action item: Finish handbook\nOwner: Alice', title: 'Finish handbook', owner: 'Alice' },
  ];

  for (const item of cases) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: item.sourceContent,
    });
    assert.equal(draft.rows.length, 1, item.sourceContent);
    assert.equal(draft.rows[0].title, item.title, item.sourceContent);
    assert.equal(draft.rows[0].ownerName, item.owner, item.sourceContent);
  }

  const multiple = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '待办：任务甲\n负责人：张三\n行动项：任务乙\n负责人：李四',
  });
  assert.deepEqual(multiple.rows.map((row) => [row.title, row.ownerName]), [
    ['任务甲', '张三'],
    ['任务乙', '李四'],
  ]);
});

test('本地规则不把暂定人员、日期和关系填成确定值', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: [
      '任务：完成说明书',
      '负责人：张三（暂定）',
      '协作者：李四（候选）',
      '截止日期：2026年7月22日（暂定）',
      '项目：益语升级（待确认）',
      '事件线：七月上线？',
      '部门计划：Q3增长（候选）',
    ].join('\n'),
  });
  const row = draft.rows[0];

  assert.equal(row.ownerName, null);
  assert.deepEqual(row.collaboratorNames, []);
  assert.equal(row.startDate, null);
  assert.equal(row.dueDate, null);
  assert.equal(row.clientName, null);
  assert.equal(row.projectName, null);
  assert.equal(row.eventLineName, null);
  assert.equal(row.departmentPlanName, null);
  assert.ok(collectSmartTaskIssues(row).includes('待选负责人'));
  assert.ok(collectSmartTaskIssues(row).includes('待定日期'));
  assert.ok(collectSmartTaskIssues(row).includes('未关联项目'));

  for (const { fieldLine, field } of [
    { fieldLine: '负责人：张三（未确认）', field: 'ownerName' },
    { fieldLine: '负责人：张三（尚未确认）', field: 'ownerName' },
    { fieldLine: '项目：益语升级（未确认）', field: 'projectName' },
    { fieldLine: '项目：益语升级（未定）', field: 'projectName' },
    { fieldLine: '事件线：七月上线（未定）', field: 'eventLineName' },
    { fieldLine: '截止日期：2026-07-22（未定）', field: 'dueDate' },
    { fieldLine: '截止日期：2026-07-22（未确认）', field: 'dueDate' },
    { fieldLine: '截止日期：2026-07-22（尚未确认）', field: 'dueDate' },
    { fieldLine: '负责人：张三（未最终确认）', field: 'ownerName' },
    { fieldLine: '负责人：张三（需确认）', field: 'ownerName' },
    { fieldLine: '负责人：张三（尚待确定）', field: 'ownerName' },
    { fieldLine: '负责人：张三（待进一步确认）', field: 'ownerName' },
    { fieldLine: '负责人：张三 (pending confirmation)', field: 'ownerName' },
    { fieldLine: '项目：益语升级（已经撤销）', field: 'projectName' },
    { fieldLine: '项目：益语升级（未最终确认）', field: 'projectName' },
    { fieldLine: '项目：益语升级（需确认）', field: 'projectName' },
  ] as const) {
    const uncertainDraft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `任务：完成说明书\n${fieldLine}`,
    });
    assert.equal(uncertainDraft.rows[0][field], null, fieldLine);
  }
});

test('本地规则不接受值自身携带的候选、二选一和疑问语义', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: [
      '任务：完成说明书',
      '负责人：候选张三',
      '协作者：候选李四',
      '项目：益语升级或官网改版',
      '事件线：七月上线？',
      '部门计划：Q3增长还是Q3交付',
    ].join('\n'),
  });
  const row = draft.rows[0];

  assert.equal(row.ownerName, null);
  assert.deepEqual(row.collaboratorNames, []);
  assert.equal(row.clientName, null);
  assert.equal(row.projectName, null);
  assert.equal(row.eventLineName, null);
  assert.equal(row.departmentPlanName, null);

  for (const owner of ['张三或李四', '张三/李四']) {
    const ownerDraft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `任务：完成说明书\n负责人：${owner}`,
    });
    assert.equal(ownerDraft.rows[0].ownerName, null, owner);
  }

  for (const owner of ['张三和李四', '张三与李四']) {
    const ownerDraft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `任务：完成说明书\n负责人：${owner}`,
    });
    assert.equal(ownerDraft.rows[0].ownerName, null, owner);
  }

  const collaboratorDraft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '任务：完成说明书\n协作者：王五和赵六',
  });
  assert.deepEqual(collaboratorDraft.rows[0].collaboratorNames, []);

  for (const title of [
    '完成说明书（候选）',
    '完成说明书，待确认',
    '候选任务：完成说明书',
    '完成说明书？',
    '完成说明书，已经取消',
    '完成说明书（已经取消）',
    '完成说明书，暂停执行',
    '完成说明书，不再需要',
    '完成说明书，暂不推进',
    '完成说明书，搁置',
    '完成说明书，停止推进',
    '完成说明书，停止执行',
    '完成说明书，无需再做',
    '完成说明书，被取消',
    '完成说明书，现已暂停',
    '完成说明书，已搁置',
    '完成说明书（供讨论）',
    '完成说明书（已删除）',
    '是否完成说明书',
  ]) {
    const titleDraft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `任务：${title}`,
    });
    assert.equal(titleDraft.rows.length, 0, title);
  }
});

test('本地标题规则保留讨论、建议和候选等合法动作语义', () => {
  for (const title of [
    '讨论产品方案',
    '建议客户调整策略',
    '候选人访谈',
    '评估候选供应商',
    '确认待定事项',
    '取消旧合同',
    '暂停执行旧合同',
  ]) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `任务：${title}`,
    });
    assert.equal(draft.rows.length, 1, title);
    assert.equal(draft.rows[0].title, title);
  }
});

test('本地规则读取相邻段落语义，候选、旧计划和取消段落不得伪装成确定值', () => {
  for (const heading of [
    '以下任务已取消：',
    '本次工作已取消：',
    '本次安排已取消：',
    '下述工作已取消：',
    '以下事项已经取消：',
    '以下任务暂不推进：',
    '本次工作仅供讨论：',
    '本计划暂缓：',
    '本计划暂停：',
    '本计划搁置：',
    '以下为最终确认但已取消任务：',
    '以下任务已确认后取消：',
    '以下为已确认的候选任务：',
    '以下为最终确认的待定任务：',
    '以下任务原已确认现已取消：',
    '以下任务已经撤销：',
    '本次任务停止推进：',
    '本次工作无需再做：',
    '以下为待最终确认任务：',
    '以下工作已经作废：',
    '以下事项停止执行：',
    '本节工作尚待确定：',
    '以下任务暂未确定：',
    'Tasks pending confirmation:',
  ]) {
    const cancelled = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `${heading}\n任务：完成说明书`,
    });
    assert.equal(cancelled.rows.length, 0, heading);
  }

  const scoped = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: [
      '负责人待确认、项目为候选、日期为原计划：',
      '任务：完成说明书',
      '负责人：张三',
      '截止日期：2026年7月22日',
      '项目：益语升级',
    ].join('\n'),
  });
  assert.equal(scoped.rows.length, 1);
  assert.equal(scoped.rows[0].ownerName, null);
  assert.equal(scoped.rows[0].dueDate, null);
  assert.equal(scoped.rows[0].clientName, null);
  assert.equal(scoped.rows[0].projectName, null);

  for (const { heading, field, expected } of [
    { heading: '责任人待确认：', field: '负责人：张三', expected: 'ownerName' },
    { heading: '人员待定：', field: '负责人：张三', expected: 'ownerName' },
    { heading: '原排期如下：', field: '截止日期：2026年7月22日', expected: 'dueDate' },
    { heading: '归属待确认：', field: '项目：益语升级', expected: 'projectName' },
  ] as const) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `${heading}\n任务：完成说明书\n${field}`,
    });
    assert.equal(draft.rows.length, 1, heading);
    assert.equal(draft.rows[0][expected], null, heading);
  }

  const confirmed = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '以下为最终确认任务：\n任务：完成说明书\n负责人：张三',
  });
  assert.equal(confirmed.rows.length, 1);
  assert.equal(confirmed.rows[0].ownerName, '张三');
});

test('本地规则把段落标题作为任务结构边界，不污染前一任务标题', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: [
      '以下为最终确认任务：',
      '任务：新任务',
      '以下任务已取消：',
      '任务：旧任务',
    ].join('\n'),
  });
  assert.deepEqual(draft.rows.map((row) => row.title), ['新任务']);
});

test('段落状态持续作用于全部候选，直到明确的新段落重置', () => {
  for (const sourceContent of [
    '候选任务如下：\n任务：候选A\n负责人：张三\n任务：候选B\n负责人：李四',
    '以下任务已取消：\n任务：旧A\n截止日期：2026-07-21\n任务：旧B\n截止日期：2026-07-22',
    ['候选任务如下：', ...Array.from({ length: 20 }, (_, index) => `${index + 1}. 候选事项${index + 1}`)].join('\n'),
  ]) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent,
    });
    assert.equal(draft.rows.length, 0, sourceContent.slice(0, 60));
  }

  const switched = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: [
      '以下任务已取消：',
      '任务：旧任务',
      '以下为最终确认任务：',
      '任务：新任务A',
      '任务：新任务B',
    ].join('\n'),
  });
  assert.deepEqual(switched.rows.map((row) => row.title), ['新任务A', '新任务B']);

  const reverse = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: [
      '以下为最终确认任务：',
      '任务：新任务',
      '以下任务已取消：',
      '任务：旧任务A',
      '任务：旧任务B',
    ].join('\n'),
  });
  assert.deepEqual(reverse.rows.map((row) => row.title), ['新任务']);
});

test('无冒号和 Markdown 段落标题同样持续生效，普通说明不被误判', () => {
  for (const heading of [
    '候选任务',
    '已取消任务',
    '暂不推进任务',
    '## 候选任务',
    '### 已取消任务',
    '**候选任务**',
    '【候选任务】',
    'Candidate tasks',
    'Cancelled tasks',
    '一、候选任务',
    '二、已取消任务',
    '1. 候选任务',
    '1、候选任务',
    '（一）候选任务',
    '(1) Candidate tasks',
    '第1部分 候选任务',
    '- 候选任务',
    '- **候选任务**',
    '• 已取消任务',
    '候选任务/草案',
    '## 最终确认但已取消任务',
    'Final confirmed but cancelled tasks',
  ]) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `${heading}\n任务：旧任务A\n任务：旧任务B`,
    });
    assert.equal(draft.rows.length, 0, heading);
  }

  const reset = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '一、候选任务\n任务：旧任务\n1. 最终确认任务\n任务：新任务',
  });
  assert.deepEqual(reset.rows.map((row) => row.title), ['新任务']);

  const ordinaryExplanation = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '任务：完善筛选器\n讨论候选任务的筛选规则\n负责人：张三',
  });
  assert.equal(ordinaryExplanation.rows[0].title, '完善筛选器');
  assert.equal(ordinaryExplanation.rows[0].background, '讨论候选任务的筛选规则');
  assert.equal(ordinaryExplanation.rows[0].ownerName, '张三');
});

test('纯列表和日期兜底不得把语义段落标题自身生成任务', () => {
  for (const sourceContent of [
    '- 候选任务\n- 旧任务A\n- 旧任务B',
    '1. 已取消任务\n2. 旧任务A\n3. 旧任务B',
    '2026-07-20\n候选任务\n完成旧任务',
    '候选任务',
  ]) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent,
    });
    assert.equal(draft.rows.length, 0, sourceContent);
  }

  const reset = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '- 候选任务\n- 旧任务\n- 最终确认任务\n- 新任务',
  });
  assert.deepEqual(reset.rows.map((row) => row.title), ['新任务']);
});

test('嵌套引用和 Markdown 标题的候选段落持续拒绝，确认段落可恢复', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: [
      '> ### 候选任务',
      '> 任务：不应进入',
      '> ### 最终确认',
      '> 任务：应进入',
    ].join('\n'),
  });

  assert.deepEqual(draft.rows.map((row) => row.title), ['应进入']);
});

test('只有结构化字段而没有任务标题时不得由宽松兜底伪造任务', () => {
  for (const sourceContent of [
    '负责人：张三',
    '截止日期：2026-07-22',
    '**优先级：** 高',
    '- **项目：** 益语升级',
    'Owner: Alice',
    '2026-07-22\n负责人：张三',
  ]) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent,
    });
    assert.equal(draft.rows.length, 0, sourceContent);
  }

  const mixed = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '项目：益语\n- 完成说明书',
  });
  assert.deepEqual(mixed.rows.map((row) => row.title), ['完成说明书']);
});

test('任务后的非标签说明进入背景，不得被拼入标题', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '任务：完成说明书\n补充交付范围和验收方式\n负责人：张三',
  });
  assert.equal(draft.rows[0].title, '完成说明书');
  assert.equal(draft.rows[0].background, '补充交付范围和验收方式');
  assert.equal(draft.rows[0].ownerName, '张三');
});

test('本地规则不从否定优先级、讨论日期或已取消旧计划推断确定值', () => {
  for (const sourceContent of [
    '任务：完成说明书\n优先级：不是高优先级',
    '- 完成说明书（不是高优先级）',
    '- 完成说明书（高优先级待确认）',
    '- 讨论是否在2026-07-22完成说明书',
    '- 原计划在2026-07-22完成说明书，现已取消',
  ]) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent,
    });
    if (sourceContent.includes('现已取消')) {
      assert.equal(draft.rows.length, 0, sourceContent);
      continue;
    }
    assert.equal(draft.rows[0].priority, null, sourceContent);
    if (sourceContent.includes('2026-07-22')) {
      assert.equal(draft.rows[0].startDate, null, sourceContent);
      assert.equal(draft.rows[0].dueDate, null, sourceContent);
    }
  }
});

test('本地日期不采用待确认或已被改动的旧日期', () => {
  for (const value of [
    '2026-07-22（后改到2026-07-23）',
    '2026-07-22（改成2026-07-23）',
    '2026-07-22（调整到2026-07-23）',
    '2026-07-22（未最终确认）',
    '2026-07-22（尚待确定）',
    '2026-07-22（需确认）',
    '2026-07-22 (pending confirmation)',
    '约2026-07-22',
    '2026-07-22、2026-07-23',
    '原为2026-07-22',
  ]) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `任务：完成说明书\n截止日期：${value}`,
    });
    assert.equal(draft.rows[0].dueDate, null, value);
  }
});

test('本地规则不把否定人员、关系和取消日期填成确定值', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: [
      '任务：完成说明书',
      '负责人：不是张三',
      '截止日期：不要在2026-07-22前完成',
      '项目：不关联益语升级',
      '事件线：已取消七月上线',
    ].join('\n'),
  });
  const row = draft.rows[0];

  assert.equal(row.ownerName, null);
  assert.equal(row.dueDate, null);
  assert.equal(row.clientName, null);
  assert.equal(row.projectName, null);
  assert.equal(row.eventLineName, null);
});

test('本地规则不把已取消的旧任务标题生成候选', () => {
  for (const title of ['完成说明书（已取消）', '完成说明书，已撤销']) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `任务：${title}`,
    });
    assert.equal(draft.rows.length, 0, title);
  }
});

test('本地规则仍保留完整肯定赋值，并允许以取消开头的真实任务标题', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: [
      '任务：取消旧合同',
      '负责人：张三',
      '协作者：李四、王五',
      '截止日期：2026-07-22',
      '优先级：高',
      '项目：益语升级',
      '事件线：七月上线',
      '部门计划：Q3增长',
    ].join('\n'),
  });
  const row = draft.rows[0];

  assert.equal(row.title, '取消旧合同');
  assert.equal(row.ownerName, '张三');
  assert.deepEqual(row.collaboratorNames, ['李四', '王五']);
  assert.equal(row.dueDate, '2026-07-22');
  assert.equal(row.priority, 'high');
  assert.equal(row.clientName, null);
  assert.equal(row.projectName, '益语升级');
  assert.equal(row.eventLineName, '七月上线');
  assert.equal(row.departmentPlanName, 'Q3增长');
});

test('英文优先级标签与中文优先级采用相同映射', () => {
  for (const [value, expected] of [
    ['high', 'high'],
    ['normal', 'normal'],
    ['medium', 'normal'],
    ['low', 'low'],
  ] as const) {
    const draft = buildSmartTaskDraft({
      sourceType: 'meeting_minutes',
      sourceTitle: '纪要',
      sourceContent: `Task: Finish handbook\n**Priority:** ${value}`,
    });
    assert.equal(draft.rows[0].priority, expected, value);
  }
});

test('时间中的冒号不会把标题误拆成数字', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'pasted_list',
    sourceTitle: '清单',
    sourceContent: '1. 10:30 召开项目会',
  });
  assert.equal(draft.rows[0].title, '10:30 召开项目会');
  assert.equal(draft.rows[0].background, '');

  const fullwidth = buildSmartTaskDraft({
    sourceType: 'pasted_list',
    sourceTitle: '清单',
    sourceContent: '1. 10：30 召开项目会',
  });
  assert.equal(fullwidth.rows[0].title, '10：30 召开项目会');
  assert.equal(fullwidth.rows[0].background, '');
});

test('连续标签任务无需空行也不会漏项，并保留来源行号', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '任务：准备材料\n负责人：甲\n任务：复核材料\n负责人：乙',
  });
  assert.equal(draft.rows.length, 2);
  assert.equal(draft.rows[0].ownerName, '甲');
  assert.equal(draft.rows[1].ownerName, '乙');
  assert.deepEqual(
    [draft.rows[0].sourceRefs[0].sourceStartLine, draft.rows[0].sourceRefs[0].sourceEndLine],
    [1, 2],
  );
  assert.deepEqual(
    [draft.rows[1].sourceRefs[0].sourceStartLine, draft.rows[1].sourceRefs[0].sourceEndLine],
    [3, 4],
  );
});

test('前置空行不改变原文来源行号', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '纪要',
    sourceContent: '\n\n任务：准备材料\n负责人：甲',
  });
  assert.deepEqual(
    [draft.rows[0].sourceRefs[0].sourceStartLine, draft.rows[0].sourceRefs[0].sourceEndLine],
    [3, 4],
  );
});

test('超过 20 条时明确报告至少还有候选未载入', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'pasted_list',
    sourceTitle: '长清单',
    sourceContent: Array.from({ length: 25 }, (_, index) => `${index + 1}. 第 ${index + 1} 项`).join('\n'),
  });
  assert.equal(draft.rows.length, 20);
  assert.ok(draft.omittedCandidateCount > 0);
});

test('多段普通说明不会被假装成一条任务', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'ai_answer',
    sourceTitle: 'AI 回答',
    sourceContent: '这是背景说明。\n这是结论说明。',
  });
  assert.equal(draft.rows.length, 0);
});

test('同一草稿中的重复任务被标出，不会被悄悄忽略', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'monthly_plan',
    sourceTitle: '月度计划',
    sourceContent: '1. 完成方案\n2. 完成方案\n3. 召开复盘会',
  }, 2026);

  assert.deepEqual(findDuplicateSmartTaskRows(draft.rows), [draft.rows[1].localId]);
});

test('合并由用户选择触发，保留来源并去重协作者', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '会议纪要',
    sourceContent: '1. 完成方案：补充数据\n2. 完成方案评审：邀请团队',
  }, 2026);
  const rows = draft.rows.map((row, index) => ({
    ...row,
    collaboratorNames: index === 0 ? ['甲', '乙'] : ['乙', '丙'],
  }));
  const merged = mergeSmartTaskRows(rows, rows.map((row) => row.localId));

  assert.equal(merged.length, 1);
  assert.match(merged[0].background, /补充数据/);
  assert.match(merged[0].background, /邀请团队/);
  assert.deepEqual(merged[0].collaboratorNames, ['甲', '乙', '丙']);
  assert.equal(merged[0].sourceRefs.length, 2);
});

test('合并时保留首项标题并显式列出冲突，其余冲突字段恢复为待确认', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '会议纪要',
    sourceContent: '1. 准备方案\n2. 复核方案',
  }, 2026);
  const rows = draft.rows.map((row, index) => ({
    ...row,
    ownerName: index === 0 ? '甲' : '乙',
    startDate: index === 0 ? '2026-07-20' : '2026-07-21',
    dueDate: index === 0 ? '2026-07-25' : '2026-07-25',
    priority: index === 0 ? ('high' as const) : ('low' as const),
    clientName: index === 0 ? '客户一' : '客户二',
    projectName: index === 0 ? '项目一' : '项目二',
  }));

  const merged = mergeSmartTaskRows(rows, rows.map((row) => row.localId));

  assert.equal(merged[0].title, '准备方案');
  assert.equal(merged[0].ownerName, null);
  assert.equal(merged[0].startDate, null);
  assert.equal(merged[0].dueDate, '2026-07-25');
  assert.equal(merged[0].priority, null);
  assert.equal(merged[0].clientName, null);
  assert.equal(merged[0].projectName, null);
  assert.deepEqual(
    merged[0].mergeConflicts.find((conflict) => conflict.field === 'title')?.values,
    ['准备方案', '复核方案'],
  );
  assert.deepEqual(
    merged[0].mergeConflicts.find((conflict) => conflict.field === 'ownerName')?.values,
    ['甲', '乙'],
  );
  assert.deepEqual(
    merged[0].mergeConflicts.find((conflict) => conflict.field === 'clientName')?.values,
    ['客户一', '客户二'],
  );
  assert.deepEqual(
    merged[0].mergeConflicts.find((conflict) => conflict.field === 'projectName')?.values,
    ['项目一', '项目二'],
  );
  assert.ok(!collectSmartTaskIssues(merged[0]).includes('待定任务标题'));
  assert.ok(collectSmartTaskIssues(merged[0]).includes('待选负责人'));
  assert.ok(collectSmartTaskIssues(merged[0]).includes('待定日期'));
});

test('已冲突的合并行再与第三条合并时保留全部候选值', () => {
  const draft = buildSmartTaskDraft({
    sourceType: 'meeting_minutes',
    sourceTitle: '会议纪要',
    sourceContent: '1. 方案 A\n2. 方案 B\n3. 方案 C',
  }, 2026);
  const firstMerge = mergeSmartTaskRows(
    draft.rows,
    [draft.rows[0].localId, draft.rows[1].localId],
  );
  const conflictRow = firstMerge.find((row) => row.sourceRefs.length === 2);
  const thirdRow = firstMerge.find((row) => row.sourceRefs.length === 1);

  assert.ok(conflictRow);
  assert.ok(thirdRow);
  const secondMerge = mergeSmartTaskRows(
    firstMerge,
    [conflictRow.localId, thirdRow.localId],
  );

  assert.equal(secondMerge.length, 1);
  assert.equal(secondMerge[0].title, '方案 A');
  assert.deepEqual(
    secondMerge[0].mergeConflicts.find((conflict) => conflict.field === 'title')?.values,
    ['方案 A', '方案 B', '方案 C'],
  );
  assert.equal(secondMerge[0].sourceRefs.length, 3);
});
