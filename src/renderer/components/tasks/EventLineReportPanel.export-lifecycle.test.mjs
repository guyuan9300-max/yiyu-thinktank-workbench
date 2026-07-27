import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const panelSource = fs.readFileSync(new URL('./EventLineReportPanel.tsx', import.meta.url), 'utf8');
const appSource = fs.readFileSync(new URL('../../App.tsx', import.meta.url), 'utf8');

test('event-line Word export has one reachable renderer implementation', () => {
  assert.equal(
    (panelSource.match(/\/export-word/g) || []).length,
    1,
    'report panel should own exactly one export request',
  );
  assert.doesNotMatch(appSource, /\/event-lines\/\$\{reportEventLineId\}\/export-word/);
  assert.doesNotMatch(panelSource, /onExportWord/);
});

test('renderer rejects incomplete authority receipts and exposes backend failure detail', () => {
  assert.match(
    panelSource,
    /!result\.filePath \|\| !result\.exportReceiptId \|\| !result\.outputSha256/,
  );
  assert.match(panelSource, /typeof errorPayload\?\.detail === 'string'/);
  assert.match(panelSource, /回执 \$\{result\.exportReceiptId\}/);
  assert.match(panelSource, /disabled=\{!!exportProgress\}/);
});
