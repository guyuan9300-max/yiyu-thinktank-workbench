const STAGE_ATTRIBUTE = 'data-yiyu-lab-stage-id';
const UI_ACTION_ATTRIBUTE = 'data-yiyu-lab-ui-action-id';
const EXPIRES_ATTRIBUTE = 'data-yiyu-lab-action-expires-at-ms';

export const DOCQA_LAB_STAGE_HEADER = 'X-Yiyu-Lab-Stage-Id';
export const DOCQA_LAB_UI_ACTION_HEADER = 'X-Yiyu-Lab-Ui-Action-Id';
export const DOCQA_LAB_ELECTRON_OPEN_STAGE_IDS = Object.freeze([
  'DOCQA-LC-S04-OPEN-V1-ORIGINAL',
  'DOCQA-LC-S08-OPEN-V1-CITATION',
  'DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION',
  'DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL',
  'DOCQA-LC-S25-OPEN-V2-CITATION',
  'DOCQA-LC-S26-OPEN-V2-ORIGINAL',
] as const);

type AttributeReader = {
  getAttribute(name: string): string | null;
};

export type DocqaLabUiActionBinding = Readonly<{
  stageId: string;
  uiActionId: string;
  expiresAtMs: number;
}>;

let pendingAction: DocqaLabUiActionBinding | null = null;
let claimedActions = new WeakSet<DocqaLabUiActionBinding>();

function isValidStageId(value: string): boolean {
  return /^DOCQA-LC-S\d{2}-[A-Z0-9-]+$/.test(value);
}

function isValidUiActionId(value: string): boolean {
  return /^lab-ui-[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value);
}

/**
 * 实验室证据链只接受“被观察器精确标记的真实点击”。标记只在 click 的同步派发
 * 期间存在；后台轮询、定时器和同路径 fetch 无法仅凭时间邻近取得动作编号。
 */
export function captureDocqaLabUiAction(
  target: AttributeReader,
  nowMs = Date.now(),
): boolean {
  const stageId = String(target.getAttribute(STAGE_ATTRIBUTE) || '');
  const uiActionId = String(target.getAttribute(UI_ACTION_ATTRIBUTE) || '');
  const expiresAtMs = Number(target.getAttribute(EXPIRES_ATTRIBUTE));
  if (
    !isValidStageId(stageId)
    || !isValidUiActionId(uiActionId)
    || !Number.isSafeInteger(expiresAtMs)
    || expiresAtMs <= nowMs
    || expiresAtMs > nowMs + 10 * 60_000
  ) {
    return false;
  }
  const action = Object.freeze({ stageId, uiActionId, expiresAtMs });
  pendingAction = action;
  // React 的 onClick 会在同一次 click 派发中同步执行。真正的处理器必须当场
  // claim；如果没有 claim，最迟到当前调用栈结束就销毁，绝不把动作编号留给
  // 后台轮询、定时器或随后发生的同路径请求。
  queueMicrotask(() => {
    if (pendingAction === action) pendingAction = null;
  });
  return true;
}

export function consumeDocqaLabUiActionHeaders(
  allowedStageIds: readonly string[],
  nowMs = Date.now(),
): Record<string, string> {
  const action = consumeDocqaLabUiActionBinding(allowedStageIds, nowMs);
  if (!action) return {};
  claimedActions.delete(action);
  return {
    [DOCQA_LAB_STAGE_HEADER]: action.stageId,
    [DOCQA_LAB_UI_ACTION_HEADER]: action.uiActionId,
  };
}

export function consumeDocqaLabUiActionBinding(
  allowedStageIds: readonly string[],
  nowMs = Date.now(),
): DocqaLabUiActionBinding | null {
  const action = pendingAction;
  pendingAction = null;
  if (
    !action
    || action.expiresAtMs <= nowMs
    || !allowedStageIds.includes(action.stageId)
  ) {
    return null;
  }
  claimedActions.add(action);
  return action;
}

export function withDocqaLabUiActionHeaders(
  options: RequestInit,
  allowedStageIds: readonly string[],
): RequestInit {
  const labHeaders = consumeDocqaLabUiActionHeaders(allowedStageIds);
  if (Object.keys(labHeaders).length === 0) return options;
  const headers = new Headers(options.headers ?? {});
  Object.entries(labHeaders).forEach(([name, value]) => headers.set(name, value));
  return { ...options, headers };
}

/**
 * 仅供已经在真实 onClick 中同步 claim 的异步流程使用。
 *
 * 绑定对象必须通过函数参数逐层传递；不得重新写回模块级状态。这样文件选择器等
 * 合法异步步骤可以完成，而同页面的后台请求没有机会“捡走”点击身份。
 */
export function withClaimedDocqaLabUiActionHeaders(
  options: RequestInit,
  action: DocqaLabUiActionBinding | null | undefined,
  allowedStageIds: readonly string[],
  nowMs = Date.now(),
): RequestInit {
  const wasClaimed = Boolean(action && claimedActions.delete(action));
  if (
    !action
    || !wasClaimed
    || action.expiresAtMs <= nowMs
    || !allowedStageIds.includes(action.stageId)
    || !isValidStageId(action.stageId)
    || !isValidUiActionId(action.uiActionId)
  ) {
    return options;
  }
  const headers = new Headers(options.headers ?? {});
  headers.set(DOCQA_LAB_STAGE_HEADER, action.stageId);
  headers.set(DOCQA_LAB_UI_ACTION_HEADER, action.uiActionId);
  return { ...options, headers };
}

export function resetDocqaLabUiActionForTest(): void {
  pendingAction = null;
  claimedActions = new WeakSet<DocqaLabUiActionBinding>();
}

if (typeof window !== 'undefined') {
  window.addEventListener('click', (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const marked = target.closest(`[${UI_ACTION_ATTRIBUTE}]`);
    if (marked) captureDocqaLabUiAction(marked);
  }, true);
}
