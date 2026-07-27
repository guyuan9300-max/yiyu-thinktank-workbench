import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import ts from 'typescript';

const componentUrl = new URL('./App.tsx', import.meta.url);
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

test('客户工作台回答卡不再提供加入数据库入口', () => {
  const actionIdentifiers = visit(
    sourceFile,
    (node) => ts.isIdentifier(node) && node.text === 'promoteWorkspaceAnswerToJudgment',
  );
  const databaseActionLabels = visit(
    sourceFile,
    (node) => ts.isStringLiteralLike(node) && node.text.includes('加入数据库'),
  );

  assert.equal(actionIdentifiers.length, 0);
  assert.equal(databaseActionLabels.length, 0);
});

test('移除数据库入口不会连带移除回答卡的其他常用动作', () => {
  const actionBar = visit(
    sourceFile,
    (node) => ts.isBinaryExpression(node)
      && node.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken
      && node.left.getText(sourceFile) === "msg.status !== 'loading'",
  )[0];
  assert.ok(actionBar, '未找到客户工作台回答卡动作栏');
  const actionBarText = actionBar.right.getText(sourceFile);

  assert.match(actionBarText, /canUseWorkspaceAnswerDerivative/);
  for (const label of ['复制', '收藏', '导出文件', '合并', '智能编辑', '智能转任务']) {
    assert.match(actionBarText, new RegExp(label));
  }
});
