import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(new URL('./autoUpdater.ts', import.meta.url), 'utf8');

test('registers updater IPC handlers before the disabled-environment return', () => {
  const disabledReturn = source.indexOf('if (!updaterEnabled) return;');
  assert.ok(disabledReturn > 0);
  for (const channel of [
    'yiyu-workbench:update.check',
    'yiyu-workbench:update.currentReleaseMetadata',
    'yiyu-workbench:update.installOfficialPush',
  ]) {
    const registration = source.indexOf(`ipcMain.handle('${channel}'`);
    assert.ok(registration > 0, `${channel} must be registered`);
    assert.ok(registration < disabledReturn, `${channel} must be registered before the disabled return`);
  }
});

test('disabled updater handlers fail closed without making release requests', () => {
  assert.match(
    source,
    /ipcMain\.handle\('yiyu-workbench:update\.check'[\s\S]*?if \(!updaterEnabled\) \{[\s\S]*?已停用自动更新/,
  );
  assert.match(
    source,
    /ipcMain\.handle\('yiyu-workbench:update\.currentReleaseMetadata'[\s\S]*?if \(!updaterEnabled\) return null;/,
  );
  assert.match(
    source,
    /ipcMain\.handle\('yiyu-workbench:update\.installOfficialPush'[\s\S]*?if \(!updaterEnabled\) \{[\s\S]*?已停用自动更新/,
  );
});
