import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const panelSource = fs.readFileSync(new URL('./EventLineReportPanel.tsx', import.meta.url), 'utf8');
const appSource = fs.readFileSync(new URL('../../App.tsx', import.meta.url), 'utf8');

test('event-line report download only uses saved report runs', () => {
  assert.doesNotMatch(panelSource, /\/export-word/);
  assert.doesNotMatch(appSource, /\/event-lines\/\$\{reportEventLineId\}\/export-word/);
  assert.doesNotMatch(panelSource, /onExportWord/);
  assert.match(panelSource, /run\.status !== 'published'/);
  assert.match(panelSource, /getReportFileDownloadUrl\(run\.id, format\)/);
});

test('unfinished report runs stay out of the project-report list', () => {
  assert.match(panelSource, /latestReportRun\?\.status !== 'published'/);
  assert.match(panelSource, /还没有已保存的项目报告/);
  assert.match(panelSource, /latestReportRun\?\.status === 'published'/);
});
