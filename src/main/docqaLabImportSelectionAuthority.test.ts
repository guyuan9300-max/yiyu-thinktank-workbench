import assert from 'node:assert/strict';
import test from 'node:test';
import {
  DOCQA_LAB_IMPORT_SELECTION_CONTRACT,
  DocqaLabImportSelectionAuthority,
  type DocqaLabImportSelectionArm,
  type DocqaLabImportSelectionStageId,
  type DocqaLabReplayLedger,
} from './docqaLabImportSelectionAuthority';

const NOW = Date.parse('2026-07-23T08:00:00.000Z');
const S02 = 'DOCQA-LC-S02-IMPORT-V1' as const;
const S20 = 'DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2' as const;

function createLedger(): DocqaLabReplayLedger {
  return {
    observationPermits: new Set(),
    observationRequestIds: new Set(),
    uiActionIds: new Set(),
  };
}

function identity(index: number) {
  const suffix = index.toString(16).padStart(12, '0');
  return {
    observationPermit: `permit_${index.toString(16).padStart(32, '0')}`,
    observationRequestId: `request-import-${index}`,
    uiActionId: `lab-ui-00000000-0000-4000-8000-${suffix}`,
  };
}

function arm(
  stageId: DocqaLabImportSelectionStageId,
  index: number,
  overrides: Partial<DocqaLabImportSelectionArm> = {},
): DocqaLabImportSelectionArm {
  return {
    contract: DOCQA_LAB_IMPORT_SELECTION_CONTRACT,
    stageId,
    ...identity(index),
    expiresAt: new Date(NOW + 60_000).toISOString(),
    ...overrides,
  };
}

function binding(value: DocqaLabImportSelectionArm, overrides: Record<string, unknown> = {}) {
  return {
    stageId: value.stageId,
    uiActionId: value.uiActionId,
    expiresAtMs: Date.parse(value.expiresAt),
    ...overrides,
  };
}

test('未武装时选择文件必定失败', () => {
  const authority = new DocqaLabImportSelectionAuthority(createLedger());
  assert.throws(() => authority.consume(7, {}, NOW), /缺少一次性文件选择许可/);
});

test('错误 sender 会烧毁许可，随后无法用正确 sender 补救或重放', () => {
  const ledger = createLedger();
  const authority = new DocqaLabImportSelectionAuthority(ledger);
  const request = arm(S02, 1);
  authority.arm(request, 7, NOW);
  assert.throws(() => authority.consume(8, binding(request), NOW), /不属于当前页面/);
  assert.throws(() => authority.consume(7, binding(request), NOW), /缺少一次性/);
  assert.throws(() => authority.arm(request, 7, NOW), /已经使用/);
});

test('错误阶段和错误点击编号均失败关闭且不能修正参数重试', () => {
  const authority = new DocqaLabImportSelectionAuthority(createLedger());
  const request1 = arm(S02, 2);
  authority.arm(request1, 7, NOW);
  assert.throws(
    () => authority.consume(7, binding(request1, { stageId: S20 }), NOW),
    /阶段或有效期/,
  );
  assert.throws(() => authority.consume(7, binding(request1), NOW), /缺少一次性/);

  const request2 = arm(S20, 3);
  authority.arm(request2, 7, NOW);
  assert.throws(
    () => authority.consume(7, binding(request2, {
      uiActionId: identity(99).uiActionId,
    }), NOW),
    /真实点击/,
  );
  assert.throws(() => authority.consume(7, binding(request2), NOW), /缺少一次性/);
});

test('点击有效期必须与 arm 精确相等，不能只凭双方仍未过期', () => {
  const authority = new DocqaLabImportSelectionAuthority(createLedger());
  const request = arm(S02, 18);
  authority.arm(request, 7, NOW);
  assert.throws(
    () => authority.consume(7, binding(request, {
      expiresAtMs: Date.parse(request.expiresAt) - 1,
    }), NOW),
    /阶段或有效期/,
  );
  assert.throws(() => authority.consume(7, binding(request), NOW), /缺少一次性/);
});

test('过期 arm、超长 arm 和消费时过期均失败', () => {
  const authority = new DocqaLabImportSelectionAuthority(createLedger());
  assert.throws(
    () => authority.arm(arm(S02, 4, {
      expiresAt: new Date(NOW).toISOString(),
    }), 7, NOW),
    /无效或过期/,
  );
  assert.throws(
    () => authority.arm(arm(S02, 5, {
      expiresAt: new Date(NOW + 300_001).toISOString(),
    }), 7, NOW),
    /无效或过期/,
  );

  const request = arm(S02, 6);
  authority.arm(request, 7, NOW);
  assert.throws(
    () => authority.consume(7, binding(request), NOW + 60_000),
    /已经过期/,
  );
  assert.throws(() => authority.arm(request, 7, NOW), /已经使用/);
});

test('成功消费也只能一次，permit/request/uiAction 任一重用都被拒绝', () => {
  const ledger = createLedger();
  const authority = new DocqaLabImportSelectionAuthority(ledger);
  const request = arm(S02, 7);
  assert.equal(authority.arm(request, 7, NOW).stageId, S02);
  assert.equal(authority.consume(7, binding(request), NOW).stageId, S02);
  assert.throws(() => authority.consume(7, binding(request), NOW), /缺少一次性/);
  assert.throws(() => authority.arm(request, 7, NOW), /已经使用/);
  assert.throws(
    () => authority.arm(arm(S20, 8, {
      observationPermit: request.observationPermit,
    }), 7, NOW),
    /已经使用/,
  );
  assert.throws(
    () => authority.arm(arm(S20, 9, {
      observationRequestId: request.observationRequestId,
    }), 7, NOW),
    /已经使用/,
  );
  assert.throws(
    () => authority.arm(arm(S20, 10, {
      uiActionId: request.uiActionId,
    }), 7, NOW),
    /已经使用/,
  );
});

test('跨 arm 共用 token 被共享重放账本拒绝', () => {
  const ledger = createLedger();
  const authority = new DocqaLabImportSelectionAuthority(ledger);
  const priorOpenIdentity = identity(11);
  ledger.observationPermits.add(priorOpenIdentity.observationPermit);
  ledger.observationRequestIds.add(priorOpenIdentity.observationRequestId);
  ledger.uiActionIds.add(priorOpenIdentity.uiActionId);
  assert.throws(
    () => authority.arm(arm(S02, 11), 7, NOW),
    /已经使用/,
  );
});

test('原文观察与导入选择不能同时武装，已有导入也不能被覆盖', () => {
  const authority = new DocqaLabImportSelectionAuthority(createLedger());
  assert.throws(
    () => authority.arm(arm(S02, 12), 7, NOW, true),
    /原文观察许可/,
  );

  authority.arm(arm(S02, 13), 7, NOW);
  assert.throws(() => authority.assertNoLiveArm(NOW), /禁止同时武装其他通道/);
  assert.throws(
    () => authority.arm(arm(S20, 14), 7, NOW),
    /禁止同时武装其他通道/,
  );
});

test('S02 与 S20 不可互换，各自只接受相同阶段点击', () => {
  const authority = new DocqaLabImportSelectionAuthority(createLedger());
  const v1 = arm(S02, 15);
  authority.arm(v1, 7, NOW);
  assert.equal(authority.consume(7, binding(v1), NOW).stageId, S02);

  const v2 = arm(S20, 16);
  authority.arm(v2, 7, NOW);
  assert.throws(
    () => authority.consume(7, binding(v2, { stageId: S02 }), NOW),
    /阶段或有效期/,
  );
});

test('严格对象拒绝未声明字段，避免观察器夹带选择路径', () => {
  const authority = new DocqaLabImportSelectionAuthority(createLedger());
  assert.throws(
    () => authority.arm({
      ...arm(S02, 17),
      filePath: '/tmp/attacker-controlled.docx',
    }, 7, NOW),
    /字段不属于冻结合同/,
  );
});
