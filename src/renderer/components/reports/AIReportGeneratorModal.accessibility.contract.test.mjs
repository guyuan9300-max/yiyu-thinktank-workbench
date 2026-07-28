import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(
  new URL('./AIReportGeneratorModal.tsx', import.meta.url),
  'utf8',
);

test('report generator exposes dialog semantics only outside the embedded work area', () => {
  assert.match(source, /role=\{embedded \? 'region' : 'dialog'\}/);
  assert.match(source, /aria-modal=\{embedded \? undefined : true\}/);
  assert.match(source, /aria-labelledby="ai-report-generator-title"/);
  assert.match(source, /id="ai-report-generator-title"/);
});

test('report generator supports escape close and tab focus containment', () => {
  assert.match(source, /if \(embedded\) return undefined/);
  assert.match(source, /event\.key === 'Escape'/);
  assert.match(source, /onCloseRef\.current\(\)/);
  assert.match(source, /event\.key !== 'Tab'/);
  assert.match(source, /document\.activeElement === last/);
  assert.match(source, /previouslyFocused\?\.isConnected/);
});
