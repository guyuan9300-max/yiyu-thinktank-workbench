const DOCQA_LAB_UI_ACTION_PATTERN =
  /^lab-ui-[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

/**
 * 隔离实验室的 Electron 原文/引用读取必须来自观察器刚刚标记的那一次真实点击。
 *
 * 这里故意不接受“同一页面、同一用途、时间接近”作为替代证据：后台任务即使调用
 * 同一 IPC，也拿不到捕获阶段生成的一次性点击编号，因此只能失败关闭。
 */
export function requireExactDocqaLabClickBinding(
  armedUiActionId: string,
  clickedUiActionId: unknown,
): string {
  if (
    !DOCQA_LAB_UI_ACTION_PATTERN.test(armedUiActionId)
    || typeof clickedUiActionId !== 'string'
    || clickedUiActionId !== armedUiActionId
  ) {
    throw new Error('LAB 原文打开不是已武装的真实点击，拒绝后台抢先调用');
  }
  return clickedUiActionId;
}
