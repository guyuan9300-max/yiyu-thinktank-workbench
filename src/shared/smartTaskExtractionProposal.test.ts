import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  buildDraftFromExtractionProposal,
  SMART_TASK_EXTRACTION_SCHEMA_VERSION,
  type SmartTaskExtractionProposal,
} from './smartTaskExtractionProposal.js';
import { sourceFingerprint, type SmartTaskSourceInput } from './smartTaskDraft.js';

const source: SmartTaskSourceInput = {
  sourceType: 'meeting_minutes',
  sourceId: 'minutes-7-18',
  sourceTitle: '7 月 18 日推进会',
  sourceContent: [
    '会议决定：',
    '任务：完成产品说明书',
    '负责人：顾源源',
    '截止日期：2026年7月22日',
    '项目：益语智库升级',
  ].join('\n'),
};

function validProposal(): SmartTaskExtractionProposal {
  return {
    schemaVersion: SMART_TASK_EXTRACTION_SCHEMA_VERSION,
    sourceFingerprint: sourceFingerprint(source.sourceContent),
    candidates: [{
      candidateKey: 'candidate-1',
      fields: {
        title: {
          basis: 'explicit',
          value: '完成产品说明书',
          evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: '任务：完成产品说明书' }],
        },
        background: { basis: 'unknown', value: null, evidence: [] },
        ownerName: {
          basis: 'explicit',
          value: '顾源源',
          evidence: [{ sourceStartLine: 3, sourceEndLine: 3, exactQuote: '负责人：顾源源' }],
        },
        collaboratorNames: { basis: 'unknown', value: null, evidence: [] },
        startDate: { basis: 'unknown', value: null, evidence: [] },
        dueDate: {
          basis: 'explicit',
          value: '2026-07-22',
          evidence: [{ sourceStartLine: 4, sourceEndLine: 4, exactQuote: '截止日期：2026年7月22日' }],
        },
        priority: { basis: 'unknown', value: null, evidence: [] },
        projectName: {
          basis: 'explicit',
          value: '益语智库升级',
          evidence: [{ sourceStartLine: 5, sourceEndLine: 5, exactQuote: '项目：益语智库升级' }],
        },
        eventLineName: { basis: 'unknown', value: null, evidence: [] },
        departmentPlanName: { basis: 'unknown', value: null, evidence: [] },
      },
    }],
  };
}

function titleOnlyProposal(sourceContent: string, value: string): SmartTaskExtractionProposal {
  return {
    schemaVersion: SMART_TASK_EXTRACTION_SCHEMA_VERSION,
    sourceFingerprint: sourceFingerprint(sourceContent),
    candidates: [{
      candidateKey: 'candidate-title',
      fields: {
        title: {
          basis: 'explicit',
          value,
          evidence: [{ sourceStartLine: 1, sourceEndLine: 1, exactQuote: sourceContent }],
        },
      },
    }],
  };
}

test('有效 AI 提议只生成可编辑草稿，保留逐字段证据且写入门仍锁定', () => {
  const result = buildDraftFromExtractionProposal(source, validProposal());

  assert.equal(result.ok, true);
  assert.equal(result.errors.length, 0);
  assert.equal(result.draft?.writeGate, 'contract_locked');
  assert.equal(result.draft?.rows.length, 1);
  assert.equal(result.draft?.rows[0].title, '完成产品说明书');
  assert.equal(result.draft?.rows[0].ownerName, '顾源源');
  assert.equal(result.draft?.rows[0].dueDate, '2026-07-22');
  assert.equal(result.draft?.rows[0].priority, null);
  assert.deepEqual(
    result.fieldEvidence['candidate-1']?.ownerName?.map((item) => item.exactQuote),
    ['负责人：顾源源'],
  );
});

test('AI 提议必须分别用客户或项目标签举证，含糊归属证据不能填入任一槽位', () => {
  const splitSource: SmartTaskSourceInput = {
    sourceType: 'meeting_minutes',
    sourceTitle: '归属决策',
    sourceContent: '任务：准备复盘\n客户：益语智库\n项目：桌面版升级',
  };
  const splitProposal: SmartTaskExtractionProposal = {
    schemaVersion: SMART_TASK_EXTRACTION_SCHEMA_VERSION,
    sourceFingerprint: sourceFingerprint(splitSource.sourceContent),
    candidates: [{
      candidateKey: 'split-1',
      fields: {
        title: { basis: 'explicit', value: '准备复盘', evidence: [{ sourceStartLine: 1, sourceEndLine: 1, exactQuote: '任务：准备复盘' }] },
        clientName: { basis: 'explicit', value: '益语智库', evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: '客户：益语智库' }] },
        projectName: { basis: 'explicit', value: '桌面版升级', evidence: [{ sourceStartLine: 3, sourceEndLine: 3, exactQuote: '项目：桌面版升级' }] },
      },
    }],
  };
  const split = buildDraftFromExtractionProposal(splitSource, splitProposal);
  assert.equal(split.ok, true);
  assert.equal(split.draft?.rows[0].clientName, '益语智库');
  assert.equal(split.draft?.rows[0].projectName, '桌面版升级');

  const ambiguousSource = { ...splitSource, sourceContent: '任务：准备复盘\n归属：益语智库升级' };
  const ambiguousProposal: SmartTaskExtractionProposal = {
    ...splitProposal,
    sourceFingerprint: sourceFingerprint(ambiguousSource.sourceContent),
    candidates: [{
      candidateKey: 'ambiguous-1',
      fields: {
        title: { basis: 'explicit', value: '准备复盘', evidence: [{ sourceStartLine: 1, sourceEndLine: 1, exactQuote: '任务：准备复盘' }] },
        clientName: { basis: 'explicit', value: '益语智库升级', evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: '归属：益语智库升级' }] },
      },
    }],
  };
  const ambiguous = buildDraftFromExtractionProposal(ambiguousSource, ambiguousProposal);
  assert.equal(ambiguous.ok, false);
  assert.ok(ambiguous.errors.some((error) => error.code === 'evidence_value_mismatch' && error.field === 'clientName'));
});

test('AI 提议接受来源中带编号或 Markdown 装饰的明确任务标签', () => {
  for (const item of [
    { quote: '1. 任务：完成说明书', value: '完成说明书' },
    { quote: '- **任务：完成说明书**', value: '完成说明书' },
    { quote: '**任务：** 完成说明书', value: '完成说明书' },
    { quote: '**任务**：完成说明书', value: '完成说明书' },
    { quote: '- __Task__: Finish handbook', value: 'Finish handbook' },
    { quote: '> Task: Finish handbook', value: 'Finish handbook' },
  ]) {
    const decoratedSource: SmartTaskSourceInput = {
      sourceType: 'ai_answer',
      sourceTitle: 'AI 回答',
      sourceContent: item.quote,
    };
    const result = buildDraftFromExtractionProposal(
      decoratedSource,
      titleOnlyProposal(item.quote, item.value),
    );
    assert.equal(result.ok, true, item.quote);
    assert.equal(result.draft?.rows[0].title, item.value, item.quote);
  }
});

test('来源发生变化后拒绝旧 AI 提议，不生成部分草稿', () => {
  const proposal = validProposal();
  const result = buildDraftFromExtractionProposal({
    ...source,
    sourceContent: `${source.sourceContent}\n补充：会议内容已更新`,
  }, proposal);

  assert.equal(result.ok, false);
  assert.equal(result.draft, null);
  assert.ok(result.errors.some((error) => error.code === 'source_mismatch'));
});

test('v0.1 单槽提议在 v0.2 字段合同下 fail-closed', () => {
  const legacyProposal = {
    ...structuredClone(validProposal()),
    schemaVersion: 'task07-extraction-proposal-v0.1',
  } as unknown as Record<string, unknown>;
  const legacyCandidates = legacyProposal.candidates as Array<Record<string, unknown>>;
  const legacyFields = legacyCandidates[0].fields as Record<string, unknown>;
  legacyFields.clientOrProjectName = legacyFields.projectName;
  delete legacyFields.projectName;

  const result = buildDraftFromExtractionProposal(source, legacyProposal);
  assert.equal(result.ok, false);
  assert.equal(result.draft, null);
  assert.ok(result.errors.some((error) => error.code === 'unsupported_schema_version'));
  assert.ok(result.errors.some((error) => error.code === 'unsupported_property'));
});

test('证据必须逐字存在于所声明的来源行，伪造证据整份拒绝', () => {
  const proposal = validProposal();
  proposal.candidates[0].fields.ownerName = {
    basis: 'explicit',
    value: '不存在的人',
    evidence: [{ sourceStartLine: 3, sourceEndLine: 3, exactQuote: '负责人：不存在的人' }],
  };

  const result = buildDraftFromExtractionProposal(source, proposal);
  assert.equal(result.ok, false);
  assert.equal(result.draft, null);
  assert.ok(result.errors.some((error) => error.code === 'evidence_quote_mismatch'));
});

test('真实来源片段也不能替任意 AI 字段值背书', () => {
  const proposal = validProposal();
  proposal.candidates[0].fields.ownerName = {
    basis: 'explicit',
    value: 'AI 编造的人',
    evidence: [{ sourceStartLine: 3, sourceEndLine: 3, exactQuote: '负责人：顾源源' }],
  };

  const result = buildDraftFromExtractionProposal(source, proposal);
  assert.equal(result.ok, false);
  assert.equal(result.draft, null);
  assert.ok(result.errors.some((error) => error.code === 'evidence_value_mismatch'));
});

test('优先级证据必须互斥，不紧急不能为高优先级背书', () => {
  const lowPrioritySource: SmartTaskSourceInput = {
    ...source,
    sourceContent: `${source.sourceContent}\n优先级：不紧急`,
  };
  const proposal = validProposal();
  proposal.sourceFingerprint = sourceFingerprint(lowPrioritySource.sourceContent);
  proposal.candidates[0].fields.priority = {
    basis: 'explicit',
    value: 'high',
    evidence: [{ sourceStartLine: 6, sourceEndLine: 6, exactQuote: '优先级：不紧急' }],
  };

  const result = buildDraftFromExtractionProposal(lowPrioritySource, proposal);
  assert.equal(result.ok, false);
  assert.ok(result.errors.some((error) => error.code === 'evidence_value_mismatch'));
});

test('日期证据必须匹配字段语义，截止日不能写入开始日', () => {
  const proposal = validProposal();
  proposal.candidates[0].fields.startDate = {
    basis: 'explicit',
    value: '2026-07-22',
    evidence: [{ sourceStartLine: 4, sourceEndLine: 4, exactQuote: '截止日期：2026年7月22日' }],
  };

  const result = buildDraftFromExtractionProposal(source, proposal);
  assert.equal(result.ok, false);
  assert.ok(result.errors.some((error) => (
    error.code === 'evidence_value_mismatch' && error.field === 'startDate'
  )));
});

test('优先级否定和变更语句不得 fail-open', () => {
  const cases = [
    { quote: 'Priority: not urgent', proposed: 'high' as const },
    { quote: '低优先级改为高优先级', proposed: 'low' as const },
    { quote: '低优先级改为高优先级', proposed: 'high' as const },
  ];

  for (const [index, item] of cases.entries()) {
    const caseSource: SmartTaskSourceInput = {
      ...source,
      sourceContent: `${source.sourceContent}\n${item.quote}`,
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(caseSource.sourceContent);
    proposal.candidates[0].fields.priority = {
      basis: 'explicit',
      value: item.proposed,
      evidence: [{ sourceStartLine: 6, sourceEndLine: 6, exactQuote: item.quote }],
    };

    const result = buildDraftFromExtractionProposal(caseSource, proposal);
    assert.equal(result.ok, false, `case ${index + 1} should be rejected`);
    assert.ok(result.errors.some((error) => (
      error.code === 'evidence_value_mismatch' && error.field === 'priority'
    )));
  }
});

test('人员与业务关系的证据不得跨字段借用', () => {
  const relationSource: SmartTaskSourceInput = {
    ...source,
    sourceContent: `${source.sourceContent}\n协作者：王五\n事件线：7·15上线`,
  };
  const proposal = validProposal();
  proposal.sourceFingerprint = sourceFingerprint(relationSource.sourceContent);
  proposal.candidates[0].fields.ownerName = {
    basis: 'explicit',
    value: '王五',
    evidence: [{ sourceStartLine: 6, sourceEndLine: 6, exactQuote: '协作者：王五' }],
  };
  proposal.candidates[0].fields.projectName = {
    basis: 'explicit',
    value: '7·15上线',
    evidence: [{ sourceStartLine: 7, sourceEndLine: 7, exactQuote: '事件线：7·15上线' }],
  };

  const result = buildDraftFromExtractionProposal(relationSource, proposal);
  assert.equal(result.ok, false);
  assert.ok(result.errors.some((error) => (
    error.code === 'evidence_value_mismatch' && error.field === 'ownerName'
  )));
  assert.ok(result.errors.some((error) => (
    error.code === 'evidence_value_mismatch' && error.field === 'projectName'
  )));
});

test('字段语义匹配时仍可保留明确值', () => {
  const labeledSource: SmartTaskSourceInput = {
    ...source,
    sourceContent: [
      source.sourceContent,
      '协作者：王五、赵六',
      '开始日期：2026年7月20日',
      '事件线：7·15上线',
      '部门计划：产品发布',
      'Priority: not urgent',
    ].join('\n'),
  };
  const proposal = validProposal();
  proposal.sourceFingerprint = sourceFingerprint(labeledSource.sourceContent);
  proposal.candidates[0].fields.collaboratorNames = {
    basis: 'explicit',
    value: ['王五', '赵六'],
    evidence: [{ sourceStartLine: 6, sourceEndLine: 6, exactQuote: '协作者：王五、赵六' }],
  };
  proposal.candidates[0].fields.startDate = {
    basis: 'explicit',
    value: '2026-07-20',
    evidence: [{ sourceStartLine: 7, sourceEndLine: 7, exactQuote: '开始日期：2026年7月20日' }],
  };
  proposal.candidates[0].fields.eventLineName = {
    basis: 'explicit',
    value: '7·15上线',
    evidence: [{ sourceStartLine: 8, sourceEndLine: 8, exactQuote: '事件线：7·15上线' }],
  };
  proposal.candidates[0].fields.departmentPlanName = {
    basis: 'explicit',
    value: '产品发布',
    evidence: [{ sourceStartLine: 9, sourceEndLine: 9, exactQuote: '部门计划：产品发布' }],
  };
  proposal.candidates[0].fields.priority = {
    basis: 'explicit',
    value: 'low',
    evidence: [{ sourceStartLine: 10, sourceEndLine: 10, exactQuote: 'Priority: not urgent' }],
  };

  const result = buildDraftFromExtractionProposal(labeledSource, proposal);
  assert.equal(result.ok, true);
  assert.deepEqual(result.draft?.rows[0].collaboratorNames, ['王五', '赵六']);
  assert.equal(result.draft?.rows[0].startDate, '2026-07-20');
  assert.equal(result.draft?.rows[0].eventLineName, '7·15上线');
  assert.equal(result.draft?.rows[0].departmentPlanName, '产品发布');
  assert.equal(result.draft?.rows[0].priority, 'low');
});

test('非有限置信度必须拒绝，不得把 NaN 当成有效数字', () => {
  const proposal = validProposal();
  proposal.candidates[0].fields.priority = {
    basis: 'inferred',
    value: 'high',
    evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: '任务：完成产品说明书' }],
    confidence: Number.NaN,
  };

  const result = buildDraftFromExtractionProposal(source, proposal);
  assert.equal(result.ok, false);
  assert.ok(result.errors.some((error) => error.code === 'invalid_field_proposal'));
});

test('否定、取消、疑问或讨论中的高优先级不得被当成明确高优先级', () => {
  for (const priorityLine of [
    '优先级：不是高优先级',
    'Priority: not high priority',
    '优先级：不是紧急',
    '这项任务不算紧急',
    '优先级：无需设置为高优先级',
    'Priority: no longer high priority',
    '高优先级已取消',
    '这算高优先级吗？',
    '会议讨论了高优先级的定义',
    '高优先级任务不包括本项',
  ]) {
    const negativePrioritySource = {
      ...source,
      sourceContent: `${source.sourceContent}\n${priorityLine}`,
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(negativePrioritySource.sourceContent);
    proposal.candidates[0].fields.priority = {
      basis: 'explicit',
      value: 'high',
      evidence: [{ sourceStartLine: 6, sourceEndLine: 6, exactQuote: priorityLine }],
    };

    const result = buildDraftFromExtractionProposal(negativePrioritySource, proposal);
    assert.equal(result.ok, false, priorityLine);
    assert.ok(result.errors.some((error) => error.code === 'evidence_value_mismatch'));
  }
});

test('开始日晚于截止日时整份提议必须拒绝', () => {
  const invalidRangeSource = {
    ...source,
    sourceContent: `${source.sourceContent}\n开始日期：2026年7月25日`,
  };
  const proposal = validProposal();
  proposal.sourceFingerprint = sourceFingerprint(invalidRangeSource.sourceContent);
  proposal.candidates[0].fields.startDate = {
    basis: 'explicit',
    value: '2026-07-25',
    evidence: [{ sourceStartLine: 6, sourceEndLine: 6, exactQuote: '开始日期：2026年7月25日' }],
  };

  const result = buildDraftFromExtractionProposal(invalidRangeSource, proposal);
  assert.equal(result.ok, false);
  assert.ok(result.errors.some((error) => error.code === 'invalid_date_range'));
});

test('短姓名不得借用更长姓名的标签证据', () => {
  const proposal = validProposal();
  proposal.candidates[0].fields.ownerName = {
    basis: 'explicit',
    value: '顾',
    evidence: [{ sourceStartLine: 3, sourceEndLine: 3, exactQuote: '负责人：顾源源' }],
  };

  const result = buildDraftFromExtractionProposal(source, proposal);
  assert.equal(result.ok, false);
  assert.ok(result.errors.some((error) => error.code === 'evidence_value_mismatch'));
});

test('否定负责人不得被标签包含关系误判为明确负责人', () => {
  const negatedOwnerSource = {
    ...source,
    sourceContent: source.sourceContent.replace('负责人：顾源源', '负责人：不是 顾源源'),
  };
  const proposal = validProposal();
  proposal.sourceFingerprint = sourceFingerprint(negatedOwnerSource.sourceContent);
  proposal.candidates[0].fields.ownerName = {
    basis: 'explicit',
    value: '顾源源',
    evidence: [{ sourceStartLine: 3, sourceEndLine: 3, exactQuote: '负责人：不是 顾源源' }],
  };

  const result = buildDraftFromExtractionProposal(negatedOwnerSource, proposal);
  assert.equal(result.ok, false);
  assert.ok(result.errors.some((error) => (
    error.code === 'evidence_value_mismatch' && error.field === 'ownerName'
  )));
});

test('前置取消和旧日期改期都不得为原截止日背书', () => {
  for (const dueLine of [
    '取消 截止日期：2026年7月22日',
    '截止日期：2026年7月22日，调整为2026年7月25日',
  ]) {
    const changedDateSource = {
      ...source,
      sourceContent: source.sourceContent.replace('截止日期：2026年7月22日', dueLine),
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(changedDateSource.sourceContent);
    proposal.candidates[0].fields.dueDate = {
      basis: 'explicit',
      value: '2026-07-22',
      evidence: [{ sourceStartLine: 4, sourceEndLine: 4, exactQuote: dueLine }],
    };

    const result = buildDraftFromExtractionProposal(changedDateSource, proposal);
    assert.equal(result.ok, false, dueLine);
    assert.ok(result.errors.some((error) => (
      error.code === 'evidence_value_mismatch' && error.field === 'dueDate'
    )));
  }
});

test('标题必须由完整标签值或完整列表项支持，不接受短包含匹配', () => {
  const shortTitleSource = {
    ...source,
    sourceContent: source.sourceContent.replace('任务：完成产品说明书', '- 完成年度规划'),
  };
  const proposal = validProposal();
  proposal.sourceFingerprint = sourceFingerprint(shortTitleSource.sourceContent);
  proposal.candidates[0].fields.title = {
    basis: 'explicit',
    value: '完成',
    evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: '- 完成年度规划' }],
  };

  const result = buildDraftFromExtractionProposal(shortTitleSource, proposal);
  assert.equal(result.ok, false);
  assert.ok(result.errors.some((error) => (
    error.code === 'evidence_value_mismatch' && error.field === 'title'
  )));
});

test('标量证据只能引用精确单行，不能用大范围上下文制造命中', () => {
  const proposal = validProposal();
  proposal.candidates[0].fields.title = {
    basis: 'explicit',
    value: '完成产品说明书',
    evidence: [{ sourceStartLine: 1, sourceEndLine: 5, exactQuote: '任务：完成产品说明书' }],
  };

  const result = buildDraftFromExtractionProposal(source, proposal);
  assert.equal(result.ok, false);
  assert.ok(result.errors.some((error) => (
    error.code === 'invalid_evidence_range' && error.field === 'title'
  )));
});

test('待定等占位词不能作为已确定字段值', () => {
  const placeholderSource = {
    ...source,
    sourceContent: source.sourceContent.replace('负责人：顾源源', '负责人：待定'),
  };
  const proposal = validProposal();
  proposal.sourceFingerprint = sourceFingerprint(placeholderSource.sourceContent);
  proposal.candidates[0].fields.ownerName = {
    basis: 'explicit',
    value: '待定',
    evidence: [{ sourceStartLine: 3, sourceEndLine: 3, exactQuote: '负责人：待定' }],
  };

  const result = buildDraftFromExtractionProposal(placeholderSource, proposal);
  assert.equal(result.ok, false);
  assert.ok(result.errors.some((error) => (
    error.code === 'invalid_field_value' && error.field === 'ownerName'
  )));
});

test('疑问、暂定、预计或讨论中的人员、日期和关系不得成为明确值', () => {
  const cases: Array<{
    field: 'ownerName' | 'collaboratorNames' | 'dueDate' | 'projectName' | 'eventLineName' | 'departmentPlanName';
    value: string | string[];
    line: string;
  }> = [
    { field: 'dueDate', value: '2026-07-22', line: '截止日期：2026年7月22日？' },
    { field: 'dueDate', value: '2026-07-22', line: '截止日期：2026年7月22日（暂定）' },
    { field: 'dueDate', value: '2026-07-22', line: '预计截止日期：2026年7月22日' },
    { field: 'dueDate', value: '2026-07-22', line: '讨论截止日期：2026年7月22日' },
    { field: 'dueDate', value: '2026-07-22', line: '原截止日期：2026年7月22日' },
    { field: 'dueDate', value: '2026-07-22', line: '建议截止日期：2026年7月22日' },
    { field: 'dueDate', value: '2026-07-22', line: '截止日期：2026年7月22日，待确认' },
    { field: 'dueDate', value: '2026-07-22', line: 'Deadline: 2026-07-22?' },
    { field: 'dueDate', value: '2026-07-22', line: 'Proposed deadline: 2026-07-22' },
    { field: 'ownerName', value: '张三', line: '负责人：张三？' },
    { field: 'ownerName', value: '张三', line: '负责人：张三（暂定）' },
    { field: 'ownerName', value: '张三', line: '原负责人：张三' },
    { field: 'ownerName', value: '张三', line: '建议负责人：张三' },
    { field: 'ownerName', value: '张三', line: '负责人：张三，待确认' },
    { field: 'ownerName', value: '张三', line: '负责人：张三，已改为李四' },
    { field: 'ownerName', value: 'John', line: 'Owner: John?' },
    { field: 'ownerName', value: 'John', line: 'Proposed owner: John' },
    { field: 'collaboratorNames', value: ['张三'], line: '协作者：张三（候选）' },
    { field: 'projectName', value: '益语升级', line: '项目：益语升级？' },
    { field: 'projectName', value: '益语升级', line: '项目：益语升级（暂定）' },
    { field: 'projectName', value: '益语升级', line: '原项目：益语升级' },
    { field: 'projectName', value: '益语升级', line: '建议项目：益语升级' },
    { field: 'projectName', value: '益语升级', line: '项目：益语升级，待确认' },
    { field: 'projectName', value: 'Yiyu Upgrade', line: 'Proposed project: Yiyu Upgrade' },
    { field: 'eventLineName', value: '7月上线', line: '事件线：7月上线（待确认）' },
    { field: 'eventLineName', value: '7月上线', line: '原事件线：7月上线' },
    { field: 'departmentPlanName', value: '年度增长', line: '部门计划：年度增长（建议）' },
    { field: 'departmentPlanName', value: '年度增长', line: '候选部门计划：年度增长' },
  ];

  for (const item of cases) {
    const uncertainSource = {
      ...source,
      sourceContent: `${source.sourceContent}\n${item.line}`,
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(uncertainSource.sourceContent);
    proposal.candidates[0].fields[item.field] = {
      basis: 'explicit',
      value: item.value,
      evidence: [{ sourceStartLine: 6, sourceEndLine: 6, exactQuote: item.line }],
    };

    const result = buildDraftFromExtractionProposal(uncertainSource, proposal);
    assert.equal(result.ok, false, item.line);
    assert.ok(result.errors.some((error) => (
      error.code === 'evidence_value_mismatch' && error.field === item.field
    )));
  }
});

test('标题只接受完整肯定赋值，候选、讨论和疑问标题必须拒绝', () => {
  for (const titleLine of [
    '候选任务：完成产品说明书',
    '讨论任务：完成产品说明书',
    '任务：完成产品说明书？',
  ]) {
    const uncertainSource = {
      ...source,
      sourceContent: source.sourceContent.replace('任务：完成产品说明书', titleLine),
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(uncertainSource.sourceContent);
    proposal.candidates[0].fields.title = {
      basis: 'explicit',
      value: '完成产品说明书',
      evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: titleLine }],
    };

    const result = buildDraftFromExtractionProposal(uncertainSource, proposal);
    assert.equal(result.ok, false, titleLine);
    assert.ok(result.errors.some((error) => (
      error.code === 'evidence_value_mismatch' && error.field === 'title'
    )));
  }
});

test('不确定语义不得通过原样复制进字段值来伪装成明确赋值', () => {
  const cases: Array<{
    field: 'ownerName' | 'collaboratorNames' | 'dueDate' | 'projectName' | 'eventLineName' | 'departmentPlanName';
    value: string | string[];
    line: string;
  }> = [
    { field: 'ownerName', value: '张三？', line: '负责人：张三？' },
    { field: 'ownerName', value: '候选张三', line: '负责人：候选张三' },
    { field: 'ownerName', value: '张三或李四', line: '负责人：张三或李四' },
    { field: 'ownerName', value: '张三/李四', line: '负责人：张三/李四' },
    { field: 'ownerName', value: '张三和李四', line: '负责人：张三和李四' },
    { field: 'ownerName', value: '张三（未确认）', line: '负责人：张三（未确认）' },
    { field: 'ownerName', value: '张三（尚未确认）', line: '负责人：张三（尚未确认）' },
    { field: 'ownerName', value: '张三（未最终确认）', line: '负责人：张三（未最终确认）' },
    { field: 'ownerName', value: '张三（需确认）', line: '负责人：张三（需确认）' },
    { field: 'ownerName', value: '张三（尚待确定）', line: '负责人：张三（尚待确定）' },
    { field: 'ownerName', value: '张三（待进一步确认）', line: '负责人：张三（待进一步确认）' },
    { field: 'ownerName', value: '张三 (pending confirmation)', line: '负责人：张三 (pending confirmation)' },
    { field: 'collaboratorNames', value: ['候选张三'], line: '协作者：候选张三' },
    { field: 'collaboratorNames', value: ['王五和赵六'], line: '协作者：王五和赵六' },
    { field: 'projectName', value: '候选益语升级', line: '项目：候选益语升级' },
    { field: 'projectName', value: '益语升级或官网改版', line: '项目：益语升级或官网改版' },
    { field: 'projectName', value: '益语升级（未确认）', line: '项目：益语升级（未确认）' },
    { field: 'projectName', value: '益语升级（未定）', line: '项目：益语升级（未定）' },
    { field: 'projectName', value: '益语升级（已经撤销）', line: '项目：益语升级（已经撤销）' },
    { field: 'projectName', value: '益语升级（未最终确认）', line: '项目：益语升级（未最终确认）' },
    { field: 'projectName', value: '益语升级（需确认）', line: '项目：益语升级（需确认）' },
    { field: 'eventLineName', value: '七月上线？', line: '事件线：七月上线？' },
    { field: 'eventLineName', value: '七月上线（未定）', line: '事件线：七月上线（未定）' },
    { field: 'dueDate', value: '2026-07-22', line: '截止日期：2026-07-22（未定）' },
    { field: 'dueDate', value: '2026-07-22', line: '截止日期：2026-07-22（未确认）' },
    { field: 'dueDate', value: '2026-07-22', line: '截止日期：2026-07-22（尚未确认）' },
    { field: 'departmentPlanName', value: 'Q3增长还是Q3交付', line: '部门计划：Q3增长还是Q3交付' },
  ];

  for (const item of cases) {
    const uncertainSource = {
      ...source,
      sourceContent: `${source.sourceContent}\n${item.line}`,
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(uncertainSource.sourceContent);
    proposal.candidates[0].fields[item.field] = {
      basis: 'explicit',
      value: item.value,
      evidence: [{ sourceStartLine: 6, sourceEndLine: 6, exactQuote: item.line }],
    };

    const result = buildDraftFromExtractionProposal(uncertainSource, proposal);
    assert.equal(result.ok, false, item.line);
    const expectedCode = item.field === 'dueDate' ? 'evidence_value_mismatch' : 'invalid_field_value';
    assert.ok(result.errors.some((error) => (
      error.code === expectedCode && error.field === item.field
    )), item.line);
  }

  for (const value of [
    '完成产品说明书？',
    '完成产品说明书（候选）',
    '完成产品说明书，待确认',
    '候选任务：完成产品说明书',
    '完成产品说明书，已经取消',
    '完成产品说明书（已经取消）',
    '完成产品说明书，暂停执行',
    '完成产品说明书，不再需要',
    '完成产品说明书，暂不推进',
    '完成产品说明书，搁置',
    '完成产品说明书，停止推进',
    '完成产品说明书，停止执行',
    '完成产品说明书，无需再做',
    '完成产品说明书，被取消',
    '完成产品说明书，现已暂停',
    '完成产品说明书，已搁置',
    '完成产品说明书（供讨论）',
    '完成产品说明书（已删除）',
    '是否完成产品说明书',
  ]) {
    const titleLine = `任务：${value}`;
    const uncertainSource = {
      ...source,
      sourceContent: source.sourceContent.replace('任务：完成产品说明书', titleLine),
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(uncertainSource.sourceContent);
    proposal.candidates[0].fields.title = {
      basis: 'explicit',
      value,
      evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: titleLine }],
    };
    const result = buildDraftFromExtractionProposal(uncertainSource, proposal);
    assert.equal(result.ok, false, value);
    assert.ok(result.errors.some((error) => (
      error.code === 'invalid_field_value' && error.field === 'title'
    )), value);
  }
});

test('动作词和业务名中的候选、讨论、建议、待定不会被误杀', () => {
  for (const value of [
    '讨论产品方案',
    '建议客户调整策略',
    '候选人访谈',
    '评估候选供应商',
    '确认待定事项',
    '取消旧合同',
    '暂停执行旧合同',
  ]) {
    const titleLine = `任务：${value}`;
    const actionSource = {
      ...source,
      sourceContent: source.sourceContent.replace('任务：完成产品说明书', titleLine),
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(actionSource.sourceContent);
    proposal.candidates[0].fields.title = {
      basis: 'explicit',
      value,
      evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: titleLine }],
    };
    const result = buildDraftFromExtractionProposal(actionSource, proposal);
    assert.equal(result.ok, true, value);
    assert.equal(result.draft?.rows[0].title, value);
  }
});

test('相邻段落语义不得被单行证据隐藏，已确认段落仍可进入草稿', () => {
  const makeProposal = (
    sourceContent: string,
    field: 'ownerName' | 'dueDate' | 'projectName' | 'title',
    value: string,
    line: number,
    quote: string,
  ): SmartTaskExtractionProposal => ({
    schemaVersion: SMART_TASK_EXTRACTION_SCHEMA_VERSION,
    sourceFingerprint: sourceFingerprint(sourceContent),
    candidates: [{
      candidateKey: 'context-candidate',
      fields: {
        title: field === 'title'
          ? { basis: 'explicit', value, evidence: [{ sourceStartLine: line, sourceEndLine: line, exactQuote: quote }] }
          : { basis: 'explicit', value: '完成产品说明书', evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: '任务：完成产品说明书' }] },
        [field]: { basis: 'explicit', value, evidence: [{ sourceStartLine: line, sourceEndLine: line, exactQuote: quote }] },
      },
    }],
  });

  const rejected = [
    {
      sourceContent: '以下任务已取消：\n任务：完成产品说明书',
      field: 'title' as const,
      value: '完成产品说明书',
      line: 2,
      quote: '任务：完成产品说明书',
    },
    {
      sourceContent: '以下为候选任务：\n任务：完成产品说明书',
      field: 'title' as const,
      value: '完成产品说明书',
      line: 2,
      quote: '任务：完成产品说明书',
    },
    {
      sourceContent: '负责人待确认如下：\n任务：完成产品说明书\n负责人：张三',
      field: 'ownerName' as const,
      value: '张三',
      line: 3,
      quote: '负责人：张三',
    },
    {
      sourceContent: '原计划如下：\n任务：完成产品说明书\n截止日期：2026年7月22日',
      field: 'dueDate' as const,
      value: '2026-07-22',
      line: 3,
      quote: '截止日期：2026年7月22日',
    },
    {
      sourceContent: '候选项目如下：\n任务：完成产品说明书\n项目：益语升级',
      field: 'projectName' as const,
      value: '益语升级',
      line: 3,
      quote: '项目：益语升级',
    },
    ...[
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
      '变更前信息如下：',
      '无需执行的任务：',
    ].map((heading) => ({
      sourceContent: `${heading}\n任务：完成产品说明书`,
      field: 'title' as const,
      value: '完成产品说明书',
      line: 2,
      quote: '任务：完成产品说明书',
    })),
    ...[
      { heading: '责任人待确认：', field: 'ownerName' as const, value: '张三', quote: '负责人：张三' },
      { heading: '人员待定：', field: 'ownerName' as const, value: '张三', quote: '负责人：张三' },
      { heading: '原排期如下：', field: 'dueDate' as const, value: '2026-07-22', quote: '截止日期：2026年7月22日' },
      { heading: '归属待确认：', field: 'projectName' as const, value: '益语升级', quote: '项目：益语升级' },
    ].map((item) => ({
      sourceContent: `${item.heading}\n任务：完成产品说明书\n${item.quote}`,
      field: item.field,
      value: item.value,
      line: 3,
      quote: item.quote,
    })),
  ];

  for (const item of rejected) {
    const result = buildDraftFromExtractionProposal(
      { ...source, sourceContent: item.sourceContent },
      makeProposal(item.sourceContent, item.field, item.value, item.line, item.quote),
    );
    assert.equal(result.ok, false, item.sourceContent);
    assert.ok(result.errors.some((error) => (
      error.code === 'evidence_value_mismatch' && error.field === item.field
    )), item.sourceContent);
  }

  const confirmedContent = '以下为最终确认任务：\n任务：完成产品说明书\n负责人：张三';
  const confirmed = buildDraftFromExtractionProposal(
    { ...source, sourceContent: confirmedContent },
    makeProposal(confirmedContent, 'ownerName', '张三', 3, '负责人：张三'),
  );
  assert.equal(confirmed.ok, true);
  assert.equal(confirmed.draft?.rows[0].ownerName, '张三');

  for (const sourceContent of [
    '候选任务如下：\n任务：候选A\n负责人：张三\n任务：候选B\n负责人：李四',
    '以下任务已取消：\n任务：旧A\n截止日期：2026-07-21\n任务：旧B\n截止日期：2026-07-22',
    '## 候选任务\n任务：候选A\n负责人：张三\n任务：候选B\n负责人：李四',
    'Cancelled tasks\n任务：旧A\n截止日期：2026-07-21\n任务：旧B\n截止日期：2026-07-22',
    '一、候选任务\n任务：候选A\n负责人：张三\n任务：候选B\n负责人：李四',
    '- **候选任务**\n任务：候选A\n负责人：张三\n任务：候选B\n负责人：李四',
    '## 最终确认但已取消任务\n任务：候选A\n负责人：张三\n任务：候选B\n负责人：李四',
    'Final confirmed but cancelled tasks\n任务：候选A\n负责人：张三\n任务：候选B\n负责人：李四',
  ]) {
    const sourceLines = sourceContent.split('\n');
    const title = sourceLines[3].replace(/^任务：/, '');
    const proposal = makeProposal(sourceContent, 'title', title, 4, sourceLines[3]);
    const result = buildDraftFromExtractionProposal(
      { ...source, sourceContent },
      proposal,
    );
    assert.equal(result.ok, false, sourceContent);
  }
});

test('证据不得截短同一行来隐藏取消、变更或疑问上下文', () => {
  const cases: Array<{
    field: 'title' | 'ownerName' | 'dueDate' | 'eventLineName';
    value: string;
    sourceLine: string;
    shortenedQuote: string;
  }> = [
    {
      field: 'ownerName',
      value: '顾源源',
      sourceLine: '负责人：顾源源，已改为李四',
      shortenedQuote: '负责人：顾源源',
    },
    {
      field: 'dueDate',
      value: '2026-07-22',
      sourceLine: '取消 截止日期：2026年7月22日',
      shortenedQuote: '截止日期：2026年7月22日',
    },
    {
      field: 'eventLineName',
      value: '7月上线',
      sourceLine: '事件线：7月上线？',
      shortenedQuote: '事件线：7月上线',
    },
    {
      field: 'title',
      value: '完成产品说明书',
      sourceLine: '任务：完成产品说明书（已取消）',
      shortenedQuote: '任务：完成产品说明书',
    },
  ];

  for (const item of cases) {
    const sourceLineNumber = item.field === 'title' ? 2 : item.field === 'ownerName' ? 3 : item.field === 'dueDate' ? 4 : 6;
    const changedSource = {
      ...source,
      sourceContent: item.field === 'eventLineName'
        ? `${source.sourceContent}\n${item.sourceLine}`
        : source.sourceContent.replace(
          item.field === 'title'
            ? '任务：完成产品说明书'
            : item.field === 'ownerName'
              ? '负责人：顾源源'
              : '截止日期：2026年7月22日',
          item.sourceLine,
        ),
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(changedSource.sourceContent);
    proposal.candidates[0].fields[item.field] = {
      basis: 'explicit',
      value: item.value,
      evidence: [{
        sourceStartLine: sourceLineNumber,
        sourceEndLine: sourceLineNumber,
        exactQuote: item.shortenedQuote,
      }],
    };

    const result = buildDraftFromExtractionProposal(changedSource, proposal);
    assert.equal(result.ok, false, item.sourceLine);
    assert.ok(result.errors.some((error) => (
      error.code === 'evidence_quote_mismatch' && error.field === item.field
    )));
  }
});

test('已取消、失效或否定的日期描述不得为截止日背书', () => {
  for (const dueLine of [
    '截止日期：2026年7月22日（已取消）',
    '不要在2026年7月22日前完成',
    '截止日期：2026年7月22日（不再有效）',
    '截止日期：2026年7月22日（已失效）',
    'Due date: 2026-07-22 is no longer valid',
  ]) {
    const negatedDateSource = {
      ...source,
      sourceContent: source.sourceContent.replace('截止日期：2026年7月22日', dueLine),
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(negatedDateSource.sourceContent);
    proposal.candidates[0].fields.dueDate = {
      basis: 'explicit',
      value: '2026-07-22',
      evidence: [{ sourceStartLine: 4, sourceEndLine: 4, exactQuote: dueLine }],
    };

    const result = buildDraftFromExtractionProposal(negatedDateSource, proposal);
    assert.equal(result.ok, false, dueLine);
    assert.ok(result.errors.some((error) => error.code === 'evidence_value_mismatch'));
  }
});

test('取消的候选任务不得因为标题仍在原文中而进入草稿', () => {
  for (const titleLine of [
    '取消任务：完成产品说明书',
    '任务：完成产品说明书（已取消）',
    'Cancelled task: 完成产品说明书',
  ]) {
    const cancelledTaskSource = {
      ...source,
      sourceContent: source.sourceContent.replace('任务：完成产品说明书', titleLine),
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(cancelledTaskSource.sourceContent);
    proposal.candidates[0].fields.title = {
      basis: 'explicit',
      value: '完成产品说明书',
      evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: titleLine }],
    };

    const result = buildDraftFromExtractionProposal(cancelledTaskSource, proposal);
    assert.equal(result.ok, false, titleLine);
    assert.ok(result.errors.some((error) => error.code === 'evidence_value_mismatch'));
  }

  const legitimateCancellationSource = {
    ...source,
    sourceContent: source.sourceContent.replace('任务：完成产品说明书', '任务：取消旧合同'),
  };
  const legitimateProposal = validProposal();
  legitimateProposal.sourceFingerprint = sourceFingerprint(legitimateCancellationSource.sourceContent);
  legitimateProposal.candidates[0].fields.title = {
    basis: 'explicit',
    value: '取消旧合同',
    evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: '任务：取消旧合同' }],
  };
  const legitimateResult = buildDraftFromExtractionProposal(legitimateCancellationSource, legitimateProposal);
  assert.equal(legitimateResult.ok, true);
});

test('已取消或失效的项目、事件线与部门计划关联不得被采纳', () => {
  const cases: Array<{
    field: 'projectName' | 'eventLineName' | 'departmentPlanName';
    value: string;
    line: string;
  }> = [
    { field: 'projectName', value: '益语智库升级', line: '项目：益语智库升级（已取消关联）' },
    { field: 'eventLineName', value: '7月上线', line: '事件线：7月上线（已取消）' },
    { field: 'departmentPlanName', value: '年度增长', line: '部门计划：年度增长（已失效）' },
  ];

  for (const item of cases) {
    const relationSource = {
      ...source,
      sourceContent: `${source.sourceContent}\n${item.line}`,
    };
    const proposal = validProposal();
    proposal.sourceFingerprint = sourceFingerprint(relationSource.sourceContent);
    proposal.candidates[0].fields[item.field] = {
      basis: 'explicit',
      value: item.value,
      evidence: [{ sourceStartLine: 6, sourceEndLine: 6, exactQuote: item.line }],
    };

    const result = buildDraftFromExtractionProposal(relationSource, proposal);
    assert.equal(result.ok, false, item.line);
    assert.ok(result.errors.some((error) => error.code === 'evidence_value_mismatch'));
  }
});

test('字段、证据和来源总量超过资源上限时 fail closed', () => {
  const oversizedNameProposal = validProposal();
  oversizedNameProposal.candidates[0].fields.collaboratorNames = {
    basis: 'inferred',
    value: ['协'.repeat(20_000)],
    evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: '任务：完成产品说明书' }],
  };
  const oversizedName = buildDraftFromExtractionProposal(source, oversizedNameProposal);
  assert.equal(oversizedName.ok, false);
  assert.equal(oversizedName.suggestions.length, 0);
  assert.ok(oversizedName.errors.some((error) => error.code === 'invalid_field_value'));

  const oversizedEvidenceProposal = validProposal();
  oversizedEvidenceProposal.candidates[0].fields.ownerName = {
    basis: 'explicit',
    value: '顾源源',
    evidence: Array.from({ length: 11 }, () => ({
      sourceStartLine: 3,
      sourceEndLine: 3,
      exactQuote: '负责人：顾源源',
    })),
  };
  const oversizedEvidence = buildDraftFromExtractionProposal(source, oversizedEvidenceProposal);
  assert.equal(oversizedEvidence.ok, false);
  assert.ok(oversizedEvidence.errors.some((error) => error.code === 'resource_limit_exceeded'));

  const oversizedSource = {
    ...source,
    sourceContent: `任务：完成产品说明书\n${'x'.repeat(500_001)}`,
  };
  const oversizedSourceProposal = validProposal();
  oversizedSourceProposal.sourceFingerprint = sourceFingerprint(oversizedSource.sourceContent);
  const oversizedSourceResult = buildDraftFromExtractionProposal(oversizedSource, oversizedSourceProposal);
  assert.equal(oversizedSourceResult.ok, false);
  assert.ok(oversizedSourceResult.errors.some((error) => error.code === 'resource_limit_exceeded'));

  const tooManyLinesSource = {
    ...source,
    sourceContent: Array.from({ length: 20_001 }, (_, index) => `第 ${index + 1} 行`).join('\n'),
  };
  const tooManyLinesProposal = validProposal();
  tooManyLinesProposal.sourceFingerprint = sourceFingerprint(tooManyLinesSource.sourceContent);
  const tooManyLinesResult = buildDraftFromExtractionProposal(tooManyLinesSource, tooManyLinesProposal);
  assert.equal(tooManyLinesResult.ok, false);
  assert.ok(tooManyLinesResult.errors.some((error) => error.code === 'resource_limit_exceeded'));
});

test('空候选数组不是有效草稿', () => {
  const proposal = validProposal();
  proposal.candidates = [];

  const result = buildDraftFromExtractionProposal(source, proposal);
  assert.equal(result.ok, false);
  assert.equal(result.draft, null);
  assert.ok(result.errors.some((error) => error.code === 'invalid_envelope'));
});

test('未知字段不得携带猜测值，推断值只进入待确认建议而不自动填表', () => {
  const proposal = validProposal();
  proposal.candidates[0].fields.priority = {
    basis: 'inferred',
    value: 'high',
    evidence: [{ sourceStartLine: 2, sourceEndLine: 2, exactQuote: '任务：完成产品说明书' }],
    confidence: 0.72,
  };
  proposal.candidates[0].fields.eventLineName = {
    basis: 'unknown',
    value: 'AI 猜测的事件线',
    evidence: [],
  };

  const invalid = buildDraftFromExtractionProposal(source, proposal);
  assert.equal(invalid.ok, false);
  assert.ok(invalid.errors.some((error) => error.code === 'unknown_field_has_value'));

  proposal.candidates[0].fields.eventLineName = { basis: 'unknown', value: null, evidence: [] };
  const valid = buildDraftFromExtractionProposal(source, proposal);
  assert.equal(valid.ok, true);
  assert.equal(valid.draft?.rows[0].priority, null);
  assert.equal(valid.suggestions.length, 1);
  assert.deepEqual(valid.suggestions[0], {
    candidateKey: 'candidate-1',
    field: 'priority',
    value: 'high',
    confidence: 0.72,
  });
});

test('AI 提议不得夹带正式 ID、权限或解锁写入门等未知字段', () => {
  const proposal = validProposal() as SmartTaskExtractionProposal & Record<string, unknown>;
  (proposal as Record<string, unknown>).writeGate = 'open';
  (proposal.candidates[0] as unknown as Record<string, unknown>).ownerId = 'member-1';

  const result = buildDraftFromExtractionProposal(source, proposal);
  assert.equal(result.ok, false);
  assert.equal(result.draft, null);
  assert.ok(result.errors.some((error) => error.code === 'unsupported_property'));
});

test('候选键必须唯一且最多接收 20 条，避免重试时身份漂移', () => {
  const duplicate = validProposal();
  duplicate.candidates.push(structuredClone(duplicate.candidates[0]));
  assert.ok(
    buildDraftFromExtractionProposal(source, duplicate).errors
      .some((error) => error.code === 'duplicate_candidate_key'),
  );

  const oversized = validProposal();
  oversized.candidates = Array.from({ length: 21 }, (_, index) => ({
    ...structuredClone(oversized.candidates[0]),
    candidateKey: `candidate-${index + 1}`,
  }));
  assert.ok(
    buildDraftFromExtractionProposal(source, oversized).errors
      .some((error) => error.code === 'candidate_limit_exceeded'),
  );
});
