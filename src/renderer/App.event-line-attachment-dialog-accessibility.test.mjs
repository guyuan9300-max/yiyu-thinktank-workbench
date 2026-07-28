import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const appSource = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('事件线只提供归档和恢复，不再暴露物理删除确认入口', () => {
  assert.doesNotMatch(appSource, /deleteEventLine/);
  assert.doesNotMatch(appSource, /eventLineConfirmDialogRef/);
  assert.match(appSource, /handleCloseEventLine/);
  assert.match(appSource, /结束并归档/);
  assert.match(appSource, /handleReopenEventLine/);
  assert.match(appSource, /继续推进/);
});

test('附件删除确认具有对话框语义、焦点闭环、Esc 与触发器焦点归还', () => {
  assert.match(appSource, /ref=\{attachmentDeleteDialogRef\}[\s\S]*role="dialog"[\s\S]*aria-modal="true"[\s\S]*aria-label="确认删除附件"/);
  assert.match(appSource, /attachmentDeleteCancelButtonRef\.current\?\.focus\(\)/);
  assert.match(appSource, /closeAttachmentDeleteConfirm\(\);[\s\S]*event\.key !== 'Tab'/);
  assert.match(appSource, /attachmentDeleteTriggerRef\.current\?\.focus\(\)/);
});

test('附件 × 入口统一进入应用内确认框，不再旁路到原生 window.confirm', () => {
  const handlerStart = appSource.indexOf('const handleDeleteAttachmentChip = (');
  const handlerEnd = appSource.indexOf('const handleOpenAttachmentChip =', handlerStart);
  const handler = appSource.slice(handlerStart, handlerEnd);
  assert.ok(handlerStart >= 0 && handlerEnd > handlerStart);
  assert.match(handler, /attachmentDeleteTriggerRef\.current = trigger/);
  assert.match(handler, /setAttachmentDeleteConfirm\(\{/);
  assert.doesNotMatch(handler, /window\.confirm/);
  assert.match(handler, /onConfirmPending:[\s\S]*setPendingTaskAttachments/);
  assert.match(appSource, /attachmentDeleteConfirm\.pending[\s\S]*confirm\.onConfirmPending\?\.\(\)/);
  assert.match(appSource, /同步从数据中心撤销这份文件/);
  assert.match(appSource, /保留期内可恢复/);
  assert.doesNotMatch(appSource, /同步删除数据中心里的这份文件/);
});
