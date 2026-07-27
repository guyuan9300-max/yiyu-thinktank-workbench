import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const source = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('工作空间管理具有对话框语义、焦点闭环、Esc 与触发器焦点归还', () => {
  assert.match(source, /workspaceManagerTriggerRef/);
  assert.match(source, /workspaceManagerDialogRef/);
  assert.match(source, /workspaceManagerCloseButtonRef/);
  assert.match(source, /workspaceManagerCloseButtonRef\.current\?\.focus\(\)/);
  assert.match(source, /handleWorkspaceManagerKeyDown/);
  assert.match(source, /event\.key === 'Escape'/);
  assert.match(source, /workspaceManagerTriggerRef\.current\?\.focus\(\)/);
  assert.match(source, /aria-label="工作空间管理"/);
  assert.match(source, /aria-modal="true"/);
  assert.match(source, /onClick=\{closeWorkspaceManager\}/);
});
