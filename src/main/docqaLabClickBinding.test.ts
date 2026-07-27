import assert from 'node:assert/strict';
import test from 'node:test';

import { requireExactDocqaLabClickBinding } from './docqaLabClickBinding';

const ARMED = 'lab-ui-123e4567-e89b-42d3-a456-426614174000';

test('只接受观察器武装的同一个真实点击编号', () => {
  assert.equal(requireExactDocqaLabClickBinding(ARMED, ARMED), ARMED);
});

test('后台抢先调用缺少点击编号时失败关闭', () => {
  assert.throws(
    () => requireExactDocqaLabClickBinding(ARMED, undefined),
    /拒绝后台抢先调用/,
  );
});

test('错误、畸形和看似相近的点击编号均失败关闭', () => {
  for (const candidate of [
    null,
    '',
    'lab-ui-background',
    'lab-ui-123e4567-e89b-42d3-a456-426614174001',
  ]) {
    assert.throws(
      () => requireExactDocqaLabClickBinding(ARMED, candidate),
      /拒绝后台抢先调用/,
    );
  }
  assert.throws(
    () => requireExactDocqaLabClickBinding('not-an-armed-uuid', 'not-an-armed-uuid'),
    /拒绝后台抢先调用/,
  );
});
