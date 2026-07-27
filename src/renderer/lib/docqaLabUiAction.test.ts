import assert from 'node:assert/strict';
import test from 'node:test';

import {
  captureDocqaLabUiAction,
  consumeDocqaLabUiActionBinding,
  consumeDocqaLabUiActionHeaders,
  resetDocqaLabUiActionForTest,
  withClaimedDocqaLabUiActionHeaders,
  withDocqaLabUiActionHeaders,
} from './docqaLabUiAction';

const NOW = 2_000_000_000_000;
const STAGE = 'DOCQA-LC-S06-SEND-V1-QUESTION';
const ACTION = 'lab-ui-123e4567-e89b-42d3-a456-426614174000';

function target(values: Record<string, string>) {
  return {
    getAttribute(name: string) {
      return values[name] ?? null;
    },
  };
}

test.beforeEach(() => resetDocqaLabUiActionForTest());

test('只有完整且未过期的点击标记可产生一次性请求头', () => {
  assert.equal(captureDocqaLabUiAction(target({
    'data-yiyu-lab-stage-id': STAGE,
    'data-yiyu-lab-ui-action-id': ACTION,
    'data-yiyu-lab-action-expires-at-ms': String(NOW + 30_000),
  }), NOW), true);
  assert.deepEqual(consumeDocqaLabUiActionHeaders([STAGE], NOW), {
    'X-Yiyu-Lab-Stage-Id': STAGE,
    'X-Yiyu-Lab-Ui-Action-Id': ACTION,
  });
  assert.deepEqual(consumeDocqaLabUiActionHeaders([STAGE], NOW), {});
});

test('Electron 打开桥只能消费一次精确点击绑定', () => {
  assert.equal(captureDocqaLabUiAction(target({
    'data-yiyu-lab-stage-id': 'DOCQA-LC-S04-OPEN-V1-ORIGINAL',
    'data-yiyu-lab-ui-action-id': ACTION,
    'data-yiyu-lab-action-expires-at-ms': String(NOW + 30_000),
  }), NOW), true);
  assert.deepEqual(
    consumeDocqaLabUiActionBinding(['DOCQA-LC-S04-OPEN-V1-ORIGINAL'], NOW),
    {
      stageId: 'DOCQA-LC-S04-OPEN-V1-ORIGINAL',
      uiActionId: ACTION,
      expiresAtMs: NOW + 30_000,
    },
  );
  assert.equal(
    consumeDocqaLabUiActionBinding(['DOCQA-LC-S04-OPEN-V1-ORIGINAL'], NOW),
    null,
  );
});

test('点击派发结束仍未 claim 时立即销毁，延迟后台请求拿不到身份', async () => {
  assert.equal(captureDocqaLabUiAction(target({
    'data-yiyu-lab-stage-id': STAGE,
    'data-yiyu-lab-ui-action-id': ACTION,
    'data-yiyu-lab-action-expires-at-ms': String(NOW + 30_000),
  }), NOW), true);

  await Promise.resolve();

  assert.equal(consumeDocqaLabUiActionBinding([STAGE], NOW + 5_000), null);
  assert.deepEqual(consumeDocqaLabUiActionHeaders([STAGE], NOW + 5_000), {});
});

test('真实处理器同步 claim 后可显式跨异步步骤携带且全局不可再次消费', async () => {
  assert.equal(captureDocqaLabUiAction(target({
    'data-yiyu-lab-stage-id': 'DOCQA-LC-S02-IMPORT-V1',
    'data-yiyu-lab-ui-action-id': ACTION,
    'data-yiyu-lab-action-expires-at-ms': String(NOW + 30_000),
  }), NOW), true);
  const claimed = consumeDocqaLabUiActionBinding(['DOCQA-LC-S02-IMPORT-V1'], NOW);
  assert.ok(claimed);

  await Promise.resolve();

  assert.equal(consumeDocqaLabUiActionBinding(['DOCQA-LC-S02-IMPORT-V1'], NOW + 1), null);
  const tagged = withClaimedDocqaLabUiActionHeaders(
    { method: 'POST', headers: { 'Idempotency-Key': 'import-key' } },
    claimed,
    ['DOCQA-LC-S02-IMPORT-V1'],
    NOW + 1,
  );
  const headers = new Headers(tagged.headers);
  assert.equal(headers.get('Idempotency-Key'), 'import-key');
  assert.equal(headers.get('X-Yiyu-Lab-Stage-Id'), 'DOCQA-LC-S02-IMPORT-V1');
  assert.equal(headers.get('X-Yiyu-Lab-Ui-Action-Id'), ACTION);

  const replayed = withClaimedDocqaLabUiActionHeaders(
    { method: 'POST' },
    claimed,
    ['DOCQA-LC-S02-IMPORT-V1'],
    NOW + 2,
  );
  assert.equal(replayed.headers, undefined);

  assert.equal(captureDocqaLabUiAction(target({
    'data-yiyu-lab-stage-id': 'DOCQA-LC-S02-IMPORT-V1',
    'data-yiyu-lab-ui-action-id': ACTION,
    'data-yiyu-lab-action-expires-at-ms': String(NOW + 30_000),
  }), NOW), true);
  const wrongClaim = consumeDocqaLabUiActionBinding(['DOCQA-LC-S02-IMPORT-V1'], NOW);
  const wrongStage = withClaimedDocqaLabUiActionHeaders(
    { method: 'POST' },
    wrongClaim,
    ['DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2'],
    NOW + 1,
  );
  assert.equal(wrongStage.headers, undefined);
});

test('过期、畸形或阶段不匹配的标记全部 fail-closed', () => {
  assert.equal(captureDocqaLabUiAction(target({
    'data-yiyu-lab-stage-id': STAGE,
    'data-yiyu-lab-ui-action-id': 'guessable',
    'data-yiyu-lab-action-expires-at-ms': String(NOW + 30_000),
  }), NOW), false);
  assert.deepEqual(consumeDocqaLabUiActionHeaders([STAGE], NOW), {});

  assert.equal(captureDocqaLabUiAction(target({
    'data-yiyu-lab-stage-id': STAGE,
    'data-yiyu-lab-ui-action-id': ACTION,
    'data-yiyu-lab-action-expires-at-ms': String(NOW - 1),
  }), NOW), false);
  assert.deepEqual(consumeDocqaLabUiActionHeaders([STAGE], NOW), {});

  assert.equal(captureDocqaLabUiAction(target({
    'data-yiyu-lab-stage-id': STAGE,
    'data-yiyu-lab-ui-action-id': ACTION,
    'data-yiyu-lab-action-expires-at-ms': String(NOW + 30_000),
  }), NOW), true);
  assert.deepEqual(consumeDocqaLabUiActionHeaders(['DOCQA-LC-S23-SEND-V2-QUESTION'], NOW), {});
});

test('合并请求头时保留业务头，且不覆盖普通生产请求', () => {
  captureDocqaLabUiAction(target({
    'data-yiyu-lab-stage-id': STAGE,
    'data-yiyu-lab-ui-action-id': ACTION,
    'data-yiyu-lab-action-expires-at-ms': String(NOW + 30_000),
  }), NOW);
  const tagged = withDocqaLabUiActionHeaders({
    method: 'POST',
    headers: { 'Idempotency-Key': 'business-key' },
  }, [STAGE]);
  const headers = new Headers(tagged.headers);
  assert.equal(headers.get('Idempotency-Key'), 'business-key');
  assert.equal(headers.get('X-Yiyu-Lab-Stage-Id'), STAGE);
  assert.equal(headers.get('X-Yiyu-Lab-Ui-Action-Id'), ACTION);

  const ordinary = withDocqaLabUiActionHeaders({ method: 'POST' }, [STAGE]);
  assert.equal(ordinary.headers, undefined);
});
