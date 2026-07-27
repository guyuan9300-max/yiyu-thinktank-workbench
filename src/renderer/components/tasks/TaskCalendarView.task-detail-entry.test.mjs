import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import ts from 'typescript';

const componentUrl = new URL('./TaskCalendarView.tsx', import.meta.url);
const sourceText = readFileSync(componentUrl, 'utf8');
const sourceFile = ts.createSourceFile(
  componentUrl.pathname,
  sourceText,
  ts.ScriptTarget.Latest,
  true,
  ts.ScriptKind.TSX,
);

function visit(node, predicate, matches = []) {
  if (predicate(node)) matches.push(node);
  ts.forEachChild(node, (child) => {
    visit(child, predicate, matches);
  });
  return matches;
}

function callsNamed(name) {
  return visit(
    sourceFile,
    (node) => ts.isCallExpression(node) && node.expression.getText(sourceFile) === name,
  );
}

test('已有任务统一进入只读详情入口，空白日期仍使用编辑器创建任务', () => {
  assert.match(
    sourceText,
    /onOpenTaskDetail\?:\s*\(task:\s*Task\)\s*=>\s*void/,
    '日历需要独立的已有任务详情入口，不能复用新建任务编辑器',
  );

  const detailCalls = callsNamed('openExistingTask');
  assert.ok(detailCalls.length >= 8, '月历、周历及聚合任务入口都应统一调用 openExistingTask');
  assert.ok(
    detailCalls.some((call) => call.arguments[0]?.getText(sourceFile) === 'slot.task'),
    '月视图跨天任务应进入详情侧栏',
  );
  assert.ok(
    detailCalls.some((call) => call.arguments[0]?.getText(sourceFile) === 'hiddenItem.task'),
    '周视图聚合任务应进入详情侧栏',
  );

  const editorCalls = callsNamed('onOpenTaskEditor');
  const createCalls = editorCalls.filter(
    (call) => call.arguments[0]?.getText(sourceFile) === 'undefined',
  );
  assert.ok(createCalls.length >= 3, '空白日期与时间段仍应调用编辑器创建任务');

  const existingTaskEditorCalls = editorCalls.filter(
    (call) => call.arguments[0]?.getText(sourceFile) !== 'undefined',
  );
  assert.equal(
    existingTaskEditorCalls.length,
    1,
    '直接打开已有任务编辑器只能保留在详情入口的兼容回退中',
  );
  assert.equal(existingTaskEditorCalls[0]?.arguments[0]?.getText(sourceFile), 'task');
});
