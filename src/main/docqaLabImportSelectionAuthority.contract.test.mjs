import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const mainSource = readFileSync(new URL('./main.ts', import.meta.url), 'utf8');

test('生产选择文件仍走原有系统文件对话框，LAB 才消费签名夹具许可', () => {
  const start = mainSource.indexOf("ipcMain.handle('yiyu-workbench:selectFiles'");
  const end = mainSource.indexOf("ipcMain.handle('yiyu-workbench:getDesktopAppInfo'", start);
  assert.ok(start >= 0 && end > start);
  const source = mainSource.slice(start, end);
  assert.match(source, /if \(LAB_MODE\)/);
  assert.match(source, /docqaLabImportSelectionAuthority\.consume\(event\.sender\.id, labUiAction\)/);
  assert.match(source, /resolveAuthorizedDocqaLabImportFixture/);
  assert.match(source, /dialog\.showOpenDialog\(\{\s*title: '选择客户资料文件'/s);
  assert.match(source, /properties: \['openFile', 'multiSelections'\]/);
});

test('主进程让原文观察和导入选择双向互斥', () => {
  const start = mainSource.indexOf("if (LAB_MODE) {\n  ipcMain.handle(\n    'yiyu-workbench:armDocqaLabObservation'");
  const end = mainSource.indexOf('type ExactFileOpenRequest', start);
  assert.ok(start >= 0 && end > start);
  const source = mainSource.slice(start, end);
  assert.match(source, /docqaLabImportSelectionAuthority\.assertNoLiveArm\(\)/);
  assert.match(
    source,
    /docqaLabImportSelectionAuthority\.arm\(\s*request,\s*event\.sender\.id,\s*nowMs,\s*Boolean\(armedDocqaLabObservation\)/s,
  );
});
