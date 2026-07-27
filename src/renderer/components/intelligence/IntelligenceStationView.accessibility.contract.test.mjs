import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('./IntelligenceStationView.tsx', import.meta.url), 'utf8');
const hookSource = readFileSync(new URL('../../hooks/useModalDialogAccessibility.ts', import.meta.url), 'utf8');

test('情报站六个活跃弹层共享 Escape、焦点环和回焦生命周期', () => {
  assert.match(source, /activeDialogKey = focusModalOpen/);
  assert.match(source, /useModalDialogAccessibility\(Boolean\(activeDialogKey\), closeActiveDialog, activeDialogKey\)/);
  assert.match(hookSource, /event\.key === 'Escape'/);
  assert.match(hookSource, /event\.key !== 'Tab'/);
  assert.match(hookSource, /previousFocus\?\.isConnected/);
});

test('关注、澄清与追问弹层提供稳定对话框名称', () => {
  assert.match(source, /aria-labelledby="intelligence-focus-dialog-title"/);
  assert.match(source, /aria-labelledby="intelligence-clarification-dialog-title"/);
  assert.match(source, /aria-labelledby="intelligence-question-dialog-title"/);
});

test('不采纳、关注后续与任务草案弹层提供稳定对话框名称', () => {
  assert.match(source, /aria-labelledby="intelligence-dismiss-dialog-title"/);
  assert.match(source, /aria-labelledby="intelligence-follow-dialog-title"/);
  assert.match(source, /aria-labelledby="intelligence-task-draft-dialog-title"/);
});

test('Escape 复用各弹层原有取消语义，不遗留独立草稿', () => {
  assert.match(source, /if \(focusModalOpen\) \{\s*closeFocusModal\(\)/);
  assert.match(source, /setClarificationTarget\(null\);\s*setClarificationNote\(''\)/);
  assert.match(source, /setDismissTarget\(null\);\s*setDismissReasons\(\['irrelevant'\]\)/);
  assert.match(source, /setTaskDraftTarget\(null\);\s*setTaskDraft\(null\)/);
});

test('关注指令加载完成前禁止打开空表单或覆盖权威值', () => {
  assert.match(source, /shellStatus.*'loading'.*'ready'.*'error'/);
  assert.match(source, /shellLoadRevisionRef/);
  assert.match(source, /shellStatus === 'ready'\) setFocusModalOpen\(true\)/);
  assert.match(source, /disabled=\{shellStatus === 'loading'\}/);
  assert.match(source, /if \(shellStatus !== 'ready'\)/);
  assert.match(source, /disabled=\{savingFocus \|\| shellStatus !== 'ready'\}/);
});
