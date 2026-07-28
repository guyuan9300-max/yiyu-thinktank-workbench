import assert from 'node:assert/strict';
import test from 'node:test';

import { resolveTemplateStepText } from './taskTemplate';

test('switching template steps replaces text still supplied by the previous step', () => {
  assert.equal(resolveTemplateStepText('测试1', '测试1', '测试2'), '测试2');
  assert.equal(resolveTemplateStepText('说明1', '说明1', '说明2'), '说明2');
});

test('switching template steps preserves text that the user has edited', () => {
  assert.equal(resolveTemplateStepText('人工修改标题', '测试1', '测试2'), '人工修改标题');
  assert.equal(resolveTemplateStepText('人工补充说明', '说明1', '说明2'), '人工补充说明');
});

test('an empty field accepts the newly selected step value', () => {
  assert.equal(resolveTemplateStepText('', '', '测试2'), '测试2');
});
