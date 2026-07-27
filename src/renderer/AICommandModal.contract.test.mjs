import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const app = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');
const modal = readFileSync(new URL('./components/ai_command/AICommandModal.tsx', import.meta.url), 'utf8');

function expectMatch(source, pattern, message) {
  assert.equal(pattern.test(source), true, message || `缺少契约：${pattern}`);
}

function expectNoMatch(source, pattern, message) {
  assert.equal(pattern.test(source), false, message || `仍存在禁用契约：${pattern}`);
}

test('任务页不再挂载旧 AI 工作指令入口', () => {
  expectNoMatch(app, /aria-label="打开 AI 工作指令"/);
  expectNoMatch(app, /<AICommandModal/);
  expectNoMatch(app, /components\/ai_command\/AICommandModal/);
});

test('旧 AI 指令组件不再挂载批量直写面板', () => {
  expectNoMatch(modal, /BatchTaskImportPanel/);
  expectNoMatch(modal, /handleEnterBatchMode/);
  expectNoMatch(modal, />\s*批量导入\s*</);
  expectNoMatch(app, /onBatchTasksCreated=/);
});

test('AI 回答转任务统一进入工作台既有智能编辑文档，不进入独立候选表格', () => {
  assert.equal((app.match(/>\s*智能转任务\s*</g) || []).length, 1);
  expectMatch(app, /setClientWorkspaceInlineEditor/);
  expectMatch(app, /正在智能生成任务/);
  expectNoMatch(app, /openSmartTaskEditor/);
  expectNoMatch(app, /SmartTaskEditorHost/);
  expectNoMatch(app, /data-task07-entry="batch-draft"/);
});

test('智能转任务保持文档草稿语义，不把项目或事件线猜成冻结归属', () => {
  const flowStart = app.indexOf('const generateSmartTaskDocument');
  const flowEnd = app.indexOf('const guardWorkspaceWrite', flowStart);
  assert.ok(flowStart >= 0 && flowEnd > flowStart, '无法定位智能转任务文档生成流程');
  const smartTaskFlow = app.slice(flowStart, flowEnd);
  expectNoMatch(smartTaskFlow, /project:\s*\{\s*type:\s*'event_line'/);
  expectNoMatch(smartTaskFlow, /sourceType:\s*'batch_import'/);
  expectNoMatch(smartTaskFlow, /scopeMode:\s*'COLLAB_SHARED'/);
});
