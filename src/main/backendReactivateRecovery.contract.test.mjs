import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';


const mainSource = fs.readFileSync(new URL('./main.ts', import.meta.url), 'utf8');


test('macOS reactivation replaces an owned process that is alive but unresponsive', () => {
  assert.match(
    mainSource,
    /const BACKEND_REACTIVATE_HEALTH_TIMEOUT_MS = 12_000;/,
  );
  assert.match(
    mainSource,
    /if \(backendProcess\) \{\s*try \{\s*await waitForBackend\(BACKEND_REACTIVATE_HEALTH_TIMEOUT_MS\);/s,
  );
  assert.match(
    mainSource,
    /await terminateOwnedBackendForRecovery\(\);\s*startBackend\(\);\s*await waitForBackend\(30_000\);/s,
  );
});


test('reactivation recovery terminates only the exact managed child with a bounded force fallback', () => {
  assert.match(
    mainSource,
    /const staleBackend = backendProcess;\s*if \(!staleBackend \|\| !ownsBackendProcess\) return;/s,
  );
  assert.match(mainSource, /staleBackend\.kill\('SIGTERM'\)/);
  assert.match(mainSource, /staleBackend\.kill\('SIGKILL'\)/);
  assert.match(
    mainSource,
    /if \(backendProcess === staleBackend\) \{\s*backendProcess = null;\s*\}/s,
  );
});
