import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const filePath = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  'SmartFileImportModal.tsx',
);
const source = fs.readFileSync(filePath, 'utf8');

test('智能文件导入模态框提供对话框语义与稳定标题', () => {
  assert.match(source, /role="dialog"/);
  assert.match(source, /aria-modal="true"/);
  assert.match(source, /aria-labelledby="smart-file-import-title"/);
  assert.match(source, /id="smart-file-import-title"/);
  assert.match(source, /tabIndex=\{-1\}/);
});

test('智能文件导入模态框支持 Escape、焦点环和焦点恢复', () => {
  assert.match(source, /event\.key === 'Escape'/);
  assert.match(source, /event\.key !== 'Tab'/);
  assert.match(source, /event\.shiftKey && document\.activeElement === first/);
  assert.match(source, /document\.activeElement === last/);
  assert.match(source, /previouslyFocused\?\.isConnected/);
});

test('关闭后按精确业务范围恢复同一会话和未保存草稿', () => {
  assert.match(source, /SMART_IMPORT_RESUME_STORAGE_PREFIX/);
  assert.match(source, /clientId \|\| ''/);
  assert.match(source, /projectEventLineId \|\| ''/);
  assert.match(source, /sessionTitle \|\| ''/);
  assert.match(source, /candidate\.session\.status === 'drafting'/);
  assert.match(source, /candidate\.session\.client_id === clientId/);
  assert.match(source, /readStoredDrafts\(state\.session\.id\)/);
  assert.match(source, /writeStoredDrafts\(sessionState\.session\.id, next\)/);
  assert.match(source, /discardSmartImportSession[\s\S]*writeStoredValue\(resumeStorageKey, ''\)/);
});
