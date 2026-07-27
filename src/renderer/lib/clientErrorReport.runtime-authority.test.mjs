import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(new URL('./clientErrorReport.ts', import.meta.url), 'utf8');

test('renderer error reporting uses the current runtime backend authority', () => {
  assert.match(source, /window\.yiyuWorkbench\?\.backendBaseUrl/);
  assert.match(source, /navigator\.sendBeacon\(endpoint,/);
  assert.match(source, /fetch\(endpoint,/);
  assert.doesNotMatch(source, /47829/);
});

test('renderer error reporting fails closed for non-loopback authorities', () => {
  assert.match(source, /\['127\.0\.0\.1', 'localhost'\]\.includes\(parsed\.hostname\)/);
  assert.match(source, /if \(!endpoint\) return/);
});
