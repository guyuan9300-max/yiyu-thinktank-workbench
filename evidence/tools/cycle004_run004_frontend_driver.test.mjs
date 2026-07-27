import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  createRun004EvidenceLedger,
  createRun004StaticValidationPlan,
  executeRun004FrontendChain,
  failRun004Stage,
  loadRun004FrontendDriverConfig,
  passRun004Stage,
  recordApiTrace,
  recordDatabaseSnapshot,
  recordScreenshot,
  recordUiStep,
  RUN004_LOCATOR_TEMPLATES,
  RUN004_STAGES,
  startRun004Stage,
} from './cycle004_run004_frontend_driver.mjs';

const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');
const V1_HASH = '1'.repeat(64);
const V2_HASH = '2'.repeat(64);
const V1 = Object.freeze({
  documentId: 'doc_runtime_run004_v1',
  evidenceId: 'evidence_runtime_run004_v1',
  sourceId: 'source_runtime_run004_v1',
  versionFamilyId: 'family_runtime_run004',
  versionNumber: 1,
  predecessorDocumentId: null,
  contentSha256: V1_HASH,
  lifecycle: 'ACTIVE',
  lifecycleVersion: 1,
  versionState: 'CURRENT',
  queryable: true,
});
const V1_REVOKED = Object.freeze({ ...V1, lifecycle: 'REVOKED', lifecycleVersion: 2, queryable: false });
const V1_RESTORED = Object.freeze({ ...V1, lifecycleVersion: 3 });
const V2 = Object.freeze({
  documentId: 'doc_runtime_run004_v2',
  evidenceId: 'evidence_runtime_run004_v2',
  sourceId: 'source_runtime_run004_v2',
  versionFamilyId: V1.versionFamilyId,
  versionNumber: 2,
  predecessorDocumentId: V1.documentId,
  contentSha256: V2_HASH,
  lifecycle: 'ACTIVE',
  lifecycleVersion: 1,
  versionState: 'CURRENT',
  queryable: true,
});

function writeJson(target, payload) {
  const raw = `${JSON.stringify(payload, null, 2)}\n`;
  fs.writeFileSync(target, raw);
  return sha256(raw);
}

function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'cycle004-run004-driver-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const workbenchDataDir = path.join(root, 'cycle004-run004-workbench');
  const evidenceDir = path.join(root, 'cycle004-run004-evidence');
  fs.mkdirSync(workbenchDataDir);
  fs.mkdirSync(evidenceDir);
  const databasePath = path.join(workbenchDataDir, 'app.db');
  fs.writeFileSync(databasePath, 'synthetic isolated placeholder');
  const nonce = 'cycle004_run004_0123456789abcdef_nonce';
  const permitPath = path.join(root, 'permit.json');
  const permit = {
    schemaVersion: 1,
    kind: 'yiyu.lifecycle-lab-execution-permit.v1',
    experimentId: 'cycle004-run004',
    runNamespace: 'cycle004_run004',
    workbenchDataDir,
    evidenceDir,
    rendererPort: 4190,
    backendPort: 47955,
    cloudBackendPort: 47956,
    allowedTier: 'T1',
    allowedChain: 'CHAIN-P0-DOC-QA-001',
    remoteWritesEnabled: false,
    externalModelsEnabled: false,
    issuedAt: '2026-07-23T00:00:00.000Z',
    expiresAt: '2026-07-24T00:00:00.000Z',
    nonce,
    signingKeyId: 'test-run004-key',
    signatureAlgorithm: 'Ed25519',
    signatureBase64: 'synthetic-test-signature',
  };
  const permitSha = writeJson(permitPath, permit);
  const scopePath = path.join(root, 'scope.json');
  const scope = {
    schemaVersion: 1,
    kind: 'yiyu.cycle004-run004-frontend-scope.v2',
    authorizationState: 'AUTHORIZED',
    approval: { livePreflightPassed: true },
    runId: 'cycle004-run004',
    scopeId: 'cycle004-run004-frontend-golden-chain',
    nonce,
    permitSha256: permitSha,
    allowedEvidenceTier: 'T1_SYNTHETIC_DISPOSABLE_ONLY',
    chainId: 'CHAIN-P0-DOC-QA-001',
    ports: { frontend: 4190, backend: 47955, cdp: 9240 },
    paths: { workbenchDataDir, evidenceDir, databasePath },
    fixture: {
      synthetic: true,
      clientId: 'client_cycle004_run004',
      sandboxId: 'sbx_cycle004_run004',
      documents: {
        v1: { fileName: '同名验证资料.docx', contentSha256: V1_HASH },
        v2: { fileName: '同名验证资料.docx', contentSha256: V2_HASH },
      },
    },
  };
  const scopeSha = writeJson(scopePath, scope);
  return {
    root, permit, permitPath, scope, scopePath, workbenchDataDir, evidenceDir, databasePath,
    env: {
      YIYU_E2E_PERMIT_PATH: permitPath,
      YIYU_E2E_PERMIT_SHA256: permitSha,
      YIYU_E2E_SCOPE_MANIFEST: scopePath,
      YIYU_E2E_SCOPE_MANIFEST_SHA256: scopeSha,
      YIYU_E2E_RUN_ID: 'cycle004-run004',
      YIYU_E2E_SCOPE_ID: scope.scopeId,
      YIYU_E2E_NONCE: nonce,
      YIYU_E2E_EVIDENCE_DIR: evidenceDir,
      YIYU_E2E_DATABASE_PATH: databasePath,
      YIYU_FRONTEND_BASE: 'http://127.0.0.1:4190',
      YIYU_BACKEND_BASE: 'http://127.0.0.1:47955',
      YIYU_CDP_BASE: 'http://127.0.0.1:9240',
    },
  };
}

const validationOptions = { now: new Date('2026-07-23T12:00:00.000Z') };

function documentFor(definition, ledger) {
  if (definition.documentRole === 'NONE') return null;
  if (definition.stageId === 'DOCQA-LC-S03-WAIT-V1-ACTIVE') return { ...V1 };
  if (definition.stageId === 'DOCQA-LC-S10-CONFIRM-V1-REVOKE') return { ...V1_REVOKED };
  if (definition.stageId === 'DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE') return { ...V1_RESTORED };
  if (definition.stageId === 'DOCQA-LC-S21-WAIT-V2-ACTIVE') return { ...V2 };
  if (definition.documentRole === 'V1') return { ...ledger.authorityBindings.v1 };
  if (definition.documentRole === 'V1_REVOKED') return { ...ledger.authorityBindings.v1Revoked };
  if (definition.documentRole === 'V1_RESTORED') return { ...ledger.authorityBindings.v1Restored };
  return { ...ledger.authorityBindings.v2 };
}

function stageReceipt(config, ledger, definition, overrides = {}) {
  const document = documentFor(definition, ledger);
  const artifact = (kind) => {
    const artifactPath = path.join(config.evidenceDir, kind, `${definition.stageId}.json`);
    const raw = Buffer.from(`${kind}:${definition.stageId}`);
    fs.mkdirSync(path.dirname(artifactPath), { recursive: true });
    fs.writeFileSync(artifactPath, raw);
    return { stageId: definition.stageId, path: artifactPath, sha256: sha256(raw) };
  };
  const answerMessageId = definition.stageId === 'DOCQA-LC-S07-VERIFY-V1-ANSWER'
    || definition.stageId === 'DOCQA-LC-S08-OPEN-V1-CITATION'
    || definition.stageId === 'DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED'
    ? 'message_runtime_run004_v1'
    : definition.stageId === 'DOCQA-LC-S17-VERIFY-RESTORED-V1-ANSWER'
      || definition.stageId === 'DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION'
      ? 'message_runtime_run004_v1_restored'
      : definition.stageId === 'DOCQA-LC-S24-VERIFY-V2-ANSWER'
        || definition.stageId === 'DOCQA-LC-S25-OPEN-V2-CITATION'
        ? 'message_runtime_run004_v2'
        : null;
  const commandId = definition.stageId === 'DOCQA-LC-S02-IMPORT-V1'
    ? 'command_import_v1'
    : definition.stageId === 'DOCQA-LC-S10-CONFIRM-V1-REVOKE'
      ? 'command_revoke_v1'
      : definition.stageId === 'DOCQA-LC-S13-RESTORE-V1'
        ? 'command_restore_v1'
        : definition.stageId === 'DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2'
          ? 'command_import_v2'
          : null;
  const facts = { receiptKind: definition.receiptKind };
  if (definition.stageId === 'DOCQA-LC-S13-RESTORE-V1') facts.restoreSubmitted = true;
  if (definition.stageId === 'DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2') {
    facts.predecessorDocumentId = V1.documentId;
  }
  const assertions = { stageContractSatisfied: true };
  if (definition.receiptKind.endsWith('ORIGINAL_OPEN')) {
    Object.assign(assertions, { originalOpened: true, originalDocumentId: document.documentId });
  }
  if (definition.receiptKind.endsWith('CITATION_OPEN')) {
    Object.assign(assertions, {
      citationOpened: true,
      citationDocumentId: document.documentId,
      citationEvidenceId: document.evidenceId,
    });
  }
  if (definition.receiptKind === 'V1_REVOKED_CITATION') {
    Object.assign(assertions, { citationDisabled: true, disabledReason: '来源已撤销' });
  }
  if (definition.receiptKind === 'V1_TRASH_LOCATE') assertions.trashedDocumentLocated = true;
  if (definition.receiptKind === 'V1_RESTORE_COMMAND') assertions.restoreSubmitted = true;
  if (definition.receiptKind === 'V2_CITATION_OPEN') assertions.predecessorMatched = false;
  const receipt = {
    screenshotReceipt: artifact('screenshot'),
    traceReceipt: artifact('trace'),
    databaseBeforeReceipt: {
      ...artifact('database-before'),
      logicalDigest: 'a'.repeat(64),
      phase: 'before',
      queryOnly: true,
      requestId: `server-request-${definition.stageId}`,
    },
    databaseAfterReceipt: {
      ...artifact('database-after'),
      logicalDigest: 'b'.repeat(64),
      phase: 'after',
      queryOnly: true,
      requestId: `server-request-${definition.stageId}`,
    },
    apiReceipt: {
      ...artifact('api'),
      method: 'GET',
      url: `${config.backendBase}/api/v1/run004/${definition.stageId}`,
      status: 200,
      requestId: `request-${definition.stageId}`,
    },
    authorityReceipt: {
      kind: 'yiyu.docqa-stage-authority-receipt.v2',
      schemaVersion: 2,
      stageId: definition.stageId,
      runId: config.runId,
      chainId: config.chainId,
      clientId: config.fixture.clientId,
      sandboxId: config.fixture.sandboxId,
      serverAuthoritative: true,
      decision: 'ALLOW',
      receiptId: `receipt-${definition.stageId}`,
      authorityVersion: 1,
      document,
      answerMessageId,
      commandId,
      facts,
    },
    assertions,
  };
  return {
    ...receipt,
    ...overrides,
    authorityReceipt: { ...receipt.authorityReceipt, ...(overrides.authorityReceipt || {}) },
    assertions: { ...receipt.assertions, ...(overrides.assertions || {}) },
  };
}

function passThrough(config, ledger, lastIndex) {
  for (let index = 0; index <= lastIndex; index += 1) {
    const definition = RUN004_STAGES[index];
    startRun004Stage(ledger, definition.stageId);
    passRun004Stage(ledger, config, definition.stageId, stageReceipt(config, ledger, definition));
  }
}

test('scope only declares file content and ledger starts with no authority IDs', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config, { createdAt: '2026-07-23T12:00:00.000Z' });
  assert.deepEqual(Object.keys(config.fixture.documents.v1).sort(), ['contentSha256', 'fileName']);
  assert.equal(ledger.status, 'NOT_EXECUTED');
  assert.equal(ledger.stages.length, 26);
  assert.equal(ledger.authorityBindings.v1, null);
  assert.equal(ledger.authorityBindings.v2, null);
  assert.equal(ledger.claims.frontendExecuted, false);
});

test('26-stage manifest is ordered, unique and exactly matches the driver contract', () => {
  assert.equal(RUN004_STAGES.length, 26);
  assert.equal(new Set(RUN004_STAGES.map((stage) => stage.stageId)).size, 26);
  assert.equal(new Set(RUN004_STAGES.map((stage) => stage.receiptKind)).size, 26);
  assert.equal(RUN004_STAGES[0].stageId, 'DOCQA-LC-S01-OPEN-CLIENT');
  assert.equal(RUN004_STAGES[25].stageId, 'DOCQA-LC-S26-OPEN-V2-ORIGINAL');
  const allowed = new Set(Object.keys(RUN004_LOCATOR_TEMPLATES));
  assert.ok(RUN004_STAGES.every((stage) => stage.requiredLocatorFields.every((field) => allowed.has(field))));
  const manifest = JSON.parse(fs.readFileSync(new URL('./cycle004_run004_frontend_chain_manifest.json', import.meta.url), 'utf8'));
  assert.deepEqual(manifest.locatorTemplates, RUN004_LOCATOR_TEMPLATES);
  assert.deepEqual(
    manifest.stages.map(({ ordinal: _ordinal, ...stage }) => stage),
    RUN004_STAGES,
  );
  assert.equal(manifest.outOfChainCapabilities.some((item) => item.nameZh.includes('恢复')), false);
});

test('scope rejects every prefilled authority ID and same-content fake V2', (t) => {
  const withId = fixture(t);
  withId.scope.fixture.documents.v1.documentId = 'doc_prefilled';
  withId.env.YIYU_E2E_SCOPE_MANIFEST_SHA256 = writeJson(withId.scopePath, withId.scope);
  assert.throws(() => loadRun004FrontendDriverConfig(withId.env, validationOptions), /禁止预填/);

  const sameContent = fixture(t);
  sameContent.scope.fixture.documents.v2.contentSha256 = V1_HASH;
  sameContent.env.YIYU_E2E_SCOPE_MANIFEST_SHA256 = writeJson(sameContent.scopePath, sameContent.scope);
  assert.throws(() => loadRun004FrontendDriverConfig(sameContent.env, validationOptions), /内容摘要不同/);
});

test('stage order is fail-closed and static plan cannot claim execution', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config);
  assert.throws(() => startRun004Stage(ledger, RUN004_STAGES[1].stageId), /乱序执行/);
  const plan = createRun004StaticValidationPlan();
  assert.equal(plan.runtimeClaims, false);
  assert.equal(plan.stages.length, 26);
  assert.ok(plan.stages.every((stage) => stage.status === 'NOT_STARTED'));
});

test('V1 IDs are captured from S03 server authority receipt, never from stage index or fixture', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config);
  passThrough(config, ledger, 2);
  assert.deepEqual(ledger.authorityBindings.v1, V1);
  assert.equal('documentId' in config.fixture.documents.v1, false);
});

test('downstream V1 stage rejects any authority-ID drift', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config);
  passThrough(config, ledger, 2);
  const definition = RUN004_STAGES[3];
  startRun004Stage(ledger, definition.stageId);
  const receipt = stageReceipt(config, ledger, definition);
  receipt.authorityReceipt.document.documentId = 'doc_attacker_substitution';
  assert.throws(() => passRun004Stage(ledger, config, definition.stageId, receipt), /未复用已捕获的 documentId/);
  assert.equal(ledger.authorityBindings.v1.documentId, V1.documentId);
});

test('restored V1 must reuse all authority IDs and increment lifecycle version', (t) => {
  const wrongId = fixture(t);
  const configA = loadRun004FrontendDriverConfig(wrongId.env, validationOptions);
  const ledgerA = createRun004EvidenceLedger(configA);
  passThrough(configA, ledgerA, 12);
  const restoreStage = RUN004_STAGES[13];
  startRun004Stage(ledgerA, restoreStage.stageId);
  const wrongReceipt = stageReceipt(configA, ledgerA, restoreStage);
  wrongReceipt.authorityReceipt.document.sourceId = 'source_wrong_restore';
  assert.throws(() => passRun004Stage(ledgerA, configA, restoreStage.stageId, wrongReceipt), /未复用已捕获的 sourceId/);

  const stale = fixture(t);
  const configB = loadRun004FrontendDriverConfig(stale.env, validationOptions);
  const ledgerB = createRun004EvidenceLedger(configB);
  passThrough(configB, ledgerB, 12);
  startRun004Stage(ledgerB, restoreStage.stageId);
  const staleReceipt = stageReceipt(configB, ledgerB, restoreStage);
  staleReceipt.authorityReceipt.document.lifecycleVersion = V1_REVOKED.lifecycleVersion;
  assert.throws(() => passRun004Stage(ledgerB, configB, restoreStage.stageId, staleReceipt), /必须再次递增/);
});

test('V2 must use new document/evidence/source IDs, same family and predecessor V1', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config);
  passThrough(config, ledger, 20);
  assert.deepEqual(ledger.authorityBindings.v2, V2);
  assert.notEqual(ledger.authorityBindings.v2.documentId, ledger.authorityBindings.v1.documentId);
  assert.equal(ledger.authorityBindings.v2.versionFamilyId, ledger.authorityBindings.v1.versionFamilyId);
  assert.equal(ledger.authorityBindings.v2.predecessorDocumentId, ledger.authorityBindings.v1.documentId);
});

test('V2 capture rejects predecessor reuse as new document identity', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config);
  passThrough(config, ledger, 19);
  const definition = RUN004_STAGES[20];
  startRun004Stage(ledger, definition.stageId);
  const receipt = stageReceipt(config, ledger, definition);
  receipt.authorityReceipt.document.documentId = V1.documentId;
  assert.throws(() => passRun004Stage(ledger, config, definition.stageId, receipt), /新的 documentId/);
});

test('original, citation, trash and restore each require an independent receipt assertion', (t) => {
  for (const [index, field, pattern] of [
    [3, 'originalOpened', /原文打开回执/],
    [7, 'citationOpened', /引用打开回执/],
    [11, 'trashedDocumentLocated', /垃圾箱定位回执/],
    [12, 'restoreSubmitted', /恢复动作回执/],
  ]) {
    const item = fixture(t);
    const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
    const ledger = createRun004EvidenceLedger(config);
    if (index > 0) passThrough(config, ledger, index - 1);
    const definition = RUN004_STAGES[index];
    startRun004Stage(ledger, definition.stageId);
    const receipt = stageReceipt(config, ledger, definition);
    receipt.assertions[field] = false;
    assert.throws(() => passRun004Stage(ledger, config, definition.stageId, receipt), pattern);
  }
});

test('revoked citation remains fail-closed with a visible reason', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config);
  passThrough(config, ledger, 9);
  const definition = RUN004_STAGES[10];
  startRun004Stage(ledger, definition.stageId);
  const receipt = stageReceipt(config, ledger, definition);
  receipt.assertions = { stageContractSatisfied: true, citationDisabled: false, disabledReason: '' };
  assert.throws(() => passRun004Stage(ledger, config, definition.stageId, receipt), /旧引用必须禁用/);
});

test('receipt file hash drift prevents PASS without mutating bindings', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config);
  const definition = RUN004_STAGES[0];
  startRun004Stage(ledger, definition.stageId);
  const receipt = stageReceipt(config, ledger, definition);
  fs.appendFileSync(receipt.traceReceipt.path, 'tampered');
  assert.throws(() => passRun004Stage(ledger, config, definition.stageId, receipt), /trace回执摘要漂移/);
  assert.equal(ledger.authorityBindings.v1, null);
});

test('forged authority, undeclared fields and lifecycle contradictions fail closed', (t) => {
  const forged = fixture(t);
  const configA = loadRun004FrontendDriverConfig(forged.env, validationOptions);
  const ledgerA = createRun004EvidenceLedger(configA);
  const first = RUN004_STAGES[0];
  startRun004Stage(ledgerA, first.stageId);
  const forgedReceipt = stageReceipt(configA, ledgerA, first);
  forgedReceipt.authorityReceipt.serverAuthoritative = false;
  assert.throws(() => passRun004Stage(ledgerA, configA, first.stageId, forgedReceipt), /服务器最终权威/);

  const extra = fixture(t);
  const configB = loadRun004FrontendDriverConfig(extra.env, validationOptions);
  const ledgerB = createRun004EvidenceLedger(configB);
  startRun004Stage(ledgerB, first.stageId);
  const extraReceipt = stageReceipt(configB, ledgerB, first);
  extraReceipt.authorityReceipt.undeclaredProjection = 'forged';
  assert.throws(() => passRun004Stage(ledgerB, configB, first.stageId, extraReceipt), /字段必须精确匹配合同/);

  const contradiction = fixture(t);
  const configC = loadRun004FrontendDriverConfig(contradiction.env, validationOptions);
  const ledgerC = createRun004EvidenceLedger(configC);
  passThrough(configC, ledgerC, 1);
  const activation = RUN004_STAGES[2];
  startRun004Stage(ledgerC, activation.stageId);
  const contradictoryReceipt = stageReceipt(configC, ledgerC, activation);
  contradictoryReceipt.authorityReceipt.document.queryable = false;
  assert.throws(() => passRun004Stage(ledgerC, configC, activation.stageId, contradictoryReceipt), /生命周期与可查询裁决矛盾/);
});

test('one stage failure blocks every later stage', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config);
  passThrough(config, ledger, 2);
  startRun004Stage(ledger, RUN004_STAGES[3].stageId);
  failRun004Stage(ledger, RUN004_STAGES[3].stageId, new Error('synthetic adapter refusal'));
  assert.equal(ledger.status, 'FAIL');
  assert.ok(ledger.stages.slice(4).every((stage) => stage.status === 'BLOCKED'));
  assert.throws(() => startRun004Stage(ledger, RUN004_STAGES[4].stageId), /链已经失败/);
});

test('untrusted signature metadata cannot unlock the executor', async (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  let called = false;
  await assert.rejects(
    () => executeRun004FrontendChain(config, { runStage: () => { called = true; } }),
    /生产信任根的 Ed25519 验签/,
  );
  assert.equal(called, false);
});

test('shared runtime coordinates and missing env never fall back to DEV', (t) => {
  const missing = fixture(t);
  assert.throws(
    () => loadRun004FrontendDriverConfig({ ...missing.env, YIYU_BACKEND_BASE: '' }, validationOptions),
    /YIYU_BACKEND_BASE/,
  );
  const shared = fixture(t);
  shared.scope.ports.frontend = 4174;
  shared.permit.rendererPort = 4174;
  shared.env.YIYU_E2E_PERMIT_SHA256 = writeJson(shared.permitPath, shared.permit);
  shared.scope.permitSha256 = shared.env.YIYU_E2E_PERMIT_SHA256;
  shared.env.YIYU_E2E_SCOPE_MANIFEST_SHA256 = writeJson(shared.scopePath, shared.scope);
  shared.env.YIYU_FRONTEND_BASE = 'http://127.0.0.1:4174';
  assert.throws(() => loadRun004FrontendDriverConfig(shared.env, validationOptions), /共享\/保留端口/);
});

test('evidence helpers remain scoped and database snapshot is query-only', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config);
  recordUiStep(ledger, { id: 'open', action: '打开客户' });
  recordApiTrace(ledger, config, {
    method: 'GET',
    url: `${config.backendBase}/api/v1/clients/${config.fixture.clientId}`,
    status: 200,
  });
  const shot = path.join(config.evidenceDir, 'shot.png');
  fs.writeFileSync(shot, 'shot');
  recordScreenshot(ledger, config, {
    stage: RUN004_STAGES[0].stageId,
    path: shot,
    sha256: sha256('shot'),
  });
  const snapshotReceipt = path.join(config.evidenceDir, 'db-before.json');
  fs.writeFileSync(snapshotReceipt, 'db-before');
  recordDatabaseSnapshot(ledger, config, {
    phase: 'before',
    queryOnly: true,
    databasePath: config.databasePath,
    receiptPath: snapshotReceipt,
    sha256: sha256('db-before'),
    quickCheck: 'ok',
  });
  assert.equal(ledger.uiSteps.length, 1);
  assert.equal(ledger.apiTrace.length, 1);
  assert.equal(ledger.screenshots.length, 1);
  assert.equal(ledger.databaseSnapshots.before.queryOnly, true);
});

test('complete synthetic receipt sequence can pass all 26 contract stages without real execution', (t) => {
  const item = fixture(t);
  const config = loadRun004FrontendDriverConfig(item.env, validationOptions);
  const ledger = createRun004EvidenceLedger(config);
  passThrough(config, ledger, 25);
  assert.equal(ledger.status, 'PASS');
  assert.equal(ledger.stages.length, 26);
  assert.ok(ledger.stages.every((stage) => stage.status === 'PASS'));
  assert.equal(ledger.authorityBindings.commands.restoreV1, 'command_restore_v1');
  assert.equal(ledger.authorityBindings.answers.v2, 'message_runtime_run004_v2');
  assert.equal(ledger.claims.overallArchitectureGo, false);
});
