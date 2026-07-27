import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  Run004MutationOppositionError,
  validateMutationOppositionForTest,
} from './run004-mutation-opposition-evidence.mjs';

const good = () => ({
  startStatus: 200,
  modelEntered: true,
  modelReleasedAfterRevoke: true,
  revokeStatuses: [200, 200],
  revokeCommandStable: true,
  revokedAuthorityDenied: true,
  lateAnswerStatus: 'failed',
  lateAnswerFailureReason: 'working_document_authority_changed',
  lateAnswerLlmInvoked: true,
  lateAnswerGenerationDiscarded: true,
  lateAnswerEvidenceCount: 0,
  lateAnswerSourceDependencyCount: 0,
  answerRunCountUnchanged: true,
  answerCitationCountUnchanged: true,
  restoreStatuses: [200, 200],
  restoreCommandStable: true,
  stableDocumentIdPreserved: true,
  stableSourceIdsPreserved: true,
  restoredAuthorityAllowed: true,
  oldCitationStillDeniedAfterRestore: true,
  lifecycleCommandDelta: 2,
});

test('accepts the complete live mutation opposition result', () => {
  assert.equal(validateMutationOppositionForTest(good()), true);
});

test('rejects a late answer, ABA citation revival, or duplicate command', () => {
  for (const change of [
    (item) => { item.lateAnswerStatus = 'success'; },
    (item) => { item.oldCitationStillDeniedAfterRestore = false; },
    (item) => { item.lifecycleCommandDelta = 3; },
  ]) {
    const value = good();
    change(value);
    assert.throws(
      () => validateMutationOppositionForTest(value),
      (error) => error instanceof Run004MutationOppositionError
        && error.code === 'MUTATION_OPPOSITION_ASSERTION_FAILED',
    );
  }
});

test('source contains a fixed prompt, real CDP requests, and no skip injection', () => {
  const source = fs.readFileSync(
    new URL('./run004-mutation-opposition-evidence.mjs', import.meta.url),
    'utf8',
  );
  assert.match(source, /RUN004_OPPOSITION_REVOKE_DURING_MODEL_BOUNDARY/);
  assert.match(source, /Page\.captureScreenshot/);
  assert.match(source, /concurrent-revoke-/);
  assert.match(source, /old-citation-after-restore-still-denied/);
  assert.doesNotMatch(source, /skipMutation|expectedStatuses|fetchImpl|WebSocketImpl/);
});
