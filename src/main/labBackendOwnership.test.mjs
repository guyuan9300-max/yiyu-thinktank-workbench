import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import test from 'node:test';

import {
  backendHealthBelongsToLabRun,
  backendHealthProvesManagedLabProcess,
  buildLabBackendProofMessage,
  labBackendFeatureSetSha256,
} from '../../build/main/labBackendOwnership.js';

const expected = {
  experimentId: 'cycle004-run002',
  runNamespace: 'cycle004_run002',
  runtimeRunId: '12345678-1234-1234-1234-123456789abc',
  bindingSha256: 'a'.repeat(64),
};

const validHealth = {
  labExperimentId: expected.experimentId,
  labRunNamespace: expected.runNamespace,
  labRuntimeRunId: expected.runtimeRunId,
  labRuntimeBindingSha256: expected.bindingSha256,
};
const expectedProcess = {
  challenge: 'b'.repeat(64),
  spawnGenerationId: '87654321-4321-4321-4321-cba987654321',
  serverPid: 43210,
  backendPort: 47943,
  dataDir: '/private/tmp/yiyu-cycle004-run002',
  schemaVersion: 20260720,
  requiredFeatures: ['chat.general-answer', 'knowledge.vectorize-answer'],
  secretHex: 'c'.repeat(64),
};
const allFeatures = [...expectedProcess.requiredFeatures, 'task-projection-v1'];
const featureSetSha256 = labBackendFeatureSetSha256(allFeatures);
const proofMessage = buildLabBackendProofMessage(expected, expectedProcess, featureSetSha256);
const processProof = crypto
  .createHmac('sha256', Buffer.from(expectedProcess.secretHex, 'hex'))
  .update(proofMessage, 'utf8')
  .digest('hex');
assert.equal(featureSetSha256, '8e1a87605673647a9a075c74cc66e44a634277da2e64671b54d02ae2c7bec758');
assert.equal(processProof, 'e2c33efc61160ef138da738733a69e28a7b4a6ce7ad72081834a79172b4f502f');
const managedHealth = {
  ...validHealth,
  featureFlags: allFeatures,
  dataDir: expectedProcess.dataDir,
  backendSchemaVersion: expectedProcess.schemaVersion,
  labServerPid: expectedProcess.serverPid,
  labSpawnGenerationId: expectedProcess.spawnGenerationId,
  labProofChallenge: expectedProcess.challenge,
  labProcessProof: processProof,
  labBackendPort: expectedProcess.backendPort,
  labFeatureSetSha256: featureSetSha256,
};

test('accepts only the server receipt bound to the current lab run', () => {
  assert.equal(backendHealthBelongsToLabRun(validHealth, expected), true);
});

test('rejects a normal, stale, malformed, or foreign backend health response', () => {
  assert.equal(backendHealthBelongsToLabRun({}, expected), false);
  assert.equal(backendHealthBelongsToLabRun(validHealth, null), false);
  for (const field of Object.keys(validHealth)) {
    assert.equal(
      backendHealthBelongsToLabRun({ ...validHealth, [field]: `foreign-${field}` }, expected),
      false,
      field,
    );
  }
  assert.equal(
    backendHealthBelongsToLabRun(validHealth, { ...expected, bindingSha256: 'not-a-digest' }),
    false,
  );
});

test('accepts only a fresh pipe-secret proof from the exact managed child', () => {
  assert.equal(
    backendHealthProvesManagedLabProcess(managedHealth, expected, expectedProcess),
    true,
  );
  for (const [label, health, processState] of [
    ['copied public authority without proof', validHealth, expectedProcess],
    ['replayed challenge', managedHealth, { ...expectedProcess, challenge: 'd'.repeat(64) }],
    ['old generation', managedHealth, { ...expectedProcess, spawnGenerationId: crypto.randomUUID() }],
    ['lying listener pid', managedHealth, { ...expectedProcess, serverPid: 43211 }],
    ['wrong pipe secret', managedHealth, { ...expectedProcess, secretHex: 'e'.repeat(64) }],
    ['wrong data directory', { ...managedHealth, dataDir: '/tmp/foreign' }, expectedProcess],
    ['wrong schema', { ...managedHealth, backendSchemaVersion: 1 }, expectedProcess],
  ]) {
    assert.equal(
      backendHealthProvesManagedLabProcess(health, expected, processState),
      false,
      label,
    );
  }
});

test('lab startup never reuses a listening backend and wait gate checks ownership', () => {
  const mainSource = fs.readFileSync(new URL('./main.ts', import.meta.url), 'utf8');
  assert.match(
    mainSource,
    /const reuseExistingBackend = LAB_MODE\s*\? false\s*:\s*await checkBackendHealthAt/,
  );
  assert.match(
    mainSource,
    /backendHealthProvesManagedLabProcess\(/,
  );
  assert.match(mainSource, /if \(!LAB_MODE && !app\.isPackaged/);
  assert.match(mainSource, /X-Yiyu-Lab-Challenge/);
  assert.match(mainSource, /spawnedBackend\.stdin\.end/);
  assert.doesNotMatch(mainSource, /YIYU_LAB_BACKEND_PROOF_SECRET/);
});
