import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  armCanonicalBusinessRequestForTest,
  canonicalBusinessRequestForTest,
  createRun004DocqaBrowserRuntime,
  createRun004DocqaBrowserRuntimeForTest,
  fetchHeadersWithObservationPermitForTest,
  performNativeActionForTest,
  RUN004_ELECTRON_OPEN_STAGE_IDS,
  RUN004_SERVER_CAPTURED_STAGE_IDS,
  validateElectronOpenReceiptForTest,
  validateRun004BrowserIdentityBundle,
} from './cycle004_run004_browser_observer.mjs';
import {
  RUN004_CHAIN_ID,
  RUN004_LOCATOR_TEMPLATES,
  RUN004_STAGES,
} from './cycle004_run004_frontend_driver.mjs';

const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');
const V1_HASH = 'adb70d0c1ea7126bd5edd493e74e6662a16978bf44f519db7358f68d1d02883f';
const V2_HASH = 'b38365748cc114833057ae885fb38e04bd9a101b9a0b9dd236f5eb61a4a4cda5';
const VALID_ONE_PIXEL_PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
  'base64',
);
const SERVER_CAPTURED_STAGES = new Set(RUN004_SERVER_CAPTURED_STAGE_IDS);
const ELECTRON_OPEN_STAGES = new Set(RUN004_ELECTRON_OPEN_STAGE_IDS);

function makeRequestInterceptionPlan() {
  return {
    config: {
      backendBase: 'http://127.0.0.1:49152',
      fixture: { clientId: 'client_isolated_0001' },
    },
    definition: {
      stageId: 'DOCQA-LC-S06-SEND-V1-QUESTION',
      timeoutMs: 250,
    },
    knownAuthorityBindings: {},
  };
}

class FakeFetchClient {
  constructor() {
    this.listener = null;
    this.sent = [];
  }

  async send(method, params = {}) {
    this.sent.push({ method, params });
    return {};
  }

  subscribe(listener) {
    this.listener = listener;
    return () => {
      this.listener = null;
    };
  }

  emitPaused({ fetchId, networkId, url, method = 'POST', headers = {} }) {
    this.listener?.({
      method: 'Fetch.requestPaused',
      params: {
        requestId: fetchId,
        networkId,
        request: { url, method, headers },
      },
    });
  }
}

class FakeNativeImportClient {
  constructor() {
    this.evaluated = [];
    this.sent = [];
  }

  async evaluate(expression) {
    this.evaluated.push(expression);
    return { clicked: true };
  }

  async send(method, params = {}) {
    this.sent.push({ method, params });
    return {};
  }

  async waitFor() {
    return {
      method: 'Page.fileChooserOpened',
      params: { backendNodeId: 77 },
    };
  }
}

test('S02 导入动作编号绑定实际导入按钮，继续按钮不得继承同一编号', async () => {
  const client = new FakeNativeImportClient();
  const plan = {
    config: { fixture: { clientId: 'client_isolated_0001' } },
    definition: {
      stageId: 'DOCQA-LC-S02-IMPORT-V1',
      timeoutMs: 250,
      documentRole: 'NONE',
    },
    knownAuthorityBindings: {},
    action: {
      type: 'import',
      field: 'setup_document_import_trigger_testid',
      continueField: 'setup_continue_testid',
    },
    fixturePath: '/private/tmp/yiyu-docqa-v1.docx',
  };

  await performNativeActionForTest(
    client,
    plan,
    'lab-ui-123e4567-e89b-42d3-a456-426614174000',
    1784700000000,
  );

  assert.equal(client.evaluated.length, 2);
  assert.match(client.evaluated[0], /workspace-setup-document-import-trigger-client_isolated_0001/);
  assert.match(client.evaluated[0], /data-yiyu-lab-ui-action-id/);
  assert.match(client.evaluated[0], /1784700000000/);
  assert.match(client.evaluated[1], /workspace-setup-continue-client_isolated_0001/);
  assert.doesNotMatch(client.evaluated[1], /data-yiyu-lab-ui-action-id/);
});

function writeJson(target, payload) {
  const raw = Buffer.from(`${JSON.stringify(payload, null, 2)}\n`);
  fs.writeFileSync(target, raw);
  return sha256(raw);
}

function buildCategory(files) {
  const hash = createHash('sha256');
  for (const entry of files) {
    hash.update(entry.path);
    hash.update('\0');
    hash.update(String(entry.size));
    hash.update('\0');
    hash.update(entry.sha256);
    hash.update('\n');
  }
  return { digest: hash.digest('hex'), fileCount: files.length, files };
}

function makeFixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'cycle004-run004-observer-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const workbenchDataDir = path.join(root, 'cycle004-run004-workbench');
  const evidenceDir = path.join(root, 'cycle004-run004-evidence');
  const fixtureRoot = path.join(root, 'cycle004-run004-fixtures');
  fs.mkdirSync(workbenchDataDir);
  fs.mkdirSync(evidenceDir);
  fs.mkdirSync(path.join(fixtureRoot, 'v1'), { recursive: true });
  fs.mkdirSync(path.join(fixtureRoot, 'v2'), { recursive: true });
  const databasePath = path.join(workbenchDataDir, 'app.db');
  fs.writeFileSync(databasePath, 'isolated-database-bytes');
  const databaseSha256 = sha256(fs.readFileSync(databasePath));
  const v1Path = path.join(fixtureRoot, 'v1', '同名验证资料.txt');
  const v2Path = path.join(fixtureRoot, 'v2', '同名验证资料.txt');
  fs.writeFileSync(v1Path, 'fixture-v1');
  fs.writeFileSync(v2Path, 'fixture-v2');
  const testV1Hash = sha256(fs.readFileSync(v1Path));
  const testV2Hash = sha256(fs.readFileSync(v2Path));

  const programManifestPath = path.join(root, 'cycle004-run004-program.json');
  const programManifestSha256 = writeJson(programManifestPath, {
    program_id: 'YIYU-DB-HIGHWAY-V2-20260721',
    runtime_authority_contract_id: 'YIYU-LAB-RUNTIME-AUTHORITY-CONTRACT-v2.0.0',
    state: 'CANDIDATE_AUTHORIZED',
  });
  const buildReceiptPath = path.join(root, 'cycle004-run004-build.json');
  const buildCore = {
    schemaVersion: 1,
    kind: 'yiyu-lifecycle-lab-build-identity',
    source: buildCategory([{ path: 'src/main/main.ts', size: 10, sha256: 'a'.repeat(64) }]),
    dependencies: buildCategory([{ path: 'package-lock.json', size: 20, sha256: 'd'.repeat(64) }]),
    compiled: buildCategory([{ path: 'dist/renderer/index.js', size: 30, sha256: 'e'.repeat(64) }]),
  };
  const buildReceiptDigest = sha256(Buffer.from(JSON.stringify(buildCore), 'utf8'));
  const buildReceiptSha256 = writeJson(buildReceiptPath, {
    ...buildCore,
    receiptDigest: buildReceiptDigest,
  });
  const runtimeBindingPath = path.join(workbenchDataDir, '.yiyu-lab-authority-binding.json');
  const runtimeBindingSha256 = writeJson(runtimeBindingPath, {
    schemaVersion: 1,
    kind: 'yiyu.lifecycle-lab-authority-binding.v1',
    experimentId: 'cycle004-run004',
    runNamespace: 'cycle004_run004',
    authorizationPermitSha256: 'b'.repeat(64),
    programManifestSha256,
    buildReceiptDigest: buildReceiptDigest,
    workbenchDataDir,
    evidenceDir,
    rendererPort: 4190,
    backendPort: 47955,
    remoteWritesEnabled: false,
    externalModelsEnabled: false,
  });
  const runtimeReceiptPath = path.join(root, 'cycle004-run004-runtime.json');
  const runtimeReceiptSha256 = writeJson(runtimeReceiptPath, {
    schemaVersion: 1,
    kind: 'yiyu.run004-browser-runtime-identity.v1',
    runId: 'cycle004-run004',
    scopeId: 'cycle004-run004-frontend-golden-chain',
    permitSha256: 'b'.repeat(64),
    scopeManifestSha256: 'c'.repeat(64),
    runtimeBindingPath,
    runtimeBindingSha256,
    sourceManifestSha256: programManifestSha256,
    buildReceiptDigest: buildReceiptDigest,
    frontendBase: 'http://127.0.0.1:4190',
    backendBase: 'http://127.0.0.1:47955',
    cdpBase: 'http://127.0.0.1:9240',
    workbenchDataDir,
    evidenceDir,
    databasePath,
    electronPid: 31001,
    backendPid: 31002,
    cdpTargetId: 'page-cycle004-run004',
  });
  const databaseReceiptPath = path.join(root, 'cycle004-run004-database.json');
  const databaseReceiptSha256 = writeJson(databaseReceiptPath, {
    schemaVersion: 1,
    kind: 'yiyu.run004-database-identity.v1',
    runId: 'cycle004-run004',
    scopeId: 'cycle004-run004-frontend-golden-chain',
    permitSha256: 'b'.repeat(64),
    runtimeBindingSha256,
    databasePath,
    databaseSha256,
    size: fs.statSync(databasePath).size,
    device: fs.statSync(databasePath).dev,
    inode: fs.statSync(databasePath).ino,
    quickCheck: 'ok',
    queryOnlyProbe: true,
  });

  const config = {
    runId: 'cycle004-run004',
    scopeId: 'cycle004-run004-frontend-golden-chain',
    nonce: 'cycle004_run004_0123456789abcdef_nonce',
    chainId: RUN004_CHAIN_ID,
    trustedSignatureVerified: true,
    permit: {
      path: path.join(root, 'cycle004-run004-permit.json'),
      sha256: 'b'.repeat(64),
      payload: {
        experimentId: 'cycle004-run004',
        runNamespace: 'cycle004_run004',
        allowedTier: 'T1',
        allowedChain: RUN004_CHAIN_ID,
        remoteWritesEnabled: false,
        externalModelsEnabled: false,
        rendererPort: 4190,
        backendPort: 47955,
        workbenchDataDir,
        evidenceDir,
        syntheticFixtureRoot: fixtureRoot,
        programManifestPath,
        programManifestSha256,
        buildReceiptDigest: buildReceiptDigest,
      },
    },
    scope: { path: path.join(root, 'cycle004-run004-scope.json'), sha256: 'c'.repeat(64), payload: {} },
    frontendBase: 'http://127.0.0.1:4190',
    backendBase: 'http://127.0.0.1:47955',
    cdpBase: 'http://127.0.0.1:9240',
    ports: { frontend: 4190, backend: 47955, cdp: 9240 },
    workbenchDataDir,
    evidenceDir,
    databasePath,
    fixture: {
      clientId: 'client_cycle004_run004',
      sandboxId: 'sbx_cycle004_run004',
      documents: {
        v1: { fileName: '同名验证资料.txt', contentSha256: testV1Hash },
        v2: { fileName: '同名验证资料.txt', contentSha256: testV2Hash },
      },
    },
  };
  const identities = {
    source: { path: programManifestPath, sha256: programManifestSha256 },
    build: { path: buildReceiptPath, sha256: buildReceiptSha256 },
    runtime: { path: runtimeReceiptPath, sha256: runtimeReceiptSha256 },
    database: { path: databaseReceiptPath, sha256: databaseReceiptSha256 },
  };
  return { config, identities, paths: { databasePath, v1Path, v2Path } };
}

function authorityReceipt(config, definition) {
  const isNone = definition.documentRole === 'NONE';
  const isV2 = definition.documentRole === 'V2';
  const document = isNone ? null : {
    documentId: isV2 ? 'doc_cycle004_run004_v2' : 'doc_cycle004_run004_v1',
    evidenceId: isV2 ? 'evidence_cycle004_run004_v2' : 'evidence_cycle004_run004_v1',
    sourceId: isV2 ? 'source_cycle004_run004_v2' : 'source_cycle004_run004_v1',
    versionFamilyId: 'family_cycle004_run004',
    versionNumber: isV2 ? 2 : 1,
    predecessorDocumentId: isV2 ? 'doc_cycle004_run004_v1' : null,
    contentSha256: isV2
      ? config.fixture.documents.v2.contentSha256
      : config.fixture.documents.v1.contentSha256,
    lifecycle: definition.documentRole === 'V1_REVOKED' ? 'REVOKED' : 'ACTIVE',
    lifecycleVersion: definition.documentRole === 'V1_RESTORED' ? 3 : definition.documentRole === 'V1_REVOKED' ? 2 : 1,
    versionState: 'CURRENT',
    queryable: definition.documentRole !== 'V1_REVOKED',
  };
  return {
    schemaVersion: 2,
    kind: 'yiyu.docqa-stage-authority-receipt.v2',
    stageId: definition.stageId,
    chainId: RUN004_CHAIN_ID,
    runId: config.runId,
    clientId: config.fixture.clientId,
    sandboxId: config.fixture.sandboxId,
    serverAuthoritative: true,
    decision: 'ALLOW',
    receiptId: `receipt-${definition.stageId}`,
    authorityVersion: 1,
    document,
    answerMessageId: definition.receiptKind.includes('ANSWER') || definition.receiptKind.includes('CITATION')
      ? `message-${definition.documentRole.toLowerCase()}` : null,
    commandId: definition.receiptKind.includes('COMMAND') ? `command-${definition.stageId}` : null,
    facts: { receiptKind: definition.receiptKind },
  };
}

function interpolate(template, values) {
  return template.replace(/\$\{([^}]+)\}/g, (_, key) => values[key]);
}

function databaseSnapshot(config, definition, requestId, phase) {
  const tables = Object.fromEntries(Array.from({ length: 28 }, (_, index) => [
    `table_${String(index + 1).padStart(2, '0')}`,
    { columns: ['id'], count: 0, rows: [], logicalDigest: sha256(`table-${index}`) },
  ]));
  return {
    schemaVersion: 1,
    kind: 'yiyu.run004-stage-database-snapshot.v1',
    runId: config.runId,
    scopeId: config.scopeId,
    stageId: definition.stageId,
    phase,
    requestId,
    queryOnly: true,
    mutationProbeDenied: true,
    authorizerMutationActionsDenied: 1,
    databasePath: config.databasePath,
    databaseFiles: { main: {}, wal: null, shm: null },
    sqlite: {
      libraryVersion: '3.50.4',
      userVersion: 1,
      schemaVersion: 1,
      dataVersion: 1,
      quickCheck: ['ok'],
      foreignKeyViolations: 0,
    },
    scope: {
      clientId: config.fixture.clientId,
      sandboxId: config.fixture.sandboxId,
      observedClientIds: [config.fixture.clientId],
      observedSandboxIds: [config.fixture.sandboxId],
    },
    tables,
    consistencyChecks: Array.from({ length: 14 }, (_, index) => ({
      checkId: `check-${index}`,
      violationCount: 0,
      passed: true,
    })),
    logicalDigest: sha256(`${definition.stageId}-${phase}`),
  };
}

function rawBrowserResult(config, definition, mutate = null) {
  const receipt = authorityReceipt(config, definition);
  const isServerCaptured = SERVER_CAPTURED_STAGES.has(definition.stageId);
  const isElectronOpen = ELECTRON_OPEN_STAGES.has(definition.stageId);
  const actionResponseBodyRaw = JSON.stringify({ ok: true, stageId: definition.stageId });
  const actionRequestId = `action-${definition.stageId}`;
  const actionResponseSha256 = sha256(Buffer.from(actionResponseBodyRaw));
  if (isServerCaptured) {
    receipt.facts.actionRequestId = actionRequestId;
    receipt.facts.actionResponseSha256 = actionResponseSha256;
  }
  const values = {
    clientId: config.fixture.clientId,
    documentId: receipt.document?.documentId,
    evidenceId: receipt.document?.evidenceId,
    messageId: receipt.answerMessageId,
  };
  const locatorStates = Object.fromEntries(definition.requiredLocatorFields.map((field) => [field, {
    testId: interpolate(RUN004_LOCATOR_TEMPLATES[field], values),
    count: 1,
    visible: true,
    enabled: definition.receiptKind !== 'V1_REVOKED_CITATION',
    text: definition.receiptKind.includes('ANSWER') ? '2042-03-14 蓝色灯塔检查 虚构角色甲' : '已完成',
  }]));
  const responseBodyRaw = JSON.stringify({
    requestId: isServerCaptured ? actionRequestId : `request-${definition.stageId}`,
    authorityReceipt: receipt,
  });
  const semanticRequestId = isServerCaptured ? actionRequestId : `request-${definition.stageId}`;
  const resultLocatorStates = {
    stage_result_testid: {
      testId: `workspace-stage-result-${definition.stageId}`,
      count: 1,
      visible: true,
      enabled: true,
      text: `${definition.stageId} ${definition.receiptKind === 'V1_REVOKED_CITATION' ? '来源已撤销' : '已完成'}`,
    },
  };
  const domResultSnapshot = {
    kind: 'yiyu.run004-dom-result-snapshot.v1',
    stageId: definition.stageId,
    capturedAt: '2042-01-01T00:00:01.000Z',
    resultLocatorStates,
  };
  const result = {
    actionExchange: isServerCaptured ? {
      method: isElectronOpen ? 'GET' : 'POST',
      url: isElectronOpen
        ? `${config.backendBase}/api/v1/clients/${config.fixture.clientId}/documents/${receipt.document.documentId}/authorized-content`
        : `${config.backendBase}/api/v1/action/${definition.stageId}`,
      status: 200,
      requestId: actionRequestId,
      responseBodyRaw: isElectronOpen ? null : actionResponseBodyRaw,
      responseSha256: actionResponseSha256,
    } : null,
    api: {
      method: definition.receiptKind.includes('COMMAND') ? 'POST' : 'GET',
      url: `${config.backendBase}/api/v1/lab/docqa/stages/${definition.stageId}`,
      status: 200,
      requestId: `request-${definition.stageId}`,
      responseBodyRaw,
    },
    databaseSnapshots: {
      before: databaseSnapshot(config, definition, semanticRequestId, 'before'),
      after: databaseSnapshot(config, definition, semanticRequestId, 'after'),
    },
    domResultSnapshot,
    locatorStates,
    resultLocatorStates,
    screenshotBytes: Buffer.from(VALID_ONE_PIXEL_PNG),
    traceEvents: [
      { name: 'stage-begin', at: '2042-01-01T00:00:00.000Z' },
      ...(isServerCaptured ? [{
        name: 'network-ui-action-response',
        requestId: actionRequestId,
        responseSha256: actionResponseSha256,
      }] : []),
      {
        name: 'network-authority-receipt',
        requestId: `request-${definition.stageId}`,
        responseSha256: sha256(Buffer.from(responseBodyRaw)),
      },
    ],
    uiProof: {
      kind: 'yiyu.run004-ui-stage-proof.v1',
      stageId: definition.stageId,
      source: 'CDP_DOM_AND_NETWORK',
      actionPerformed: !new Set([
        'DOCQA-LC-S03-WAIT-V1-ACTIVE',
        'DOCQA-LC-S07-VERIFY-V1-ANSWER',
        'DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED',
        'DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE',
        'DOCQA-LC-S17-VERIFY-RESTORED-V1-ANSWER',
        'DOCQA-LC-S21-WAIT-V2-ACTIVE',
        'DOCQA-LC-S24-VERIFY-V2-ANSWER',
      ]).has(definition.stageId),
      observationPerformed: true,
      resultSnapshotSha256: sha256(Buffer.from(JSON.stringify(domResultSnapshot, (_key, item) => {
        if (!item || Array.isArray(item) || typeof item !== 'object') return item;
        return Object.fromEntries(Object.keys(item).sort().map((key) => [key, item[key]]));
      }))),
    },
  };
  if (mutate) mutate(result, receipt);
  return result;
}

function argsFor(config, definition) {
  return {
    chainId: RUN004_CHAIN_ID,
    config,
    definition,
    knownAuthorityBindings: {
      v1: null,
      v1Revoked: null,
      v1Restored: null,
      v2: null,
      answers: { v1: null, v1Restored: null, v2: null },
      commands: { importV1: null, revokeV1: null, restoreV1: null, importV2: null },
    },
    requiredLocatorFields: [...definition.requiredLocatorFields],
    signal: new AbortController().signal,
  };
}

function runtimeFor(t, mutateResult = null) {
  const fixture = makeFixture(t);
  const calls = [];
  const browserFactory = async () => ({
    async observeRawStage(plan) {
      calls.push(plan);
      return rawBrowserResult(fixture.config, plan.definition, mutateResult);
    },
  });
  const runtime = createRun004DocqaBrowserRuntimeForTest({
    config: fixture.config,
    identityBundle: fixture.identities,
    browserFactory,
  });
  return { ...fixture, runtime, calls };
}

test('反对门：缺少生产信任配置时，在创建浏览器连接前拒绝', (t) => {
  const fixture = makeFixture(t);
  fixture.config.trustedSignatureVerified = false;
  assert.throws(() => createRun004DocqaBrowserRuntime({
    config: fixture.config,
    identityBundle: fixture.identities,
  }), /签名配置|生产信任/);
});

test('反对门：生产 runtime 禁止注入假浏览器或测试网络实现', (t) => {
  const fixture = makeFixture(t);
  assert.throws(() => createRun004DocqaBrowserRuntime({
    config: fixture.config,
    identityBundle: fixture.identities,
    browserFactory: async () => ({ observeRawStage() {} }),
  }), /禁止注入测试浏览器/);
});

test('反对门：共享 DEV 端口和默认数据库永远不能成为回退目标', (t) => {
  const fixture = makeFixture(t);
  fixture.config.frontendBase = 'http://127.0.0.1:4174';
  fixture.config.ports.frontend = 4174;
  assert.throws(() => validateRun004BrowserIdentityBundle(fixture.config, fixture.identities), /共享|保留端口|隔离/);
});

test('反对门：source/build/runtime/database 任一身份摘要漂移即拒绝', (t) => {
  const fixture = makeFixture(t);
  for (const name of ['source', 'build', 'runtime', 'database']) {
    const copy = structuredClone(fixture.identities);
    copy[name].sha256 = 'f'.repeat(64);
    assert.throws(() => validateRun004BrowserIdentityBundle(fixture.config, copy), new RegExp(name, 'i'));
  }
});

test('真实观察最小正例：返回原始 API、动态 locator、PNG 和同请求 trace', async (t) => {
  const { config, runtime, calls } = runtimeFor(t);
  const definition = RUN004_STAGES[0];
  const observed = await runtime.observeStage(argsFor(config, definition));
  assert.equal(calls.length, 1);
  assert.equal(observed.stageId, definition.stageId);
  assert.equal(observed.apiExchange.url.startsWith(`${config.backendBase}/`), true);
  assert.equal(observed.apiExchange.responseBody.authorityReceipt.stageId, definition.stageId);
  assert.equal(observed.locatorReceipts.client_row_testid.testId, `workspace-client-row-${config.fixture.clientId}`);
  assert.equal(observed.screenshotBytes.subarray(0, 8).toString('hex'), '89504e470d0a1a0a');
  assert.equal(observed.trace.requestId, observed.apiExchange.requestId);
  assert.equal(observed.assertions.stageContractSatisfied, true);
});

test('反对门：共享后端或非原始 JSON 响应不能伪装权威证据', async (t) => {
  const first = runtimeFor(t, (result) => { result.api.url = 'http://127.0.0.1:47831/api/v1/fake'; });
  await assert.rejects(first.runtime.observeStage(argsFor(first.config, RUN004_STAGES[0])), /隔离后端|越界/);

  const second = runtimeFor(t, (result) => { result.api.responseBodyRaw = '{"ok":true}'; });
  await assert.rejects(second.runtime.observeStage(argsFor(second.config, RUN004_STAGES[0])), /authorityReceipt|权威/);
});

test('反对门：动态 locator 不是服务器回执编号或命中多个元素时拒绝', async (t) => {
  const first = runtimeFor(t, (result) => {
    result.locatorStates.client_row_testid.testId = 'workspace-client-row-attacker';
  });
  await assert.rejects(first.runtime.observeStage(argsFor(first.config, RUN004_STAGES[0])), /动态|testid|编号/);

  const second = runtimeFor(t, (result) => { result.locatorStates.client_row_testid.count = 2; });
  await assert.rejects(second.runtime.observeStage(argsFor(second.config, RUN004_STAGES[0])), /精确命中 1/);
});

test('反对门：按钮有响应但完整业务结果未被 UI 证明时拒绝', async (t) => {
  const fixture = runtimeFor(t, (result) => {
    result.resultLocatorStates.stage_result_testid.count = 0;
    result.domResultSnapshot.resultLocatorStates.stage_result_testid.count = 0;
  });
  await assert.rejects(fixture.runtime.observeStage(argsFor(fixture.config, RUN004_STAGES[0])), /结果态 DOM|唯一结果态/);
});

test('反对门：回答阶段只显示消息框但缺少预期内容时拒绝', async (t) => {
  const fixture = runtimeFor(t, (result) => {
    if (result.locatorStates.answer_message_testid) {
      result.locatorStates.answer_message_testid.text = '我收到了你的问题。';
    }
  });
  const definition = RUN004_STAGES.find((item) => item.stageId === 'DOCQA-LC-S07-VERIFY-V1-ANSWER');
  for (const prior of RUN004_STAGES.slice(0, RUN004_STAGES.indexOf(definition))) {
    await fixture.runtime.observeStage(argsFor(fixture.config, prior));
  }
  await assert.rejects(fixture.runtime.observeStage(argsFor(fixture.config, definition)), /回答内容|蓝色灯塔|2042/);
});

test('反对门：空截图、非 PNG、空 trace 或请求错配全部拒绝', async (t) => {
  const cases = [
    (result) => { result.screenshotBytes = Buffer.alloc(0); },
    (result) => { result.screenshotBytes = Buffer.from('not-png'); },
    (result) => { result.traceEvents = []; },
    (result) => {
      result.traceEvents.find((event) => event.name === 'network-authority-receipt').requestId = 'request-attacker';
    },
  ];
  for (const mutate of cases) {
    const fixture = runtimeFor(t, mutate);
    await assert.rejects(fixture.runtime.observeStage(argsFor(fixture.config, RUN004_STAGES[0])), /截图|PNG|trace|requestId|请求/);
  }
});

test('反对门：数据库前后快照缺失、请求错绑或跨客户数据全部拒绝', async (t) => {
  const missing = runtimeFor(t, (result) => {
    delete result.databaseSnapshots.after;
  });
  await assert.rejects(
    () => missing.runtime.observeStage(argsFor(missing.config, RUN004_STAGES[0])),
    /databaseSnapshots|字段集合/,
  );

  const wrongRequest = runtimeFor(t, (result) => {
    result.databaseSnapshots.before.requestId = 'request-attacker-substitution';
  });
  await assert.rejects(
    () => wrongRequest.runtime.observeStage(argsFor(wrongRequest.config, RUN004_STAGES[0])),
    /数据库快照没有绑定本次阶段、请求/,
  );

  const crossClient = runtimeFor(t, (result) => {
    result.databaseSnapshots.after.scope.observedClientIds.push('client_other_scope');
  });
  await assert.rejects(
    () => crossClient.runtime.observeStage(argsFor(crossClient.config, RUN004_STAGES[0])),
    /跨客户或跨 sandbox/,
  );
});

test('反对门：仅有 PNG 魔数、零尺寸或损坏 IDAT 都不能成为截图证据', async (t) => {
  const cases = [
    Buffer.from('89504e470d0a1a0a', 'hex'),
    Buffer.concat([VALID_ONE_PIXEL_PNG.subarray(0, 16), Buffer.alloc(32)]),
    Buffer.from(VALID_ONE_PIXEL_PNG.map((byte, index) => (index === 45 ? byte ^ 0xff : byte))),
  ];
  for (const screenshotBytes of cases) {
    const fixture = runtimeFor(t, (result) => { result.screenshotBytes = screenshotBytes; });
    await assert.rejects(fixture.runtime.observeStage(argsFor(fixture.config, RUN004_STAGES[0])), /截图|PNG|解码|尺寸|chunk/);
  }
});

test('反对门：动作 requestId、动作响应摘要或权威关联任一漂移即拒绝', async (t) => {
  const mutations = [
    (result) => { result.actionExchange.requestId = 'action-attacker'; },
    (result) => { result.actionExchange.responseSha256 = 'f'.repeat(64); },
    (result) => {
      const body = JSON.parse(result.api.responseBodyRaw);
      body.authorityReceipt.facts.actionResponseSha256 = 'e'.repeat(64);
      result.api.responseBodyRaw = JSON.stringify(body);
    },
  ];
  for (const mutate of mutations) {
    const fixture = runtimeFor(t, (result) => {
      if (result.actionExchange) mutate(result);
    });
    await fixture.runtime.observeStage(argsFor(fixture.config, RUN004_STAGES[0]));
    await assert.rejects(fixture.runtime.observeStage(argsFor(fixture.config, RUN004_STAGES[1])), /动作|requestId|摘要|绑定/);
  }
});

test('反对门：DOM 结果快照必须独立、可见、含服务器稳定编号且摘要绑定 UI 证明', async (t) => {
  const mutations = [
    (result) => { result.resultLocatorStates.stage_result_testid.testId = result.locatorStates.client_row_testid.testId; },
    (result) => { result.resultLocatorStates.stage_result_testid.text = '看起来成功了'; },
    (result) => { result.uiProof.resultSnapshotSha256 = 'f'.repeat(64); },
  ];
  for (const mutate of mutations) {
    const fixture = runtimeFor(t, (result, receipt) => {
      mutate(result, receipt);
      result.domResultSnapshot.resultLocatorStates = structuredClone(result.resultLocatorStates);
    });
    await assert.rejects(fixture.runtime.observeStage(argsFor(fixture.config, RUN004_STAGES[0])), /结果态|稳定编号|快照|绑定/);
  }
});

test('反对门：config 对象、阶段合同或运行顺序变化后不允许继续观察', async (t) => {
  const switched = runtimeFor(t);
  const definition = RUN004_STAGES[0];
  const copiedConfig = structuredClone(switched.config);
  await assert.rejects(switched.runtime.observeStage({ ...argsFor(copiedConfig, definition) }), /同一|config|配置/);

  const changed = runtimeFor(t);
  const forged = { ...definition, timeoutMs: definition.timeoutMs + 1 };
  await assert.rejects(changed.runtime.observeStage(argsFor(changed.config, forged)), /阶段|冻结/);

  const reordered = runtimeFor(t);
  await assert.rejects(
    reordered.runtime.observeStage(argsFor(reordered.config, RUN004_STAGES[1])),
    /下一阶段/,
  );
});

test('双门：只给点击后唯一精确请求注入一次性许可，背景请求保持无标签', async () => {
  const plan = makeRequestInterceptionPlan();
  const client = new FakeFetchClient();
  const permit = {
    observationPermit: 'permit-secret-0001',
    observationRequestId: 'obs-request-0001',
  };
  const interceptor = await armCanonicalBusinessRequestForTest(
    client,
    plan,
    permit,
    'ui-action-0001',
  );
  client.emitPaused({
    fetchId: 'fetch-background',
    networkId: 'network-background',
    url: 'http://127.0.0.1:49152/api/v1/health',
    method: 'GET',
    headers: { Accept: 'application/json' },
  });
  interceptor.beginAction();
  client.emitPaused({
    fetchId: 'fetch-action',
    networkId: 'network-action',
    url: 'http://127.0.0.1:49152/api/v1/clients/client_isolated_0001/workspace/chat/start',
    headers: {
      'X-Yiyu-Lab-Ui-Action-Id': 'ui-action-0001',
      'X-Yiyu-Lab-Stage-Id': plan.definition.stageId,
    },
  });
  assert.equal(await interceptor.releaseSingle(), 'network-action');
  await interceptor.finish();
  await interceptor.close();

  const background = client.sent.find(
    (item) => item.method === 'Fetch.continueRequest'
      && item.params.requestId === 'fetch-background',
  );
  assert.deepEqual(background.params, { requestId: 'fetch-background' });
  const action = client.sent.find(
    (item) => item.method === 'Fetch.continueRequest'
      && item.params.requestId === 'fetch-action',
  );
  const headers = Object.fromEntries(action.params.headers.map(({ name, value }) => [name, value]));
  assert.equal(headers['X-Yiyu-Lab-Observation-Permit'], permit.observationPermit);
  assert.equal(headers['X-Yiyu-Lab-Ui-Action-Id'], 'ui-action-0001');
  assert.equal(headers['X-Yiyu-Lab-Stage-Id'], plan.definition.stageId);
  assert.equal(
    client.sent.filter(
      (item) => item.method === 'Fetch.continueRequest'
        && item.params.requestId === 'fetch-action',
    ).length,
    1,
  );
});

test('双门反对门：点击前背景同路径请求或点击后双请求都不能冒充一次用户动作', async () => {
  const plan = makeRequestInterceptionPlan();
  const exactUrl = 'http://127.0.0.1:49152/api/v1/clients/client_isolated_0001/workspace/chat/start';
  const permit = {
    observationPermit: 'permit-secret-0002',
    observationRequestId: 'obs-request-0002',
  };

  const preActionClient = new FakeFetchClient();
  const preAction = await armCanonicalBusinessRequestForTest(
    preActionClient,
    plan,
    permit,
    'ui-action-0002',
  );
  preActionClient.emitPaused({
    fetchId: 'fetch-pre-action',
    networkId: 'network-pre-action',
    url: exactUrl,
    headers: {
      'X-Yiyu-Lab-Ui-Action-Id': 'ui-action-0002',
      'X-Yiyu-Lab-Stage-Id': plan.definition.stageId,
    },
  });
  preAction.beginAction();
  await assert.rejects(
    preAction.releaseSingle(),
    /唯一、动作后、精确匹配/,
  );
  await preAction.close();

  const duplicateClient = new FakeFetchClient();
  const duplicate = await armCanonicalBusinessRequestForTest(
    duplicateClient,
    plan,
    permit,
    'ui-action-0003',
  );
  duplicate.beginAction();
  duplicateClient.emitPaused({
    fetchId: 'fetch-duplicate-1',
    networkId: 'network-duplicate-1',
    url: exactUrl,
    headers: {
      'X-Yiyu-Lab-Ui-Action-Id': 'ui-action-0003',
      'X-Yiyu-Lab-Stage-Id': plan.definition.stageId,
    },
  });
  duplicateClient.emitPaused({
    fetchId: 'fetch-duplicate-2',
    networkId: 'network-duplicate-2',
    url: exactUrl,
    headers: {
      'X-Yiyu-Lab-Ui-Action-Id': 'ui-action-0003',
      'X-Yiyu-Lab-Stage-Id': plan.definition.stageId,
    },
  });
  await assert.rejects(
    duplicate.releaseSingle(),
    /唯一、动作后、精确匹配/,
  );
  await duplicate.close();
});

test('反对门：点击后唯一同路径后台请求没有点击标记时不得获得许可', async () => {
  const plan = makeRequestInterceptionPlan();
  const exactUrl = 'http://127.0.0.1:49152/api/v1/clients/client_isolated_0001/workspace/chat/start';
  const client = new FakeFetchClient();
  const interceptor = await armCanonicalBusinessRequestForTest(
    client,
    plan,
    {
      observationPermit: 'permit-secret-background',
      observationRequestId: 'obs-request-background',
    },
    'ui-action-background',
  );
  interceptor.beginAction();
  client.emitPaused({
    fetchId: 'fetch-background-after-click',
    networkId: 'network-background-after-click',
    url: exactUrl,
  });
  await assert.rejects(interceptor.releaseSingle(), /唯一、动作后、精确匹配/);
  await interceptor.close();
  const continued = client.sent.find(
    (item) => item.method === 'Fetch.continueRequest'
      && item.params.requestId === 'fetch-background-after-click',
  );
  assert.deepEqual(continued?.params, { requestId: 'fetch-background-after-click' });
});

test('请求合同：聊天只接受前台真实 start 路径，点击标记必须原样匹配', () => {
  const plan = makeRequestInterceptionPlan();
  const exact = {
    url: 'http://127.0.0.1:49152/api/v1/clients/client_isolated_0001/workspace/chat/start',
    method: 'POST',
  };
  assert.equal(canonicalBusinessRequestForTest(plan, exact), true);
  assert.equal(canonicalBusinessRequestForTest(plan, {
    ...exact,
    url: 'http://127.0.0.1:49152/api/v1/clients/client_isolated_0001/workspace/chat',
  }), false);
  const headers = fetchHeadersWithObservationPermitForTest({
    headers: {
      Accept: 'application/json',
      'x-yiyu-lab-stage-id': plan.definition.stageId,
      'x-yiyu-lab-ui-action-id': 'real-ui-action',
    },
  }, plan, { observationPermit: 'server-token' }, 'real-ui-action');
  assert.deepEqual(
    headers.filter(({ name }) => name.toLowerCase() === 'x-yiyu-lab-observation-permit'),
    [{ name: 'X-Yiyu-Lab-Observation-Permit', value: 'server-token' }],
  );
  assert.throws(() => fetchHeadersWithObservationPermitForTest({
    headers: {
      'x-yiyu-lab-stage-id': 'forged-stage',
      'x-yiyu-lab-ui-action-id': 'real-ui-action',
    },
  }, plan, { observationPermit: 'server-token' }, 'real-ui-action'), /真实点击处理器/);
});

test('请求合同：三个附件阶段只接受服务端工作资料授权端点', () => {
  for (const stageId of [
    'DOCQA-LC-S05-ATTACH-V1',
    'DOCQA-LC-S15-ATTACH-RESTORED-V1',
    'DOCQA-LC-S22-ATTACH-V2',
  ]) {
    const plan = {
      config: {
        backendBase: 'http://127.0.0.1:49152',
        fixture: { clientId: 'client_isolated_0001' },
      },
      definition: { stageId, timeoutMs: 250 },
      knownAuthorityBindings: {},
    };
    assert.equal(canonicalBusinessRequestForTest(plan, {
      url: 'http://127.0.0.1:49152/api/v1/clients/client_isolated_0001/workspace/working-documents/authorize',
      method: 'POST',
    }), true);
    assert.equal(canonicalBusinessRequestForTest(plan, {
      url: 'http://127.0.0.1:49152/api/v1/clients/client_isolated_0001/workspace/chat/start',
      method: 'POST',
    }), false);
  }
});

test('Electron 原件观察：只接受主进程精确路径、许可编号和无路径泄露回执', () => {
  const stageId = 'DOCQA-LC-S04-OPEN-V1-ORIGINAL';
  const plan = {
    config: {
      backendBase: 'http://127.0.0.1:49152',
      fixture: { clientId: 'client_isolated_0001' },
    },
    definition: { stageId, documentRole: 'V1' },
    knownAuthorityBindings: {
      v1: { documentId: 'doc_v1', evidenceId: 'evidence_v1' },
      answers: { v1: 'message_v1' },
    },
  };
  const permit = { observationRequestId: 'request-electron-open-0001' };
  const receipt = {
    contract: 'exact-file-open-receipt-v1',
    opened: true,
    requestedPath: '',
    openedPath: '',
    contentSha256: 'a'.repeat(64),
    sizeBytes: 128,
    modifiedAtMs: 1_000,
    integrityStable: true,
    authorityReceiptId: 'authority_receipt_v1',
    authorityGeneratedAt: '2042-01-01T00:00:00.000Z',
    purpose: 'original_open',
    clientId: 'client_isolated_0001',
    documentId: 'doc_v1',
    answerMessageId: null,
    citationId: null,
    evidenceId: null,
    knowledgeDocumentId: 'knowledge_v1',
    v2DocumentId: 'v2_v1',
    versionNumber: 1,
    expectedContentSha256: 'a'.repeat(64),
    labObservationRequestId: 'request-electron-open-0001',
    labActionResponseSha256: 'b'.repeat(64),
    labActionMethod: 'GET',
    labActionCanonicalPath: '/api/v1/clients/client_isolated_0001/documents/doc_v1/authorized-content',
    labActionStatus: 200,
  };
  assert.deepEqual(validateElectronOpenReceiptForTest(plan, permit, receipt), {
    method: 'GET',
    url: 'http://127.0.0.1:49152/api/v1/clients/client_isolated_0001/documents/doc_v1/authorized-content',
    status: 200,
    requestId: 'request-electron-open-0001',
    responseBodyRaw: null,
    responseSha256: 'b'.repeat(64),
  });
  assert.equal(canonicalBusinessRequestForTest(plan, {
    method: 'GET',
    url: 'http://127.0.0.1:49152/api/v1/clients/client_isolated_0001/documents/doc_v1/authorized-content?purpose=original_open',
  }), true);
  assert.equal(canonicalBusinessRequestForTest(plan, {
    method: 'GET',
    url: 'http://127.0.0.1:49152/api/v1/clients/client_isolated_0001/documents/doc_v1/authority-receipt',
  }), false);
  for (const mutate of [
    (next) => { next.requestedPath = '/tmp/leaked.docx'; },
    (next) => { next.labObservationRequestId = 'request-attacker'; },
    (next) => { next.labActionMethod = 'POST'; },
    (next) => { next.labActionCanonicalPath = '/api/v1/clients/other/documents/doc_v1/authorized-content'; },
    (next) => { next.labActionStatus = 500; },
    (next) => { next.documentId = 'doc_attacker'; },
    (next) => { next.unexpected = true; },
  ]) {
    const forged = structuredClone(receipt);
    mutate(forged);
    assert.throws(() => validateElectronOpenReceiptForTest(plan, permit, forged));
  }
});

test('Electron 引用观察：回答、引用和证据身份缺一即失败关闭', () => {
  const plan = {
    config: {
      backendBase: 'http://127.0.0.1:49152',
      fixture: { clientId: 'client_isolated_0001' },
    },
    definition: { stageId: 'DOCQA-LC-S08-OPEN-V1-CITATION', documentRole: 'V1' },
    knownAuthorityBindings: {
      v1: { documentId: 'doc_v1', evidenceId: 'evidence_v1' },
      answers: { v1: 'message_v1' },
    },
  };
  const permit = { observationRequestId: 'request-electron-citation-0001' };
  const receipt = {
    contract: 'exact-file-open-receipt-v1',
    opened: true,
    requestedPath: '',
    openedPath: '',
    contentSha256: 'a'.repeat(64),
    sizeBytes: 128,
    modifiedAtMs: 1_000,
    integrityStable: true,
    authorityReceiptId: 'authority_receipt_v1',
    authorityGeneratedAt: '2042-01-01T00:00:00.000Z',
    purpose: 'citation',
    clientId: 'client_isolated_0001',
    documentId: 'doc_v1',
    answerMessageId: 'message_v1',
    citationId: 'citation_v1',
    evidenceId: 'evidence_v1',
    knowledgeDocumentId: 'knowledge_v1',
    v2DocumentId: 'v2_v1',
    versionNumber: 1,
    expectedContentSha256: 'a'.repeat(64),
    labObservationRequestId: 'request-electron-citation-0001',
    labActionResponseSha256: 'b'.repeat(64),
    labActionMethod: 'GET',
    labActionCanonicalPath: '/api/v1/clients/client_isolated_0001/documents/doc_v1/authorized-content',
    labActionStatus: 200,
  };
  assert.equal(validateElectronOpenReceiptForTest(plan, permit, receipt).responseBodyRaw, null);
  for (const field of ['answerMessageId', 'citationId', 'evidenceId', 'knowledgeDocumentId', 'v2DocumentId']) {
    const forged = structuredClone(receipt);
    forged[field] = null;
    assert.throws(() => validateElectronOpenReceiptForTest(plan, permit, forged));
  }
});
