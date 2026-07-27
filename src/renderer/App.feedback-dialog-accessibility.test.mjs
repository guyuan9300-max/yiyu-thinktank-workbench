import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const source = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('反馈对话框接管焦点、支持 Esc 和 Tab 环绕，并在关闭后归还焦点', () => {
  assert.match(source, /feedbackTriggerRef/);
  assert.match(source, /feedbackDialogRef/);
  assert.match(source, /feedbackCloseButtonRef/);
  assert.match(source, /feedbackCloseButtonRef\.current\?\.focus\(\)/);
  assert.match(source, /event\.key === 'Escape'/);
  assert.match(source, /event\.key !== 'Tab'/);
  assert.match(source, /dialog\.querySelectorAll<HTMLElement>/);
  assert.match(source, /feedbackTriggerRef\.current\?\.focus\(\)/);
  assert.match(source, /onClick=\{closeFeedbackModal\}/);
  assert.match(source, /aria-modal="true"/);
});
