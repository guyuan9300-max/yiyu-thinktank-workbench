import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('./TaskDetailDrawer.tsx', import.meta.url), 'utf8');

test('任务详情侧栏接管焦点、全局响应 Escape，并在关闭后恢复原焦点', () => {
  assert.match(source, /function TaskDetailDrawerLifecycle/);
  assert.match(source, /document\.addEventListener\('keydown',[\s\S]*true\)/);
  assert.match(source, /document\.removeEventListener\('keydown',[\s\S]*true\)/);
  assert.match(source, /event\.key === 'Escape'/);
  assert.match(source, /event\.key !== 'Tab'/);
  assert.match(source, /previousFocus/);
  assert.match(source, /previousFocus\.focus\(\)/);
  assert.match(source, /aria-label="关闭任务详情"[\s\S]*autoFocus/);
});

test('遮罩不参与 Tab 顺序，侧栏生命周期与对话框一起渲染', () => {
  assert.match(source, /aria-label="关闭详情侧栏背景"[\s\S]*tabIndex=\{-1\}/);
  assert.match(source, /<TaskDetailDrawerLifecycle onClose=\{onClose\} \/>/);
});
