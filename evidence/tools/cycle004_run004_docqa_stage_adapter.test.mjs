import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {
  createRun004DocqaAdapterStaticReport,
  createRun004DocqaStageAdapter,
  DOCQA_STAGE_ADAPTER_KIND,
  FROZEN_CHAIN_MANIFEST_SHA256,
  FROZEN_FRONTEND_DRIVER_SHA256,
  FROZEN_SYNTHETIC_FIXTURE_CONTRACT_SHA256,
  FROZEN_SYNTHETIC_FIXTURE_MANIFEST_SHA256,
  FROZEN_SYNTHETIC_FIXTURE_TOOL_SHA256,
  RUN004_CURRENT_AUTHORITY_BLOCKERS,
  verifyRun004FrozenAdapterContracts,
  verifyRun004FrozenSyntheticFixture,
} from './cycle004_run004_docqa_stage_adapter.mjs';
import {
  RUN004_CHAIN_ID,
  RUN004_LOCATOR_TEMPLATES,
  RUN004_STAGES,
} from './cycle004_run004_frontend_driver.mjs';

const V1_HASH = 'adb70d0c1ea7126bd5edd493e74e6662a16978bf44f519db7358f68d1d02883f';
const V2_HASH = 'b38365748cc114833057ae885fb38e04bd9a101b9a0b9dd236f5eb61a4a4cda5';
const V1_IDS = Object.freeze({
  documentId: 'server_doc_v1_94f',
  evidenceId: 'server_evidence_v1_94f',
  sourceId: 'server_source_v1_94f',
  versionFamilyId: 'server_family_94f',
});
const V2_IDS = Object.freeze({
  documentId: 'server_doc_v2_27a',
  evidenceId: 'server_evidence_v2_27a',
  sourceId: 'server_source_v2_27a',
  versionFamilyId: V1_IDS.versionFamilyId,
});
const ANSWERS = Object.freeze({ v1: 'server_message_v1', v1Restored: 'server_message_v1_restored', v2: 'server_message_v2' });

const digest = (value) => createHash('sha256').update(value).digest('hex');

function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-docqa-adapter-v2-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const evidenceDir = path.join(root, 'evidence');
  fs.mkdirSync(evidenceDir, { recursive: true });
  const config = {
    runId: 'cycle004-run004',
    scopeId: 'cycle004-run004-frontend-golden-chain',
    chainId: RUN004_CHAIN_ID,
    nonce: 'test-only-isolated-nonce',
    frontendBase: 'http://127.0.0.1:41955',
    backendBase: 'http://127.0.0.1:47955',
    cdpBase: 'http://127.0.0.1:9295',
    databasePath: path.join(root, 'candidate.db'),
    evidenceDir,
    permit: { sha256: '1'.repeat(64), payload: { externalModelsEnabled: false, remoteWritesEnabled: false } },
    scope: { sha256: '2'.repeat(64) },
    fixture: {
      clientId: 'client_cycle004_run004',
      sandboxId: 'sbx_cycle004_run004',
      documents: {
        v1: { fileName: '同名验证资料.txt', contentSha256: V1_HASH },
        v2: { fileName: '同名验证资料.txt', contentSha256: V2_HASH },
      },
    },
  };
  const artifactSink = {
    writeArtifact({ bytes, kind, stageId }) {
      const dir = path.join(evidenceDir, kind);
      fs.mkdirSync(dir, { recursive: true });
      const artifactPath = path.join(dir, `${stageId}.artifact`);
      fs.writeFileSync(artifactPath, bytes);
      return { path: artifactPath, sha256: digest(bytes) };
    },
  };
  return { root, config, artifactSink };
}

function authorityDocument(ids, {
  contentSha256,
  lifecycle = 'ACTIVE',
  lifecycleVersion = 1,
  predecessorDocumentId = null,
  versionNumber = 1,
  versionState = 'CURRENT',
} = {}) {
  return {
    ...ids,
    versionNumber,
    predecessorDocumentId,
    contentSha256,
    lifecycle,
    lifecycleVersion,
    versionState,
    queryable: lifecycle === 'ACTIVE',
  };
}

const DOCS = Object.freeze({
  v1: Object.freeze(authorityDocument(V1_IDS, { contentSha256: V1_HASH })),
  v1Revoked: Object.freeze(authorityDocument(V1_IDS, { contentSha256: V1_HASH, lifecycle: 'REVOKED', lifecycleVersion: 2 })),
  v1Restored: Object.freeze(authorityDocument(V1_IDS, { contentSha256: V1_HASH, lifecycleVersion: 3 })),
  v2: Object.freeze(authorityDocument(V2_IDS, { contentSha256: V2_HASH, versionNumber: 2, predecessorDocumentId: V1_IDS.documentId })),
});

function documentFor(definition) {
  if (definition.documentRole === 'NONE') return null;
  if (definition.documentRole === 'V1') return DOCS.v1;
  if (definition.documentRole === 'V1_REVOKED') return DOCS.v1Revoked;
  if (definition.documentRole === 'V1_RESTORED') return DOCS.v1Restored;
  if (definition.documentRole === 'V2') return DOCS.v2;
  throw new Error(`unknown role ${definition.documentRole}`);
}

function answerFor(definition) {
  if (['V1_ANSWER', 'V1_CITATION_OPEN', 'V1_REVOKED_CITATION'].includes(definition.receiptKind)) return ANSWERS.v1;
  if (['V1_RESTORED_ANSWER', 'V1_RESTORED_CITATION_OPEN'].includes(definition.receiptKind)) return ANSWERS.v1Restored;
  if (['V2_ANSWER', 'V2_CITATION_OPEN'].includes(definition.receiptKind)) return ANSWERS.v2;
  return null;
}

function commandFor(definition) {
  return ({
    IMPORT_V1_COMMAND: 'server_command_import_v1',
    V1_REVOKE_COMMAND: 'server_command_revoke_v1',
    V1_RESTORE_COMMAND: 'server_command_restore_v1',
    IMPORT_V2_COMMAND: 'server_command_import_v2',
  })[definition.receiptKind] || null;
}

function factsFor(config, definition, document, answerMessageId, commandId) {
  const facts = { receiptKind: definition.receiptKind };
  switch (definition.receiptKind) {
    case 'CLIENT_OPEN':
      return { ...facts, scopeResolved: true, clientVisible: true };
    case 'IMPORT_V1_COMMAND':
      return { ...facts, commandAccepted: true, fixturePayloadSha256: config.fixture.documents.v1.contentSha256, dedupSkipped: false, importedCountClaimedAsFinal: false, processedCountClaimedAsFinal: false };
    case 'IMPORT_V2_COMMAND':
      return { ...facts, commandAccepted: true, fixturePayloadSha256: config.fixture.documents.v2.contentSha256, dedupSkipped: false, importedCountClaimedAsFinal: false, processedCountClaimedAsFinal: false, predecessorDocumentId: V1_IDS.documentId };
    case 'V1_ACTIVATION':
    case 'V1_RESTORED_ACTIVATION':
    case 'V2_ACTIVATION':
      return { ...facts, activationState: 'committed', vectorProjectionState: 'ready_nonempty', projectionCount: 3, readyEmpty: false, jobCompletedOnly: false };
    case 'V1_ORIGINAL_OPEN':
    case 'V1_RESTORED_ORIGINAL_OPEN':
    case 'V2_ORIGINAL_OPEN':
      return { ...facts, opened: true, openedDocumentId: document.documentId, openedContentSha256: document.contentSha256 };
    case 'V1_ATTACH':
    case 'V1_RESTORED_ATTACH':
    case 'V2_ATTACH':
      return { ...facts, workingDocumentAccepted: true, acceptedDocumentId: document.documentId };
    case 'V1_QUESTION':
    case 'V1_RESTORED_QUESTION':
    case 'V2_QUESTION':
      return { ...facts, chatRequestAccepted: true, workingDocumentAccepted: true, externalModelUsed: false };
    case 'V1_ANSWER':
    case 'V1_RESTORED_ANSWER':
    case 'V2_ANSWER':
      return { ...facts, answerState: 'final', answerMessageId, citedDocumentId: document.documentId, citedEvidenceId: document.evidenceId, citedSourceId: document.sourceId };
    case 'V1_CITATION_OPEN':
    case 'V1_RESTORED_CITATION_OPEN':
    case 'V2_CITATION_OPEN':
      return {
        ...facts,
        opened: true,
        openedDocumentId: document.documentId,
        openedEvidenceId: document.evidenceId,
        openedSourceId: document.sourceId,
        openedContentSha256: document.contentSha256,
        ...(definition.receiptKind === 'V2_CITATION_OPEN' ? { predecessorMatched: false } : {}),
      };
    case 'V1_REVOKE_REQUEST':
      return { ...facts, preflightEligible: true, targetSourceId: document.sourceId };
    case 'V1_REVOKE_COMMAND':
      return { ...facts, lifecycleCommandId: commandId, sourceQueryable: false, documentsQueryable: false, v2Queryable: false, knowledgeQueryable: false, vectorQueryable: false };
    case 'V1_REVOKED_CITATION':
      return { ...facts, citationDisabled: true, disabledReason: '来源已撤销', sourceQueryable: false, documentsQueryable: false, v2Queryable: false, knowledgeQueryable: false, vectorQueryable: false };
    case 'V1_TRASH_LOCATE':
      return { ...facts, trashedDocumentLocated: true, trashLifecycle: 'REVOKED' };
    case 'V1_RESTORE_COMMAND':
      return { ...facts, restoreSubmitted: true, commandAccepted: true, targetDocumentId: document.documentId };
    default:
      throw new Error(`missing facts for ${definition.receiptKind}`);
  }
}

function assertionsFor(definition, document) {
  const assertions = { stageContractSatisfied: true };
  if (definition.receiptKind.endsWith('ORIGINAL_OPEN')) Object.assign(assertions, { originalOpened: true, originalDocumentId: document.documentId });
  if (definition.receiptKind.endsWith('CITATION_OPEN')) Object.assign(assertions, { citationOpened: true, citationDocumentId: document.documentId, citationEvidenceId: document.evidenceId });
  if (definition.receiptKind === 'V1_REVOKED_CITATION') Object.assign(assertions, { citationDisabled: true, disabledReason: '来源已撤销' });
  if (definition.receiptKind === 'V1_TRASH_LOCATE') assertions.trashedDocumentLocated = true;
  if (definition.receiptKind === 'V1_RESTORE_COMMAND') assertions.restoreSubmitted = true;
  if (definition.receiptKind === 'V2_CITATION_OPEN') assertions.predecessorMatched = false;
  return assertions;
}

function interpolate(template, values) {
  return template.replace(/\$\{([^}]+)\}/g, (_, key) => values[key]);
}

function observation(config, definition) {
  const document = documentFor(definition);
  const answerMessageId = answerFor(definition);
  const commandId = commandFor(definition);
  const authorityReceipt = {
    schemaVersion: 2,
    kind: 'yiyu.docqa-stage-authority-receipt.v2',
    stageId: definition.stageId,
    chainId: RUN004_CHAIN_ID,
    runId: config.runId,
    clientId: config.fixture.clientId,
    sandboxId: config.fixture.sandboxId,
    serverAuthoritative: true,
    decision: 'ALLOW',
    receiptId: `server_receipt_${definition.receiptKind}`,
    authorityVersion: 1,
    document: document ? { ...document } : null,
    answerMessageId,
    commandId,
    facts: factsFor(config, definition, document, answerMessageId, commandId),
  };
  const values = {
    clientId: config.fixture.clientId,
    documentId: document?.documentId,
    evidenceId: document?.evidenceId,
    messageId: answerMessageId,
  };
  const requestId = `request-${definition.stageId}`;
  const responseBody = { requestId, authorityReceipt: structuredClone(authorityReceipt) };
  const responseBodyRaw = JSON.stringify(responseBody);
  const responseSha256 = digest(Buffer.from(responseBodyRaw, 'utf8'));
  const databaseSnapshot = (phase, logicalDigest) => ({
    schemaVersion: 1,
    kind: 'yiyu.run004-stage-database-snapshot.v1',
    runId: config.runId,
    scopeId: config.scopeId,
    stageId: definition.stageId,
    phase,
    requestId,
    queryOnly: true,
    mutationProbeDenied: true,
    databasePath: config.databasePath,
    logicalDigest,
    sqlite: { quickCheck: ['ok'], foreignKeyViolations: 0 },
    consistencyChecks: Array.from({ length: 14 }, (_, index) => ({
      checkId: `check-${index}`,
      violationCount: 0,
      passed: true,
    })),
  });
  return {
    stageId: definition.stageId,
    actionExchange: null,
    locatorReceipts: Object.fromEntries(definition.requiredLocatorFields.map((field) => [field, {
      testId: interpolate(RUN004_LOCATOR_TEMPLATES[field], values),
      count: 1,
    }])),
    screenshotBytes: Buffer.from(`png:${definition.stageId}`),
    screenshotMetadata: { width: 1, height: 1 },
    domResultSnapshot: {
      kind: 'yiyu.run004-dom-result-snapshot.v1',
      stageId: definition.stageId,
      capturedAt: '2042-01-01T00:00:00.000Z',
      resultLocatorStates: {
        stage_result_testid: {
          testId: `workspace-stage-result-${definition.stageId}`,
          count: 1,
          visible: true,
          enabled: true,
          text: `${definition.stageId} 已完成`,
        },
      },
    },
    trace: {
      stageId: definition.stageId,
      requestId,
      responseSha256,
      events: [{ name: 'observed', at: '2042-01-01T00:00:00.000Z' }],
    },
    apiExchange: {
      method: definition.receiptKind.includes('COMMAND') ? 'POST' : 'GET',
      url: `${config.backendBase}/api/v1/run004/${definition.stageId}`,
      status: 200,
      requestId,
      responseBody,
      responseBodyRaw,
    },
    authorityReceipt,
    databaseSnapshots: {
      before: databaseSnapshot('before', 'a'.repeat(64)),
      after: databaseSnapshot('after', 'b'.repeat(64)),
    },
    assertions: assertionsFor(definition, document),
  };
}

function rebindApiEvidence(item) {
  item.apiExchange.responseBody = {
    requestId: item.apiExchange.requestId,
    authorityReceipt: structuredClone(item.authorityReceipt),
  };
  item.apiExchange.responseBodyRaw = JSON.stringify(item.apiExchange.responseBody);
  item.trace.requestId = item.apiExchange.requestId;
  item.trace.responseSha256 = digest(Buffer.from(item.apiExchange.responseBodyRaw, 'utf8'));
}

function runtimeFor(config, mutate = null, { rebindAfterMutation = true } = {}) {
  return {
    calls: [],
    async observeStage(args) {
      this.calls.push(args);
      const item = observation(config, args.definition);
      if (mutate) mutate(item, args);
      if (mutate && rebindAfterMutation) rebindApiEvidence(item);
      return item;
    },
  };
}

async function runUntil(runStage, config, stopBeforeStageId = null) {
  const receipts = [];
  for (const definition of RUN004_STAGES) {
    if (definition.stageId === stopBeforeStageId) break;
    receipts.push(await runStage({ config, definition, signal: new AbortController().signal }));
  }
  return receipts;
}

test('adapter v2 is bound to the exact 26-stage manifest and driver hashes', () => {
  const receipts = verifyRun004FrozenAdapterContracts();
  assert.equal(receipts.manifest.sha256, FROZEN_CHAIN_MANIFEST_SHA256);
  assert.equal(receipts.driver.sha256, FROZEN_FRONTEND_DRIVER_SHA256);
  assert.equal(RUN004_STAGES.length, 26);
});

test('adapter is bound to synthetic bytes whose fixture keys are explicitly not authority IDs', () => {
  const receipts = verifyRun004FrozenSyntheticFixture();
  assert.equal(receipts.manifest.sha256, FROZEN_SYNTHETIC_FIXTURE_MANIFEST_SHA256);
  assert.equal(receipts.contract.sha256, FROZEN_SYNTHETIC_FIXTURE_CONTRACT_SHA256);
  assert.equal(receipts.tool.sha256, FROZEN_SYNTHETIC_FIXTURE_TOOL_SHA256);
  assert.equal(receipts.contractPayload.runtimeIdentityRules.fixtureKeysAreNotAuthorityIds, true);
  assert.equal(receipts.contractPayload.runtimeIdentityRules.captureFromServerReceiptOnly, true);
});

test('all 26 stages pass through the same driver authority state machine and capture only server IDs', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config);
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  const receipts = await runUntil(runStage, item.config);
  assert.equal(receipts.length, 26);
  assert.ok(receipts.every((receipt) => !('identityReceipt' in receipt) && receipt.authorityReceipt.serverAuthoritative === true));
  const bindings = runStage.getAuthorityBindings();
  assert.deepEqual(bindings.v1.documentId, V1_IDS.documentId);
  assert.equal(bindings.v1Revoked.lifecycleVersion, 2);
  assert.equal(bindings.v1Restored.lifecycleVersion, 3);
  assert.deepEqual(bindings.v2.documentId, V2_IDS.documentId);
  assert.deepEqual(bindings.answers, ANSWERS);
  assert.equal(runStage.getEvidenceLedger().status, 'PASS');
  assert.ok(receipts.every((receipt) => fs.existsSync(receipt.screenshotReceipt.path) && fs.existsSync(receipt.traceReceipt.path) && fs.existsSync(receipt.apiReceipt.path)));
  for (const receipt of receipts) {
    const rawApiBytes = fs.readFileSync(receipt.apiReceipt.path);
    assert.equal(digest(rawApiBytes), receipt.apiReceipt.responseSha256);
    assert.deepEqual(JSON.parse(rawApiBytes.toString('utf8')).authorityReceipt, receipt.authorityReceipt);
    const traceArtifact = JSON.parse(fs.readFileSync(receipt.traceReceipt.path, 'utf8'));
    assert.equal(traceArtifact.requestId, receipt.apiReceipt.requestId);
    assert.equal(traceArtifact.responseSha256, receipt.apiReceipt.responseSha256);
  }
});

test('tampered raw API response is rejected even when runtime keeps reporting the original authority receipt', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry) => {
    const tampered = JSON.parse(entry.apiExchange.responseBodyRaw);
    tampered.authorityReceipt.receiptId = 'tampered_receipt';
    entry.apiExchange.responseBodyRaw = JSON.stringify(tampered);
    entry.trace.responseSha256 = digest(Buffer.from(entry.apiExchange.responseBodyRaw, 'utf8'));
  }, { rebindAfterMutation: false });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await assert.rejects(
    () => runStage({ config: item.config, definition: RUN004_STAGES[0] }),
    /responseBody 与原始 API 响应不一致/,
  );
});

test('trace with the wrong requestId cannot be attached to an otherwise valid API response', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry) => {
    entry.trace.requestId = 'request-from-another-exchange';
  }, { rebindAfterMutation: false });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await assert.rejects(
    () => runStage({ config: item.config, definition: RUN004_STAGES[0] }),
    /trace requestId 与 API 请求不一致/,
  );
});

test('runtime self-reported authority boolean cannot override a contradictory raw API response', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry) => {
    entry.apiExchange.responseBody.authorityReceipt.serverAuthoritative = false;
    entry.apiExchange.responseBodyRaw = JSON.stringify(entry.apiExchange.responseBody);
    entry.trace.responseSha256 = digest(Buffer.from(entry.apiExchange.responseBodyRaw, 'utf8'));
  }, { rebindAfterMutation: false });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await assert.rejects(
    () => runStage({ config: item.config, definition: RUN004_STAGES[0] }),
    /runtime 自报 authorityReceipt 与原始 API 响应不一致/,
  );
});

test('runtime receives only previously captured authority bindings, never fixture production IDs', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (_observation, args) => {
    if (args.definition.stageId === 'DOCQA-LC-S03-WAIT-V1-ACTIVE') assert.equal(args.knownAuthorityBindings.v1, null);
    if (args.definition.stageId === 'DOCQA-LC-S04-OPEN-V1-ORIGINAL') assert.equal(args.knownAuthorityBindings.v1.documentId, V1_IDS.documentId);
  });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await runUntil(runStage, item.config, 'DOCQA-LC-S05-ATTACH-V1');
  assert.deepEqual(Object.keys(item.config.fixture.documents.v1).sort(), ['contentSha256', 'fileName']);
});

test('prefilled authority IDs in fixture config are rejected before runtime observation', async (t) => {
  const item = fixture(t);
  item.config.fixture.documents.v1.documentId = 'forbidden_prefill';
  const runtime = runtimeFor(item.config);
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[0] }), /字段集合不属于冻结合同/);
  assert.equal(runtime.calls.length, 0);
});

test('stage order is fail-closed and is not inferred from a V1/V2 ordinal split', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config);
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[2] }), /不是当前顺序中的下一阶段/);
  assert.equal(runtime.calls.length, 0);
});

test('identityReceipt side channel is rejected; authority must come from one server receipt', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry) => { entry.identityReceipt = { documentId: 'side_channel' }; });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[0] }), /observation字段集合不属于冻结合同/);
});

test('duplicate or forged dynamic testid fails closed', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry, args) => {
    if (args.definition.stageId === 'DOCQA-LC-S03-WAIT-V1-ACTIVE') {
      entry.locatorReceipts.document_card_testid = { testId: 'workspace-document-card-prefilled', count: 2 };
    }
  });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await runUntil(runStage, item.config, 'DOCQA-LC-S03-WAIT-V1-ACTIVE');
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[2] }), /服务器回执动态生成|精确命中 1 个元素/);
});

test('extra authority fields are rejected by the shared driver validator', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry) => { entry.authorityReceipt.untrustedProjection = true; });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[0] }), /字段必须精确匹配合同/);
});

test('HTTP 200 and completed counters cannot replace a strong V1 import receipt', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry, args) => {
    if (args.definition.receiptKind === 'IMPORT_V1_COMMAND') {
      entry.apiExchange.responseBody = { status: 'completed', importedCount: 1 };
      entry.authorityReceipt.facts.importedCountClaimedAsFinal = true;
    }
  });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await runStage({ config: item.config, definition: RUN004_STAGES[0] });
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[1] }), /非计数型最终回执/);
});

test('ACTIVE plus queryable=false lifecycle contradiction is rejected', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry, args) => {
    if (args.definition.receiptKind === 'V1_ACTIVATION') entry.authorityReceipt.document.queryable = false;
  });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await runUntil(runStage, item.config, 'DOCQA-LC-S03-WAIT-V1-ACTIVE');
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[2] }), /生命周期与可查询裁决矛盾/);
});

test('restore must reuse V1 IDs and advance lifecycle version', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry, args) => {
    if (args.definition.receiptKind === 'V1_RESTORED_ACTIVATION') {
      entry.authorityReceipt.document.documentId = 'server_doc_illegal_restore_copy';
      entry.locatorReceipts.document_card_testid.testId = 'workspace-document-card-server_doc_illegal_restore_copy';
    }
  });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await runUntil(runStage, item.config, 'DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE');
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[13] }), /恢复V1 未复用已捕获的 documentId/);
});

test('V2 must be a new server identity in the same family with the exact V1 predecessor', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry, args) => {
    if (args.definition.receiptKind === 'V2_ACTIVATION') {
      entry.authorityReceipt.document.sourceId = V1_IDS.sourceId;
    }
  });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await runUntil(runStage, item.config, 'DOCQA-LC-S21-WAIT-V2-ACTIVE');
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[20] }), /V2必须产生新的 sourceId/);
});

test('revocation must close all projections, not only the source row', async (t) => {
  const item = fixture(t);
  const runtime = runtimeFor(item.config, (entry, args) => {
    if (args.definition.receiptKind === 'V1_REVOKE_COMMAND') entry.authorityReceipt.facts.vectorQueryable = true;
  });
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await runUntil(runStage, item.config, 'DOCQA-LC-S10-CONFIRM-V1-REVOKE');
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[9] }), /全部不可查询/);
});

test('external model or remote writes cannot be enabled by injected config', async (t) => {
  const item = fixture(t);
  item.config.permit.payload.externalModelsEnabled = true;
  const runtime = runtimeFor(item.config);
  const runStage = createRun004DocqaStageAdapter({ runtime, artifactSink: item.artifactSink });
  await assert.rejects(() => runStage({ config: item.config, definition: RUN004_STAGES[0] }), /external model off/);
  assert.equal(runtime.calls.length, 0);
});

test('static report stays NO-runtime-claim and names the three real execution gaps', () => {
  const report = createRun004DocqaAdapterStaticReport();
  assert.equal(report.schemaVersion, 2);
  assert.equal(report.kind, DOCQA_STAGE_ADAPTER_KIND);
  assert.equal(report.status, 'CANDIDATE_NOT_EXECUTED');
  assert.equal(report.runtimeClaims, false);
  assert.equal(report.stages.length, 26);
  assert.ok(report.stages.every((stage) => stage.status === 'NOT_EVALUATED'));
  assert.deepEqual(RUN004_CURRENT_AUTHORITY_BLOCKERS.map((item) => item.id), [
    'DOCQA-BLOCK-P0-SERVER-RECEIPT-V2',
    'DOCQA-BLOCK-P0-REAL-BROWSER-RUN',
    'DOCQA-BLOCK-P0-TRUSTED-LAUNCH',
  ]);
});

test('a valid-JSON manifest copy with one changed stage cannot be substituted', (t) => {
  const item = fixture(t);
  const drifted = path.join(item.root, 'drifted-manifest.json');
  const original = JSON.parse(fs.readFileSync(new URL('./cycle004_run004_frontend_chain_manifest.json', import.meta.url), 'utf8'));
  original.stages[0].receiptKind = 'CLIENT_OPEN_WEAKENED';
  fs.writeFileSync(drifted, JSON.stringify(original));
  assert.throws(() => verifyRun004FrozenAdapterContracts({ manifestPath: drifted }), /manifest.*摘要漂移/);
});
