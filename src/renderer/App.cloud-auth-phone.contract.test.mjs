import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('cloud registration makes the server-required phone field explicit', () => {
  assert.match(source, /labeledField\('手机号（必填）'/);
  assert.match(source, /用于手机号登录、身份唯一性校验和飞书成员匹配。/);
  assert.match(source, /Boolean\(cloudAuthForm\.phone\.trim\(\)\)/);
  assert.match(source, /throw new Error\('请填写手机号，建议填写飞书账号绑定手机号。'\)/);
});

test('cloud registration turns backend email validation details into a user-facing message', () => {
  assert.match(source, /not a valid email address\|value_error\[\^\]\*email\|email\[\^\]\*not valid/);
  assert.match(source, /请填写有效邮箱（例如 name@example\.com）。/);
});
