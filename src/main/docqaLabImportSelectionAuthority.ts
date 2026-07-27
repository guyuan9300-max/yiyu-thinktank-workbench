import { requireExactDocqaLabClickBinding } from './docqaLabClickBinding.js';

export const DOCQA_LAB_IMPORT_SELECTION_CONTRACT =
  'DOCQA-LAB-ELECTRON-IMPORT-SELECTION-v1' as const;

export const DOCQA_LAB_IMPORT_SELECTION_STAGES = [
  'DOCQA-LC-S02-IMPORT-V1',
  'DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2',
] as const;

export type DocqaLabImportSelectionStageId =
  (typeof DOCQA_LAB_IMPORT_SELECTION_STAGES)[number];

export interface DocqaLabReplayLedger {
  observationPermits: Set<string>;
  observationRequestIds: Set<string>;
  uiActionIds: Set<string>;
}

export interface DocqaLabImportSelectionArm {
  contract: typeof DOCQA_LAB_IMPORT_SELECTION_CONTRACT;
  stageId: DocqaLabImportSelectionStageId;
  observationPermit: string;
  observationRequestId: string;
  uiActionId: string;
  expiresAt: string;
}

export interface ArmedDocqaLabImportSelection extends DocqaLabImportSelectionArm {
  senderId: number;
  expiresAtMs: number;
}

const PERMIT_PATTERN = /^[A-Za-z0-9_-]{32,128}$/;
const CORRELATION_PATTERN = /^[A-Za-z0-9:_-]{8,160}$/;
const IMPORT_STAGES = new Set<string>(DOCQA_LAB_IMPORT_SELECTION_STAGES);
const ARM_KEYS = [
  'contract',
  'expiresAt',
  'observationPermit',
  'observationRequestId',
  'stageId',
  'uiActionId',
] as const;
const BINDING_KEYS = ['expiresAtMs', 'stageId', 'uiActionId'] as const;

function hasExactKeys(value: Record<string, unknown>, expected: readonly string[]): boolean {
  return JSON.stringify(Object.keys(value).sort()) === JSON.stringify([...expected].sort());
}

/**
 * 一次性隔离实验导入选择状态机。
 *
 * 它只负责授权“真实点击 -> Electron 文件选择”这一小段，不读取文件，也不碰数据库。
 * 任意一次消费尝试都会先烧毁令牌；错误 sender、阶段、点击或过期后均不能修正参数重放。
 */
export class DocqaLabImportSelectionAuthority {
  private armed: ArmedDocqaLabImportSelection | null = null;

  constructor(private readonly replay: DocqaLabReplayLedger) {}

  hasLiveArm(nowMs = Date.now()): boolean {
    return Boolean(this.armed && this.armed.expiresAtMs > nowMs);
  }

  /**
   * 供另一个 Electron 权威通道（原文/引用打开）建立互斥门。
   * 过期许可会被烧毁，仍有效的许可会阻止同时武装。
   */
  assertNoLiveArm(nowMs = Date.now()): void {
    if (!this.armed) return;
    if (this.armed.expiresAtMs > nowMs) {
      throw new Error('已有尚未消费的 LAB 导入选择许可，禁止同时武装其他通道');
    }
    this.consumeReplayIdentity(this.armed);
    this.armed = null;
  }

  arm(
    value: unknown,
    senderId: number,
    nowMs = Date.now(),
    otherAuthorityHasLiveArm = false,
  ): ArmedDocqaLabImportSelection {
    if (otherAuthorityHasLiveArm) {
      throw new Error('已有尚未消费的 LAB 原文观察许可，禁止同时武装导入');
    }
    this.assertNoLiveArm(nowMs);
    const armed = this.parseStrictArm(value, senderId, nowMs);
    this.armed = armed;
    return armed;
  }

  consume(
    senderId: number,
    binding: unknown,
    nowMs = Date.now(),
  ): ArmedDocqaLabImportSelection {
    const armed = this.armed;
    // 任意一次选择尝试都销毁许可，保证失败后也不能修正参数重放。
    this.armed = null;
    if (!armed) throw new Error('LAB 导入缺少一次性文件选择许可');
    this.consumeReplayIdentity(armed);
    if (armed.senderId !== senderId) {
      throw new Error('LAB 导入选择许可不属于当前页面');
    }
    if (armed.expiresAtMs <= nowMs) {
      throw new Error('LAB 导入选择许可已经过期');
    }
    if (!binding || typeof binding !== 'object' || Array.isArray(binding)) {
      throw new Error('LAB 导入必须来自被观察器标记的真实前台点击');
    }
    const raw = binding as Record<string, unknown>;
    if (!hasExactKeys(raw, BINDING_KEYS)) {
      throw new Error('LAB 导入点击绑定字段不属于冻结合同');
    }
    const expiresAtMs = Number(raw.expiresAtMs);
    if (
      String(raw.stageId || '') !== armed.stageId
      || !Number.isSafeInteger(expiresAtMs)
      || expiresAtMs !== armed.expiresAtMs
      || expiresAtMs <= nowMs
      || expiresAtMs > nowMs + 10 * 60_000
    ) {
      throw new Error('LAB 导入点击阶段或有效期与已武装许可不一致');
    }
    requireExactDocqaLabClickBinding(armed.uiActionId, raw.uiActionId);
    return armed;
  }

  private parseStrictArm(
    value: unknown,
    senderId: number,
    nowMs: number,
  ): ArmedDocqaLabImportSelection {
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      throw new Error('LAB 导入选择许可必须是严格对象');
    }
    const raw = value as Record<string, unknown>;
    if (!hasExactKeys(raw, ARM_KEYS)) {
      throw new Error('LAB 导入选择许可字段不属于冻结合同');
    }
    if (raw.contract !== DOCQA_LAB_IMPORT_SELECTION_CONTRACT) {
      throw new Error('LAB 导入选择许可合同版本无效');
    }
    if (
      typeof raw.stageId !== 'string'
      || typeof raw.observationPermit !== 'string'
      || typeof raw.observationRequestId !== 'string'
      || typeof raw.uiActionId !== 'string'
      || typeof raw.expiresAt !== 'string'
    ) {
      throw new Error('LAB 导入选择许可字段类型无效');
    }
    const stageId = raw.stageId as DocqaLabImportSelectionStageId;
    const expiresAtMs = Date.parse(raw.expiresAt);
    if (
      !IMPORT_STAGES.has(stageId)
      || !PERMIT_PATTERN.test(raw.observationPermit)
      || !CORRELATION_PATTERN.test(raw.observationRequestId)
      || !CORRELATION_PATTERN.test(raw.uiActionId)
      || raw.expiresAt.length > 64
      || !Number.isFinite(expiresAtMs)
      || expiresAtMs <= nowMs
      || expiresAtMs > nowMs + 300_000
    ) {
      throw new Error('LAB 导入选择许可无效或过期');
    }
    if (
      this.replay.observationPermits.has(raw.observationPermit)
      || this.replay.observationRequestIds.has(raw.observationRequestId)
      || this.replay.uiActionIds.has(raw.uiActionId)
    ) {
      throw new Error('LAB 导入选择许可或关联编号已经使用，拒绝重放');
    }
    return {
      contract: DOCQA_LAB_IMPORT_SELECTION_CONTRACT,
      stageId,
      observationPermit: raw.observationPermit,
      observationRequestId: raw.observationRequestId,
      uiActionId: raw.uiActionId,
      expiresAt: raw.expiresAt,
      expiresAtMs,
      senderId,
    };
  }

  private consumeReplayIdentity(value: ArmedDocqaLabImportSelection): void {
    this.replay.observationPermits.add(value.observationPermit);
    this.replay.observationRequestIds.add(value.observationRequestId);
    this.replay.uiActionIds.add(value.uiActionId);
  }
}
