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

function variableDeclaration(name) {
  return visit(
    sourceFile,
    (node) => ts.isVariableDeclaration(node) && node.name.getText(sourceFile) === name,
  )[0];
}

function jsxAttributeExpressionText(node, name) {
  const attribute = node.attributes.properties.find(
    (candidate) => ts.isJsxAttribute(candidate) && candidate.name.getText(sourceFile) === name,
  );
  if (!attribute || !ts.isJsxAttribute(attribute) || !attribute.initializer) return '';
  if (!ts.isJsxExpression(attribute.initializer) || !attribute.initializer.expression) return '';
  return attribute.initializer.expression.getText(sourceFile);
}

test('待选择组织的令牌状态保存当次规范化云地址', () => {
  const declaration = visit(
    sourceFile,
    (node) => {
      if (!ts.isVariableDeclaration(node) || !ts.isArrayBindingPattern(node.name)) return false;
      const firstElement = node.name.elements[0];
      return ts.isBindingElement(firstElement)
        && firstElement.name.getText(sourceFile) === 'organizationSelection';
    },
  )[0];
  assert.ok(declaration?.initializer && ts.isCallExpression(declaration.initializer));

  const stateType = declaration.initializer.typeArguments?.[0]?.getText(sourceFile) || '';
  assert.match(stateType, /cloudApiUrl:\s*string/);

  const selectionAssignments = visit(
    sourceFile,
    (node) => ts.isCallExpression(node)
      && node.expression.getText(sourceFile) === 'setOrganizationSelection'
      && node.arguments.length === 1
      && ts.isObjectLiteralExpression(node.arguments[0]),
  );

  assert.equal(selectionAssignments.length, 3);
  assert.equal(
    selectionAssignments.every((call) => call.arguments[0].properties.some(
      (property) => ts.isShorthandPropertyAssignment(property)
        && property.name.getText(sourceFile) === 'cloudApiUrl',
    )),
    true,
  );
});

test('选择组织时只把令牌发送到签发它的云地址', () => {
  const handler = variableDeclaration('handleSelectOrganization');
  const handlerText = handler?.initializer?.getText(sourceFile) || '';

  assert.match(handlerText, /cloudApiUrl:\s*organizationSelection\.cloudApiUrl/);
  assert.doesNotMatch(handlerText, /cloudApiUrlFromHost\(cloudAuthForm\.cloudApiUrl\)/);
});

test('用户修改云地址时立即作废旧的组织选择上下文', () => {
  const cloudUrlInputs = visit(
    sourceFile,
    (node) => ts.isJsxSelfClosingElement(node)
      && node.tagName.getText(sourceFile) === 'input'
      && jsxAttributeExpressionText(node, 'value') === 'cloudAuthForm.cloudApiUrl',
  );

  assert.equal(cloudUrlInputs.length, 1);
  assert.match(
    jsxAttributeExpressionText(cloudUrlInputs[0], 'onChange'),
    /setOrganizationSelection\(null\)/,
  );
});
