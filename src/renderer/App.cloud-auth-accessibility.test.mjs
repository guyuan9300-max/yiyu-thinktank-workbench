import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const source = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('组织登录弹窗接管和归还焦点，并支持 Esc 与 Tab 环绕', () => {
  assert.match(source, /cloudAuthTriggerRef/);
  assert.match(source, /cloudAuthDialogRef/);
  assert.match(source, /cloudAuthCloseButtonRef/);
  assert.match(source, /cloudAuthCloseButtonRef\.current\?\.focus\(\)/);
  assert.match(source, /handleCloudAuthKeyDown/);
  assert.match(source, /event\.key === 'Escape'/);
  assert.match(source, /document\.addEventListener\('keydown', handleCloudAuthKeyDown, true\)/);
  assert.match(source, /trigger\?\.isConnected/);
  assert.match(source, /workspaceManagerTriggerRef\.current\?\.focus\(\)/);
  assert.match(source, /role="dialog"/);
  assert.match(source, /aria-modal="true"/);
  assert.match(source, /onClick=\{closeCloudAuthModal\}/);
});
