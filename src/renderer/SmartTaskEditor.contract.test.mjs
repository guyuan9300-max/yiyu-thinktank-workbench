import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const appPath = new URL('./App.tsx', import.meta.url);
const apiPath = new URL('./lib/api.ts', import.meta.url);
const diagnosticsPath = new URL('./components/tasks/SmartTaskContextDiagnostics.tsx', import.meta.url);
const draftPath = new URL('../shared/smartTaskDraft.ts', import.meta.url);
const legacyBatchPanelPath = new URL('./components/ai_command/BatchTaskImportPanel.tsx', import.meta.url);

function readApp() {
  return readFileSync(appPath, 'utf8');
}

function expectMatch(source, pattern, message) {
  assert.equal(pattern.test(source), true, message || `缺少契约：${pattern}`);
}

function expectNoMatch(source, pattern, message) {
  assert.equal(pattern.test(source), false, message || `仍存在禁用契约：${pattern}`);
}

function buttonContaining(app, label) {
  const labelIndex = app.indexOf(label);
  assert.notEqual(labelIndex, -1, `找不到按钮文案：${label}`);
  const buttonStart = app.lastIndexOf('<button', labelIndex);
  const buttonEnd = app.indexOf('</button>', labelIndex);
  assert.ok(buttonStart >= 0 && buttonEnd > labelIndex, `无法定位按钮：${label}`);
  return app.slice(buttonStart, buttonEnd + '</button>'.length);
}

test('任务页不再挂载旧 AI 工作指令、快速建任务和批量导入入口', () => {
  const app = readApp();
  expectNoMatch(app, /AI 工作指令 — 快速建任务/);
  expectNoMatch(app, /aria-label="打开 AI 工作指令"/);
  expectNoMatch(app, /onBatchTasksCreated=/);
  expectNoMatch(app, /<AICommandModal/);
  expectNoMatch(app, /components\/ai_command\/AICommandModal/);
});

test('智能转任务只有 AI 回答下方一个入口', () => {
  const app = readApp();
  assert.equal((app.match(/>\s*智能转任务\s*</g) || []).length, 1);
  expectNoMatch(app, /data-task07-entry="batch-draft"/);
  expectNoMatch(app, /aria-label="批量建任务"/);
  expectNoMatch(app, />\s*转化成任务\s*</);
  expectNoMatch(app, />\s*转为任务\s*</);
  expectNoMatch(app, /card\.actionType === 'create_task'/);
});

test('不再导入、打开或挂载独立 SmartTaskEditor 候选表格', () => {
  const app = readApp();
  expectNoMatch(app, /SmartTaskEditorHost/);
  expectNoMatch(app, /openSmartTaskEditor/);
  expectNoMatch(app, /components\/tasks\/SmartTaskEditorPanel/);
  expectNoMatch(app, /data-write-gate=\{SMART_TASK_WRITE_GATE\}/);
});

test('回答入口只取用户当前看见的 msg.content，并进入现有工作台智能编辑', () => {
  const app = readApp();
  const entry = buttonContaining(app, '<Sparkles size={14} /> 智能转任务');
  assert.match(entry, /!currentClientId/);
  assert.match(entry, /clientWorkspaceInlineEditor !== null/);
  assert.match(entry, /cleanChatOutput\(msg\.content\)/);
  assert.doesNotMatch(entry, /structuredData\?\.analysis/);
  assert.match(entry, /setClientWorkspaceInlineEditor/);
  assert.match(entry, /content:\s*source/);
});

test('入口先展示原文，再把整段原文作为选区交给既有智能编辑 AI 重写', () => {
  const app = readApp();
  const selectionIndex = app.indexOf('selectionText: normalizedSource');
  assert.notEqual(selectionIndex, -1, '智能转任务没有把整段回答作为选区提交');
  const flow = app.slice(Math.max(0, selectionIndex - 2600), selectionIndex + 2600);
  const openIndex = flow.indexOf('setClientWorkspaceInlineEditor');
  const requestIndex = flow.indexOf('await documentAiAction');
  assert.ok(openIndex >= 0, '调用大模型前没有打开现有智能编辑器');
  assert.ok(requestIndex > openIndex, '必须先把原文展示在智能编辑器，再调用大模型');
  assert.match(flow, /content:\s*normalizedSource/);
  assert.match(flow, /documentAiAction\(currentClientId/);
  assert.match(flow, /action:\s*'task_format'/);
  assert.match(flow, /content:\s*normalizedSource/);
  assert.match(flow, /selectionText:\s*normalizedSource/);
  assert.match(flow, /任务标题/);
  assert.match(flow, /任务背景/);
  assert.match(flow, /负责人/);
  assert.match(flow, /协作者/);
  assert.match(flow, /开始日期/);
  assert.match(flow, /截止日期/);
  assert.match(flow, /优先级/);
  assert.match(flow, /客户、项目/);
  assert.match(flow, /事件线/);
  assert.match(flow, /部门计划/);
  assert.match(flow, /来源材料/);
});

test('模型结果必须经过前端十二字段结构门，客户与项目不能再使用含糊字段', () => {
  const app = readApp();
  const selectionIndex = app.indexOf('selectionText: normalizedSource');
  assert.notEqual(selectionIndex, -1, '无法定位智能转任务生成流程');
  const flow = app.slice(Math.max(0, selectionIndex - 2600), selectionIndex + 5200);
  expectMatch(flow, /inspectSmartTaskDocument\(result\.content,\s*\{\s*requireTwelveFields:\s*true\s*\}\)/);
  expectMatch(flow, /issue\.code === 'missing_fields'/);
  expectMatch(flow, /issue\.code === 'ambiguous_client_project'/);
  expectNoMatch(flow, /客户或项目/);
});

test('DCCS 接口未冻结时如实显示未接通，不扫描数据库或按名称绑定', () => {
  const app = readApp();
  expectMatch(app, /<SmartTaskContextDiagnostics view=\{clientWorkspaceInlineEditor\.smartTaskContextView\}/);
  const diagnostics = readFileSync(diagnosticsPath, 'utf8');
  expectMatch(diagnostics, /数据中心补全：等待只读接口/);
  expectMatch(diagnostics, /不会扫描数据库，也不会按名称自动绑定/);
  expectMatch(diagnostics, /data-write-gate=\{SMART_TASK_WRITE_GATE\}/);
  expectMatch(diagnostics, /data-context-write-gate=\{view\.writeGate\}/);
  expectMatch(diagnostics, /data-task-domain-contract=\{SMART_TASK_DOMAIN_CONTRACT_ID\}/);
  expectMatch(diagnostics, /SMART_TASK_DOMAIN_CONTRACT_LABEL/);
  expectNoMatch(diagnostics, /createTask|importTask|documentAiAction|fetch\(/);
});

test('活动界面、只读状态条与候选草稿共用唯一合同锁，正式导入动作不存在', () => {
  const app = readApp();
  const diagnostics = readFileSync(diagnosticsPath, 'utf8');
  const draft = readFileSync(draftPath, 'utf8');
  expectMatch(draft, /SMART_TASK_WRITE_GATE[^=]*=\s*'contract_locked'/);
  expectMatch(draft, /TASK-DOMAIN-USER-DECISIONS-v0\.1\.0-manifest-20260721/);
  expectMatch(diagnostics, /SMART_TASK_WRITE_GATE/);
  expectMatch(diagnostics, /SMART_TASK_DOMAIN_CONTRACT_ID/);
  expectNoMatch(app, />\s*智能导入任务\s*</);
  expectNoMatch(app, /handleSmartTaskImport|commitSmartTask|submitSmartTask/);
});

test('旧批量直写实现即使仍在源码中，也不能从任何活动入口到达', () => {
  const app = readApp();
  const modal = readFileSync(new URL('./components/ai_command/AICommandModal.tsx', import.meta.url), 'utf8');
  const legacyBatchPanel = readFileSync(legacyBatchPanelPath, 'utf8');
  expectMatch(legacyBatchPanel, /createTask/);
  expectNoMatch(app, /<BatchTaskImportPanel|components\/ai_command\/BatchTaskImportPanel/);
  expectNoMatch(app, /<AICommandModal|components\/ai_command\/AICommandModal/);
  expectNoMatch(modal, /BatchTaskImportPanel/);
});

test('任务列表与日历只投影同一 tasks 权威集合，未授权表面和仅发起人都不能本地猜测放行', () => {
  const app = readApp();
  expectMatch(app, /const baseListTasks\s*=\s*useMemo\([\s\S]{0,220}tasks\.filter[\s\S]{0,220}canDisplayTaskOnSurface\(task, 'taskList'\)/);
  expectMatch(app, /const baseCalendarTasks\s*=\s*useMemo\(\(\) => tasks\.filter[\s\S]{0,220}canDisplayTaskOnSurface\(task, 'calendar'\)/);
  const calendarProjection = readFileSync(new URL('../shared/taskCalendarPresentation.ts', import.meta.url), 'utf8');
  expectMatch(calendarProjection, /return task\.viewerSurfaces\?\.\[surface\] === true/);
  expectNoMatch(calendarProjection, /creatorId|ownerId|collaborator/);
});

test('生成期间在原有智能编辑页面显示状态，成功后仍是可编辑文档', () => {
  const app = readApp();
  expectMatch(app, /正在智能生成任务/);
  expectMatch(app, /smartTaskGenerationStatus[^\n]*'generating'/);
  expectMatch(app, /smartTaskGenerationStatus[^\n]*'ready'/);
  expectMatch(app, /content:\s*result\.content/);
  expectMatch(app, /<RichTextDocumentEditor/);
  expectNoMatch(app, /可编辑任务表/);
  expectNoMatch(app, /确认并导入（合同锁定）/);
});

test('生成期间现有 RichTextDocumentEditor 必须只读，完成或失败后才恢复编辑', () => {
  const app = readApp();
  const editorStart = app.indexOf('<RichTextDocumentEditor');
  const editorEnd = app.indexOf('/>', editorStart);
  assert.ok(editorStart >= 0 && editorEnd > editorStart, '找不到工作台 RichTextDocumentEditor');
  const editor = app.slice(editorStart, editorEnd);
  expectMatch(
    editor,
    /readOnly=\{[^}]*smartTaskGenerationStatus\s*===\s*'generating'[^}]*\}/,
    '智能任务生成期间编辑器没有切为 readOnly',
  );
  expectMatch(
    app,
    /disabled=\{[\s\S]{0,500}smartTaskGenerationStatus\s*===\s*'generating'[\s\S]{0,500}smartTaskContextView[\s\S]{0,200}!clientWorkspaceInlineEditor\.smartTaskContextView\.canCommit[\s\S]{0,700}\{clientWorkspaceInlineEditor\.sourceDocumentId \? '保存修改' : '保存到项目文档库'\}/,
    '生成期间仍可把临时原文误存为正式项目文档',
  );
  expectMatch(
    app,
    /smartTaskContextView[\s\S]{0,200}!clientWorkspaceInlineEditor\.smartTaskContextView\.canCommit[\s\S]{0,300}当前不能保存或导入任务/,
    'DCCS 写入门仍只是展示，没有在保存动作入口 fail closed',
  );
});

test('超过 12000 字时显式失败并在 documentAiAction 之前 return', () => {
  const app = readApp();
  const selectionIndex = app.indexOf('selectionText: normalizedSource');
  assert.notEqual(selectionIndex, -1, '无法定位智能转任务生成流程');
  const flow = app.slice(Math.max(0, selectionIndex - 4200), selectionIndex + 3200);
  const guardIndex = flow.search(/Array\.from\(normalizedSource\)\.length\s*>\s*(?:12_000|12000)/);
  const requestIndex = flow.indexOf('await documentAiAction');
  assert.ok(guardIndex >= 0, '缺少大于 12000 字的前置硬门');
  assert.ok(requestIndex > guardIndex, '长度检查必须发生在模型调用之前');
  const rejectedBranch = flow.slice(guardIndex, requestIndex);
  expectMatch(rejectedBranch, /smartTaskGenerationStatus:\s*'failed'/);
  expectMatch(rejectedBranch, /(?:12000|12,000)/, '超长失败状态没有向用户说明 12000 字限制');
  expectMatch(rejectedBranch, /return;/, '超长分支没有 return，仍可能调用模型');
  expectNoMatch(rejectedBranch, /documentAiAction/, '超长分支不得调用模型');
});

test('每次生成使用 runId，成功和失败回写前都拦截 stale run', () => {
  const app = readApp();
  expectMatch(app, /const smartTaskGenerationRunIdRef\s*=\s*useRef\(0\)/);
  const selectionIndex = app.indexOf('selectionText: normalizedSource');
  assert.notEqual(selectionIndex, -1, '无法定位智能转任务生成流程');
  const flow = app.slice(Math.max(0, selectionIndex - 4200), selectionIndex + 6200);
  expectMatch(flow, /const runId\s*=\s*\+\+smartTaskGenerationRunIdRef\.current/);
  const requestIndex = flow.indexOf('await documentAiAction');
  const firstStaleGuard = flow.indexOf('runId !== smartTaskGenerationRunIdRef.current', requestIndex);
  const successWrite = flow.indexOf('content: result.content', requestIndex);
  assert.ok(requestIndex >= 0, '缺少模型调用');
  assert.ok(firstStaleGuard > requestIndex, '模型返回后没有先检查 runId');
  assert.ok(successWrite > firstStaleGuard, '成功内容在 stale guard 之前被写回');
  assert.ok(
    (flow.match(/runId !== smartTaskGenerationRunIdRef\.current/g) || []).length >= 2,
    '成功与失败路径都必须阻止旧 run 产生副作用',
  );
});

test('失败状态提供明确的重试按钮，并复用智能任务生成 handler', () => {
  const app = readApp();
  expectMatch(app, /const retrySmartTaskGeneration\s*=/, '缺少失败后的重试 handler');
  const retryButton = buttonContaining(app, '重试生成');
  expectMatch(retryButton, /onClick=/);
  expectMatch(retryButton, /retrySmartTaskGeneration/);
  expectMatch(retryButton, /smartTaskGenerationStatus\s*===\s*'failed'/);
});

test('返回工作台关闭编辑器时使旧请求失效并中止网络请求', () => {
  const app = readApp();
  const closeButton = buttonContaining(app, '返回工作台');
  const invalidateIndex = closeButton.indexOf('smartTaskGenerationRunIdRef.current += 1');
  const closeIndex = closeButton.indexOf('setClientWorkspaceInlineEditor(null)');
  assert.ok(invalidateIndex >= 0, '关闭编辑器前没有使旧 run 失效');
  assert.ok(closeIndex > invalidateIndex, '必须先失效旧 run，再关闭编辑器');
  assert.match(closeButton, /smartTaskGenerationAbortRef\.current\?\.abort\(\)/);
});

test('生成失败只标记错误并保留已打开的回答原文', () => {
  const app = readApp();
  const selectionIndex = app.indexOf('selectionText: normalizedSource');
  assert.notEqual(selectionIndex, -1, '无法定位智能转任务生成流程');
  const flow = app.slice(Math.max(0, selectionIndex - 2600), selectionIndex + 4200);
  const catchIndex = flow.indexOf('catch');
  assert.notEqual(catchIndex, -1, '生成流程缺少失败处理');
  const failure = flow.slice(catchIndex);
  assert.match(failure, /smartTaskGenerationStatus:\s*'failed'/);
  assert.match(failure, /智能生成任务失败/);
  assert.match(failure, /\.\.\.prev/);
  assert.doesNotMatch(failure, /setClientWorkspaceInlineEditor\(null\)/);
  assert.doesNotMatch(failure, /content:\s*(?:''|null|undefined)/);
});

test('智能转任务可取消且禁用通用请求重试，避免单击放大为多次模型调用', () => {
  const app = readApp();
  const api = readFileSync(apiPath, 'utf8');
  expectMatch(app, /const smartTaskGenerationAbortRef\s*=\s*useRef<AbortController \| null>\(null\)/);
  expectMatch(app, /documentAiAction\([\s\S]*?signal:\s*abortController\.signal/);
  expectMatch(api, /documentAiAction\([\s\S]*?options:\s*\{ signal\?: AbortSignal \}/);
  expectMatch(api, /\{ disableRetries:\s*true \}/);
});

test('智能转任务仍不直接创建任务、事件线或调用旧直写接口', () => {
  const app = readApp();
  const api = readFileSync(apiPath, 'utf8');
  const entry = buttonContaining(app, '<Sparkles size={14} /> 智能转任务');
  assert.doesNotMatch(entry, /\bcreateTask\s*\(/);
  assert.doesNotMatch(entry, /\bcreateEventLine\s*\(/);
  expectNoMatch(app, /createWorkspaceAnswerActionTask/);
  expectNoMatch(api, /createWorkspaceAnswerActionTask/);
  expectNoMatch(api, /workspace-answer-action-cards\/\$\{encodeURIComponent\(messageId\)\}\/create-task/);
});
