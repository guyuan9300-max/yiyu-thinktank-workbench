import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const source = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('任务永久删除确认接管焦点，Esc 仅取消确认且不发送删除', () => {
  assert.match(source, /taskDeleteConfirmDialogRef/);
  assert.match(source, /taskDeleteCancelButtonRef/);
  assert.match(source, /taskDeleteTriggerRef/);
  assert.match(source, /taskDeleteCancelButtonRef\.current\?\.focus\(\)/);
  assert.match(source, /handleTaskDeleteConfirmKeyDown/);
  assert.match(source, /event\.key === 'Escape'/);
  assert.match(source, /event\.stopPropagation\(\)/);
  assert.match(source, /document\.addEventListener\('keydown', handleTaskDeleteConfirmKeyDown, true\)/);
  assert.match(source, /aria-label="确认删除任务"/);
  assert.match(source, /onClick=\{closeTaskDeleteConfirm\}/);
  assert.match(source, /taskDeleteTriggerRef\.current\?\.focus\(\)/);
});
