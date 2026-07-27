import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');
const api = fs.readFileSync(new URL('./lib/api.ts', import.meta.url), 'utf8');

test('本机草稿不把无法使用的跨人员协作冒充为空收件箱', () => {
  const inboxStart = app.indexOf("{taskViewMode === 'inbox'");
  const calendarStart = app.indexOf("{taskViewMode === 'calendar'", inboxStart);
  assert.ok(inboxStart >= 0 && calendarStart > inboxStart);
  const inbox = app.slice(inboxStart, calendarStart);

  assert.match(inbox, /authState\.sessionMode !== 'cloud'/);
  assert.match(inbox, /连接组织后使用跨人员协作/);
  assert.match(inbox, /本机草稿只能创建由本人执行的任务/);
  assert.match(inbox, /不会伪造成员、邀请或待确认记录/);
  assert.match(inbox, /openCloudAuthModal\('login'\)/);
  assert.match(inbox, /当前页面不会把未连接状态冒充为空协作数据/);
});

test('退回请求封存用户填写的理由，失败时保留弹窗和理由供原地重试', () => {
  const handlerStart = app.indexOf('const confirmReject = async');
  const nextHandler = app.indexOf('const generateGlobalSummary', handlerStart);
  assert.ok(handlerStart >= 0 && nextHandler > handlerStart);
  const handler = app.slice(handlerStart, nextHandler);

  assert.match(handler, /const reasonSnapshot = rejectReason\.trim\(\)/);
  assert.match(handler, /rejectTask\(id, reasonSnapshot\)/);
  const requestPreparation = handler.slice(
    handler.indexOf('setIsRejectingTasks(true)'),
    handler.indexOf('const results = await Promise.allSettled'),
  );
  assert.doesNotMatch(requestPreparation, /setRejectReason\(''\)|setIsRejectModalOpen\(false\)/);
  const failedBranch = handler.slice(handler.indexOf('if (failedIds.length > 0)'));
  assert.match(failedBranch, /setRejectingTaskIds\(failedIds\)/);
  assert.doesNotMatch(
    failedBranch.slice(0, failedBranch.indexOf('if (succeededIds.length > 0)')),
    /setIsRejectModalOpen\(false\)|setRejectReason\(''\)/,
  );
  assert.match(handler, /if \(failedIds\.length === 0\)/);
  assert.match(handler, /setIsRejectModalOpen\(false\)/);
  assert.match(handler, /setRejectReason\(''\)/);
});

test('退回提交期间锁住关闭、编辑和重复提交', () => {
  assert.match(app, /if \(isRejectingTasks\) return/);
  assert.match(app, /disabled=\{isRejectingTasks\}/);
  assert.match(app, /\{isRejectingTasks \? '正在退回…' : '确认退回'\}/);
  assert.match(app, /const closeRejectTaskModal = \(\) => \{\s+if \(isRejectingTasks\) return;/);
});

test('协作收件箱服从后端投影，已退回邀请不会凭任务总状态复活', () => {
  const inboundStart = app.indexOf('const inboundPendingTasks = tasks.filter');
  const proposalStart = app.indexOf('const visibleProposals', inboundStart);
  assert.ok(inboundStart >= 0 && proposalStart > inboundStart);
  const projection = app.slice(inboundStart, proposalStart);

  assert.match(projection, /task\.viewerSurfaces\s+\?\s+task\.viewerSurfaces\.inboxInbound/);
  assert.match(projection, /task\.viewerInboxStatus !== 'returned'/);
  assert.match(projection, /task\.viewerSurfaces\s+\?\s+task\.viewerSurfaces\.inboxOutbound/);
});

test('接受与退回终态请求禁用通用写请求自动重试', () => {
  const confirmStart = api.indexOf('export async function confirmTask');
  const nextApi = api.indexOf('export async function approveTaskReview', confirmStart);
  assert.ok(confirmStart >= 0 && nextApi > confirmStart);
  const collaborationApis = api.slice(confirmStart, nextApi);

  assert.match(collaborationApis, /tasks\/\$\{id\}\/confirm/);
  assert.match(collaborationApis, /tasks\/\$\{id\}\/reject/);
  assert.equal(
    (collaborationApis.match(/\{ disableRetries: true \}/g) || []).length,
    2,
    'both terminal collaboration writes must avoid implicit duplicate delivery',
  );
});
