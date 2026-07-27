import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const modalSource = readFileSync(new URL('./TaskTemplateEditorModal.tsx', import.meta.url), 'utf8');
const appSource = readFileSync(new URL('../../App.tsx', import.meta.url), 'utf8');

test('任务模板列表与编辑器提供对话框语义和可访问关闭按钮', () => {
  assert.match(appSource, /aria-labelledby="task-template-list-title"/);
  assert.match(appSource, /aria-label="关闭任务模板列表"/);
  assert.match(modalSource, /role="dialog"/);
  assert.match(modalSource, /aria-modal="true"/);
  assert.match(modalSource, /aria-labelledby=\{titleId\}/);
  assert.match(modalSource, /aria-label="关闭任务模板编辑器"/);
});

test('任务模板列表与编辑器支持 Escape、焦点环和焦点恢复', () => {
  assert.match(appSource, /templateListCloseButtonRef\.current\?\.focus\(\)/);
  assert.match(appSource, /event\.key === 'Escape'/);
  assert.match(appSource, /templateListTriggerRef\.current\?\.focus\(\)/);
  assert.match(modalSource, /event\.key === 'Escape'/);
  assert.match(modalSource, /event\.key !== 'Tab'/);
  assert.match(modalSource, /previousFocus\?\.isConnected/);
});

test('批量粘贴子对话框独立圈定焦点，Escape 只关闭子对话框', () => {
  assert.match(modalSource, /ref=\{pasteDialogRef\}/);
  assert.match(modalSource, /aria-labelledby=\{pasteTitleId\}/);
  assert.match(modalSource, /aria-describedby=\{pasteDescriptionId\}/);
  assert.match(modalSource, /setShowPasteModal\(false\)/);
  assert.match(modalSource, /pasteTriggerRef\.current\?\.focus\(\)/);
});

test('模板卡片和悬浮操作均可由键盘发现并触发', () => {
  assert.match(appSource, /aria-label=\{`选择模板 \$\{mod\.name\}`\}/);
  assert.match(appSource, /event\.key !== 'Enter' && event\.key !== ' '/);
  assert.match(appSource, /group-focus-within:opacity-100/);
  assert.match(appSource, /aria-label=\{`编辑模板 \$\{mod\.name\}`\}/);
  assert.match(appSource, /aria-label=\{`删除模板 \$\{mod\.name\}`\}/);
});
