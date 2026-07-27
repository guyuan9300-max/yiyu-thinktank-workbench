import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(
  new URL('./AIReportGeneratorModal.tsx', import.meta.url),
  'utf8',
);

test('restores the latest event-line report and resumes its durable phase', () => {
  assert.match(source, /getLatestReportRun\(eventLineId\)/);
  assert.match(source, /latest\.status === 'rendered' \|\| latest\.status === 'published'/);
  assert.match(source, /setPhase\('rendered'\)/);
  assert.match(source, /latest\.status === 'drafting'/);
  assert.match(source, /setPollEnabled\(stillRunning\)/);
  assert.match(source, /busy=\{busy \|\| restoring\}/);
});
