import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('local-only tasks are not reported as waiting for cloud sync', () => {
  assert.match(
    source,
    /\['pending', 'syncing', 'error'\]\.includes\(String\(t\.syncStatus \|\| ''\)\.toLowerCase\(\)\)/,
  );
  assert.doesNotMatch(
    source,
    /t\.syncStatus && t\.syncStatus !== 'synced'/,
  );
});
