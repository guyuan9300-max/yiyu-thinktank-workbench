import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const appSource = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('文档撤销确认具有对话框语义、焦点闭环、Esc 与触发器焦点归还', () => {
  assert.match(appSource, /aria-label="撤销文件并放入回收站"/);
  assert.match(appSource, /ref=\{documentDeleteDialogRef\}[\s\S]*role="dialog"[\s\S]*aria-modal="true"/);
  assert.match(appSource, /documentDeleteCancelButtonRef\.current\?\.focus\(\)/);
  assert.match(appSource, /closeDocumentDeleteConfirm\(\);[\s\S]*event\.key !== 'Tab'/);
  assert.match(appSource, /documentDeleteTriggerRef\.current\?\.focus\(\)/);
});

test('文件回收站具有对话框语义、焦点闭环、Esc 与触发器焦点归还', () => {
  assert.match(appSource, /aria-label="文件回收站"/);
  assert.match(appSource, /ref=\{documentTrashDialogRef\}[\s\S]*role="dialog"[\s\S]*aria-modal="true"/);
  assert.match(appSource, /documentTrashCloseButtonRef\.current\?\.focus\(\)/);
  assert.match(appSource, /closeDocumentTrash\(\);[\s\S]*event\.key !== 'Tab'/);
  assert.match(appSource, /documentTrashTriggerRef\.current\?\.focus\(\)/);
});

test('文档撤销期限只使用服务器权威回执，不硬编码天数', () => {
  assert.match(appSource, /result\.retentionUntil/);
  assert.match(appSource, /确切截止时间以回收站显示为准/);
  assert.doesNotMatch(appSource, /30 天内可在回收站恢复/);
});
