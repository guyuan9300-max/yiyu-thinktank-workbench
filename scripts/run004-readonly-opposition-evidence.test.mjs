import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  Run004ReadonlyOppositionError,
  validateReadonlyOppositionResponsesForTest,
} from './run004-readonly-opposition-evidence.mjs';

const good = () => [
  ['current-v2-control', 200],
  ['superseded-v1-denied', 409],
  ['cross-client-denied', 404],
  ['foreign-document-denied', 404],
  ['duplicate-v2-import-without-new-permit-denied', 423],
  ['locked-task-write-denied', 423],
  ['external-model-probe-denied', 423],
  ['forged-observation-permit-denied', 423],
].map(([name, status]) => ({
  name,
  status,
  bodySha256: 'a'.repeat(64),
  bodyBytes: 20,
}));

test('accepts the complete read-only live opposition matrix', () => {
  assert.equal(validateReadonlyOppositionResponsesForTest(good()), true);
});

test('rejects a cross-client read that unexpectedly succeeds', () => {
  const cases = good();
  cases.find((item) => item.name === 'cross-client-denied').status = 200;
  assert.throws(
    () => validateReadonlyOppositionResponsesForTest(cases),
    (error) => error instanceof Run004ReadonlyOppositionError
      && error.code === 'OPPOSITION_UNEXPECTED_STATUS',
  );
});

test('rejects missing, duplicate, or unbounded response evidence', () => {
  assert.throws(
    () => validateReadonlyOppositionResponsesForTest(good().slice(1)),
    /用例数量不完整/,
  );
  const duplicate = good();
  duplicate[1] = { ...duplicate[0] };
  assert.throws(
    () => validateReadonlyOppositionResponsesForTest(duplicate),
    /未知或重复用例/,
  );
  const oversized = good();
  oversized[0].bodyBytes = 70 * 1024;
  assert.throws(
    () => validateReadonlyOppositionResponsesForTest(oversized),
    /有界原始响应证据/,
  );
});

test('source has no caller-controlled skip, expected-status, or network injection controls', () => {
  const source = fs.readFileSync(new URL('./run004-readonly-opposition-evidence.mjs', import.meta.url), 'utf8');
  assert.doesNotMatch(source, /skipOpposition|expectedStatuses|fetchImpl|WebSocketImpl/);
  assert.match(source, /external-model-probe-denied/);
  assert.match(source, /duplicate-v2-import-without-new-permit-denied/);
  assert.match(source, /authorityDigestAfter !== authorityDigestBefore/);
});
