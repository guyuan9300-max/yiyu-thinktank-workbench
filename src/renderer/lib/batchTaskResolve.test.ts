import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  resolveBatchTask,
  appendUnmatchedToDesc,
  getBatchAuthorityBlockers,
  type BatchDirectories,
} from './batchTaskResolve.ts';
import { parseBatchTasks } from '../../shared/batchTaskParse.ts';

function make(raw: string, dirs: BatchDirectories) {
  return resolveBatchTask(parseBatchTasks(raw, 2026)[0], dirs);
}
const D = (
  members: Array<{ id: string; fullName: string }> = [],
  eventLines: Array<{ id: string; name: string }> = [],
  clients: Array<{ id: string; name: string }> = [],
): BatchDirectories => ({ clients, eventLines, members });

test('精确命中: 客户/事件线/负责人', () => {
  const rv = make(
    '标题：X\n日期：7/3\n负责人：顾源源\n事件线：715上线\n客户：汇丰\n背景：y',
    D([{ id: 'emp_1', fullName: '顾源源' }], [{ id: 'e_1', name: '715上线' }], [{ id: 'c_1', name: '汇丰' }]),
  );
  assert.equal(rv.clientId, 'c_1');
  assert.equal(rv.eventLineId, 'e_1');
  assert.equal(rv.ownerId, 'emp_1');
  assert.equal(rv.eventLineUnmatchedName, null);
});

test('★不误配事件线: "715上线" vs 已有"上线" → 未匹配, 不自动新建', () => {
  const rv = make('标题：X\n日期：7/3\n事件线：715上线\n背景：y', D([], [{ id: 'e_x', name: '上线' }]));
  assert.equal(rv.eventLineId, null);
  assert.equal(rv.eventLineUnmatchedName, '715上线');
});

test('★事件线括注是名称的一部分: 一期不能复用二期', () => {
  const rv = make(
    '标题：X\n日期：7/3\n事件线：长期建设（二期）\n背景：y',
    D([], [{ id: 'e_phase_1', name: '长期建设（一期）' }]),
  );
  assert.equal(rv.eventLineId, null);
  assert.equal(rv.eventLineUnmatchedName, '长期建设（二期）');
});

test('★已归档的同名事件线不能被批量导入静默复用', () => {
  const rv = make(
    '标题：X\n日期：7/3\n事件线：715上线\n背景：y',
    D([], [{ id: 'e_archived', name: '715上线', status: 'archived' }]),
  );
  assert.equal(rv.eventLineId, null);
  assert.equal(rv.eventLineUnmatchedName, '715上线');
});

test('★已完成的同名事件线不能被批量导入静默复用', () => {
  const rv = make(
    '标题：X\n日期：7/3\n事件线：715上线\n背景：y',
    D([], [{ id: 'e_done', name: '715上线', status: 'done' }]),
  );
  assert.equal(rv.eventLineId, null);
  assert.equal(rv.eventLineUnmatchedName, '715上线');
});

test('★不误指派人: 负责人"李伟" vs 名册"李伟明" → 落背景, 不指派错人', () => {
  const rv = make('标题：X\n日期：7/3\n负责人：李伟\n背景：y', D([{ id: 'emp_1', fullName: '李伟明' }]));
  assert.equal(rv.ownerId, null);
  assert.deepEqual(rv.unmatchedPeople, ['李伟']);
});

test('★不误配协作者: "佳维" vs "林佳维" → 落背景', () => {
  const rv = make('标题：X\n日期：7/3\n协作者：佳维\n背景：y', D([{ id: 'emp_2', fullName: '林佳维' }]));
  assert.deepEqual(rv.collaborators, []);
  assert.deepEqual(rv.unmatchedPeople, ['佳维']);
});

test('★明确负责人或客户未命中时形成权威归属阻断，不能静默回退', () => {
  const rv = make(
    '标题：X\n日期：7/3\n负责人：顾源源\n客户：汇丰\n背景：y',
    D(),
  );
  assert.deepEqual(getBatchAuthorityBlockers(rv), [
    { kind: 'owner', name: '顾源源' },
    { kind: 'client', name: '汇丰' },
  ]);
});

test('没有明确负责人和客户时不形成预检阻断，负责人留给后端权威 actor 补全', () => {
  const rv = make('标题：X\n日期：7/3\n背景：y', D());
  assert.deepEqual(getBatchAuthorityBlockers(rv), []);
});

test('归一化: 括注/大小写/空格 不影响精确匹配', () => {
  const rv = make('标题：X\n日期：7/3\n负责人：庆华\n背景：y', D([{ id: 'emp_3', fullName: '庆华（AI）' }]));
  assert.equal(rv.ownerId, 'emp_3');
});

test('负责人不重复进协作者', () => {
  const rv = make(
    '标题：X\n日期：7/3\n负责人：顾源源\n协作者：顾源源、蚊子\n背景：y',
    D([{ id: 'emp_1', fullName: '顾源源' }, { id: 'emp_2', fullName: '蚊子' }]),
  );
  assert.equal(rv.ownerId, 'emp_1');
  assert.deepEqual(rv.collaborators, [{ id: 'emp_2', name: '蚊子' }]);
});

test('appendUnmatchedToDesc: 空时不动, 有时追加', () => {
  assert.equal(appendUnmatchedToDesc('背景', []), '背景');
  assert.ok(appendUnmatchedToDesc('背景', ['保罗']).includes('保罗'));
});
