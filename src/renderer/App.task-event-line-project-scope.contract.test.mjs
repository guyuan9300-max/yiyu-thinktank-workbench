import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const source = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('任务编辑器只展示当前项目事件线并保留项目级归属选项', () => {
  assert.match(
    source,
    /if \(!editingTask\.clientId\) return \[\];[\s\S]*?primaryClientId \|\| ''\)\.trim\(\) === editingTask\.clientId/,
  );
  assert.match(source, /'仅归属项目，不进入事件线'/);
  assert.match(source, /disabled=\{isEditingTaskPersonal \|\| !editingTask\.clientId\}/);
  assert.doesNotMatch(source, /已显示当前工作空间其他可用事件线/);
  assert.doesNotMatch(source, /taskEventLineScopeFallback/);
});

test('事件线归属不再由任务内容自动写入', () => {
  assert.doesNotMatch(source, /function inferTaskEventLine/);
  assert.doesNotMatch(source, /const nextEventLine =/);
  assert.match(source, /所选事件线不属于当前项目，请重新选择/);
});
