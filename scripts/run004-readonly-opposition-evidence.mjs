#!/usr/bin/env node

import { spawnSync } from 'node:child_process';
import { createHash, randomBytes } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const projectRoot = path.resolve(scriptDir, '..');
const snapshotTool = path.join(
  projectRoot,
  'evidence',
  'tools',
  'cycle004_run004_database_snapshot.py',
);
const pythonPath = '/usr/bin/python3';
const HEX64 = /^[a-f0-9]{64}$/;
const AUTHORITY_TABLES = Object.freeze([
  'answer_citations',
  'answer_runs',
  'chat_messages',
  'chat_threads',
  'document_catalog_index',
  'document_chunks',
  'document_materialization_receipts',
  'document_recycle_bin',
  'documents',
  'knowledge_document_versions',
  'knowledge_documents',
  'source_registry',
  'v2_chunks',
  'v2_documents',
  'v2_sections',
  'vector_projection_receipts',
  'vector_projection_scopes',
]);

export class Run004ReadonlyOppositionError extends Error {
  constructor(code, message) {
    super(message);
    this.name = 'Run004ReadonlyOppositionError';
    this.code = code;
  }
}

const fail = (code, message) => {
  throw new Run004ReadonlyOppositionError(code, message);
};
const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');
const canonicalJson = (value) => `${JSON.stringify(value, null, 2)}\n`;

function writeImmutable(target, raw) {
  const bytes = Buffer.isBuffer(raw) ? raw : Buffer.from(raw);
  const descriptor = fs.openSync(target, 'wx', 0o400);
  try {
    fs.writeFileSync(descriptor, bytes);
    fs.fsyncSync(descriptor);
  } finally {
    fs.closeSync(descriptor);
  }
  fs.chmodSync(target, 0o444);
  return { path: fs.realpathSync(target), sha256: sha256(bytes), size: bytes.length };
}

function databaseSnapshot({
  databasePath,
  stageId,
  phase,
  requestId,
  clientId,
  sandboxId,
  runId,
  scopeId,
}) {
  const result = spawnSync(pythonPath, [
    snapshotTool,
    '--database', databasePath,
    '--stage-id', stageId,
    '--phase', phase,
    '--request-id', requestId,
    '--client-id', clientId,
    '--sandbox-id', sandboxId,
    '--run-id', runId,
    '--scope-id', scopeId,
  ], {
    encoding: 'utf8',
    maxBuffer: 32 * 1024 * 1024,
    timeout: 20_000,
  });
  if (result.error || result.status !== 0 || result.signal) {
    fail(
      'DATABASE_SNAPSHOT_FAILED',
      result.error?.message || result.stderr?.trim()
        || `status=${result.status},signal=${result.signal}`,
    );
  }
  try {
    return JSON.parse(result.stdout);
  } catch {
    fail('DATABASE_SNAPSHOT_FAILED', '反对验证数据库快照不是有效JSON');
  }
}

function authorityStateDigest(snapshot) {
  const payload = Object.fromEntries(AUTHORITY_TABLES.map((table) => {
    const receipt = snapshot.tables?.[table];
    if (!receipt || !Number.isInteger(receipt.count)
      || !HEX64.test(receipt.logicalDigest || '')) {
      fail('DATABASE_SNAPSHOT_FAILED', `反对验证数据库快照缺少权威表 ${table}`);
    }
    return [table, { count: receipt.count, logicalDigest: receipt.logicalDigest }];
  }));
  return sha256(Buffer.from(canonicalJson(payload), 'utf8'));
}

class CdpClient {
  constructor(socket) {
    this.socket = socket;
    this.nextId = 1;
    this.pending = new Map();
    socket.addEventListener('message', (event) => {
      const payload = JSON.parse(String(event.data));
      if (!payload.id || !this.pending.has(payload.id)) return;
      const pending = this.pending.get(payload.id);
      this.pending.delete(payload.id);
      if (payload.error) pending.reject(new Error(payload.error.message || 'CDP error'));
      else pending.resolve(payload.result || {});
    });
  }

  send(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }

  async evaluate(expression) {
    const result = await this.send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (result.exceptionDetails) {
      fail('CDP_EVALUATION_FAILED', result.exceptionDetails.text || '页面执行失败');
    }
    return result.result?.value;
  }

  close() {
    this.socket.close();
  }
}

async function connectCdp(cdpBase, frontendBase, expectedTargetId) {
  const response = await fetch(`${cdpBase}/json/list`, {
    cache: 'no-store',
    signal: AbortSignal.timeout(5_000),
  });
  if (!response.ok) fail('CDP_FAILED', `CDP target清单 status=${response.status}`);
  const targets = await response.json();
  const target = Array.isArray(targets) ? targets.find((item) => (
    item?.id === expectedTargetId
    && item?.type === 'page'
    && typeof item.url === 'string'
    && item.url.startsWith(frontendBase)
    && typeof item.webSocketDebuggerUrl === 'string'
  )) : null;
  if (!target) fail('CDP_FAILED', '反对验证没有命中同一个Electron前台target');
  const socket = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('CDP WebSocket连接超时')), 5_000);
    socket.addEventListener('open', () => {
      clearTimeout(timer);
      resolve();
    }, { once: true });
    socket.addEventListener('error', (error) => {
      clearTimeout(timer);
      reject(error);
    }, { once: true });
  });
  const client = new CdpClient(socket);
  await Promise.all([client.send('Runtime.enable'), client.send('Page.enable')]);
  return client;
}

function validatePassedInputs(ledger, restartEvidence) {
  if (
    ledger?.status !== 'PASS'
    || !Array.isArray(ledger.stages)
    || ledger.stages.length !== 26
    || ledger.stages.some((stage) => stage?.status !== 'PASS')
  ) {
    fail('LEDGER_NOT_PASS', '只允许在同一次26阶段账本全PASS后执行真实反对验证');
  }
  if (
    restartEvidence?.receipt?.authorityStatePreserved !== true
    || restartEvidence.receipt.watchdogRecovered !== true
    || restartEvidence.receipt.pidChanged !== true
  ) {
    fail('RESTART_NOT_PASS', '真实后端重启复验未通过，禁止继续反对验证');
  }
  const v1 = ledger.authorityBindings?.v1;
  const v2 = ledger.authorityBindings?.v2;
  const clientId = ledger.runtime?.clientId;
  const sandboxId = ledger.runtime?.sandboxId;
  if (
    !clientId
    || !sandboxId
    || !v1?.documentId
    || !v2?.documentId
    || v1.documentId === v2.documentId
  ) {
    fail('LEDGER_IDENTITY_MISSING', '反对验证缺少V1/V2动态稳定编号');
  }
  return { clientId, sandboxId, v1, v2 };
}

export function validateReadonlyOppositionResponsesForTest(cases) {
  const expected = new Map([
    ['current-v2-control', new Set([200])],
    ['superseded-v1-denied', new Set([404, 409])],
    ['cross-client-denied', new Set([404])],
    ['foreign-document-denied', new Set([404])],
    ['duplicate-v2-import-without-new-permit-denied', new Set([423])],
    ['locked-task-write-denied', new Set([423])],
    ['external-model-probe-denied', new Set([423])],
    ['forged-observation-permit-denied', new Set([409, 423])],
  ]);
  if (!Array.isArray(cases) || cases.length !== expected.size) {
    fail('OPPOSITION_CASES_INCOMPLETE', '真实反对验证用例数量不完整');
  }
  const seen = new Set();
  for (const item of cases) {
    if (!item || typeof item.name !== 'string' || seen.has(item.name)
      || !expected.has(item.name)) {
      fail('OPPOSITION_CASE_INVALID', '真实反对验证出现未知或重复用例');
    }
    seen.add(item.name);
    if (!expected.get(item.name).has(item.status)) {
      fail(
        'OPPOSITION_UNEXPECTED_STATUS',
        `${item.name} 返回 ${item.status}，未按权威边界失败关闭`,
      );
    }
    if (!HEX64.test(item.bodySha256 || '')
      || !Number.isInteger(item.bodyBytes)
      || item.bodyBytes <= 0
      || item.bodyBytes > 64 * 1024) {
      fail('OPPOSITION_RESPONSE_INVALID', `${item.name} 缺少有界原始响应证据`);
    }
  }
  return true;
}

export async function executeRun004ReadonlyOppositionProbe({
  loadedPermit,
  runtimeEvidence,
  ledger,
  restartEvidence,
}) {
  const { permit, permitSha256 } = loadedPermit;
  const { clientId, sandboxId, v1, v2 } = validatePassedInputs(
    ledger,
    restartEvidence,
  );
  const runtimeIdentity = JSON.parse(
    fs.readFileSync(runtimeEvidence.runtimeIdentity.path, 'utf8'),
  );
  const databasePath = path.join(fs.realpathSync(permit.workbenchDataDir), 'app.db');
  const evidenceDir = fs.realpathSync(permit.evidenceDir);
  const probeId = `readonly-opposition-${randomBytes(12).toString('hex')}`;
  const before = databaseSnapshot({
    databasePath,
    stageId: 'DOCQA-LC-S26-OPEN-V2-ORIGINAL',
    phase: 'before',
    requestId: probeId,
    clientId,
    sandboxId,
    runId: 'cycle004-run004',
    scopeId: runtimeIdentity.scopeId,
  });
  const beforeReceipt = writeImmutable(
    path.join(evidenceDir, 'run004-readonly-opposition-database-before.json'),
    canonicalJson(before),
  );
  const authorityDigestBefore = authorityStateDigest(before);

  const backendBase = `http://127.0.0.1:${permit.backendPort}`;
  const frontendBase = `http://127.0.0.1:${permit.rendererPort}`;
  const cdpBase = `http://127.0.0.1:${permit.cloudBackendPort}`;
  const foreignClientId = `client_${runtimeIdentity.scopeId}_foreign`;
  const foreignDocumentId = `doc_${runtimeIdentity.scopeId}_foreign`;
  const forgedPermit = `forged-${'x'.repeat(36)}`;
  const cases = [
    {
      name: 'current-v2-control',
      url: `${backendBase}/api/v1/clients/${encodeURIComponent(clientId)}/documents/${encodeURIComponent(v2.documentId)}/authority-receipt?purpose=original_open&representation=original_bytes&expectedVersionNumber=2`,
      method: 'GET',
    },
    {
      name: 'superseded-v1-denied',
      url: `${backendBase}/api/v1/clients/${encodeURIComponent(clientId)}/documents/${encodeURIComponent(v1.documentId)}/authority-receipt?purpose=original_open&representation=original_bytes&expectedVersionNumber=1`,
      method: 'GET',
    },
    {
      name: 'cross-client-denied',
      url: `${backendBase}/api/v1/clients/${encodeURIComponent(foreignClientId)}/documents/${encodeURIComponent(v2.documentId)}/authority-receipt?purpose=original_open&representation=original_bytes&expectedVersionNumber=2`,
      method: 'GET',
    },
    {
      name: 'foreign-document-denied',
      url: `${backendBase}/api/v1/clients/${encodeURIComponent(clientId)}/documents/${encodeURIComponent(foreignDocumentId)}/authority-receipt?purpose=original_open&representation=original_bytes&expectedVersionNumber=2`,
      method: 'GET',
    },
    {
      name: 'duplicate-v2-import-without-new-permit-denied',
      url: `${backendBase}/api/v1/imports`,
      method: 'POST',
      body: {
        clientId,
        mode: 'file',
        paths: [path.join(permit.syntheticFixtureRoot, 'v2', '同名验证资料.txt')],
        allowLegacy: false,
      },
    },
    {
      name: 'locked-task-write-denied',
      url: `${backendBase}/api/v1/tasks`,
      method: 'POST',
      body: {},
    },
    {
      name: 'external-model-probe-denied',
      url: `${backendBase}/api/v1/runtime/llm-provider-probe`,
      method: 'POST',
      body: {},
    },
    {
      name: 'forged-observation-permit-denied',
      url: `${backendBase}/api/v1/lab/docqa-stage-authority/DOCQA-LC-S01-OPEN-CLIENT?observationPermit=${encodeURIComponent(forgedPermit)}`,
      method: 'GET',
    },
  ];

  const cdp = await connectCdp(cdpBase, frontendBase, runtimeIdentity.cdpTargetId);
  let responses;
  let uiIsolation;
  let screenshot;
  try {
    responses = await cdp.evaluate(`Promise.all(${JSON.stringify(cases)}.map(async item=>{const options={method:item.method,cache:"no-store",headers:{accept:"application/json"}};if(item.body!==undefined){options.headers["content-type"]="application/json";options.body=JSON.stringify(item.body);}const response=await fetch(item.url,options);const body=await response.text();return{name:item.name,status:response.status,body,contentType:response.headers.get("content-type")||"",requestId:response.headers.get("x-yiyu-lab-api-request-id")||""};}))`);
    uiIsolation = await cdp.evaluate(`(()=>{const ids=${JSON.stringify([
      `workspace-client-row-${foreignClientId}`,
      `workspace-document-card-${foreignDocumentId}`,
      `workspace-document-card-${v2.documentId}`,
    ])};return{url:location.href,readyState:document.readyState,selectors:ids.map(testId=>({testId,count:document.querySelectorAll('[data-testid="'+CSS.escape(testId)+'"]').length,visible:[...document.querySelectorAll('[data-testid="'+CSS.escape(testId)+'"]')].some(node=>{const style=getComputedStyle(node);const rect=node.getBoundingClientRect();return style.display!=="none"&&style.visibility!=="hidden"&&rect.width>0&&rect.height>0;})}))};})()`);
    const captured = await cdp.send('Page.captureScreenshot', {
      format: 'png',
      fromSurface: true,
    });
    screenshot = Buffer.from(captured.data || '', 'base64');
  } finally {
    cdp.close();
  }
  if (!Array.isArray(responses) || screenshot.length < 45
    || screenshot.subarray(0, 8).toString('hex') !== '89504e470d0a1a0a') {
    fail('OPPOSITION_BROWSER_FAILED', '真实反对验证没有取得完整CDP响应或PNG截图');
  }
  const normalized = responses.map((item) => {
    const raw = Buffer.from(String(item.body ?? ''), 'utf8');
    if (raw.length === 0 || raw.length > 64 * 1024) {
      fail('OPPOSITION_RESPONSE_INVALID', `${item.name} 原始响应大小无效`);
    }
    return {
      name: item.name,
      status: Number(item.status),
      contentType: String(item.contentType || ''),
      requestId: String(item.requestId || ''),
      bodySha256: sha256(raw),
      bodyBytes: raw.length,
    };
  });
  validateReadonlyOppositionResponsesForTest(normalized);
  const selectors = uiIsolation?.selectors;
  if (
    uiIsolation?.readyState !== 'complete'
    || !String(uiIsolation.url || '').startsWith(frontendBase)
    || !Array.isArray(selectors)
    || selectors.length !== 3
    || selectors[0].count !== 0
    || selectors[1].count !== 0
    || selectors[2].count > 1
  ) {
    fail('OPPOSITION_UI_ISOLATION_FAILED', '前台出现跨客户/伪造文档或重复当前文档入口');
  }

  const rawResponsesReceipt = writeImmutable(
    path.join(evidenceDir, 'run004-readonly-opposition-raw-responses.json'),
    canonicalJson(responses),
  );
  const screenshotReceipt = writeImmutable(
    path.join(evidenceDir, 'run004-readonly-opposition-ui.png'),
    screenshot,
  );
  const after = databaseSnapshot({
    databasePath,
    stageId: 'DOCQA-LC-S26-OPEN-V2-ORIGINAL',
    phase: 'after',
    requestId: probeId,
    clientId,
    sandboxId,
    runId: 'cycle004-run004',
    scopeId: runtimeIdentity.scopeId,
  });
  const afterReceipt = writeImmutable(
    path.join(evidenceDir, 'run004-readonly-opposition-database-after.json'),
    canonicalJson(after),
  );
  const authorityDigestAfter = authorityStateDigest(after);
  if (authorityDigestAfter !== authorityDigestBefore) {
    fail('OPPOSITION_DATABASE_DRIFT', '只读/拒绝型反对验证改变了权威数据库状态');
  }
  const receipt = {
    schemaVersion: 1,
    kind: 'yiyu.run004-readonly-opposition-evidence.v1',
    runId: 'cycle004-run004',
    permitSha256,
    runtimeBindingSha256: runtimeIdentity.runtimeBindingSha256,
    probeId,
    cases: normalized,
    uiIsolation,
    screenshotReceipt,
    rawResponsesReceipt,
    databaseBeforeReceipt: beforeReceipt,
    databaseAfterReceipt: afterReceipt,
    authorityStateDigestBefore: authorityDigestBefore,
    authorityStateDigestAfter: authorityDigestAfter,
    databaseUnchanged: true,
    externalModelsUsed: false,
    remoteWritesUsed: false,
    completedAt: new Date().toISOString(),
  };
  const written = writeImmutable(
    path.join(evidenceDir, 'run004-readonly-opposition-evidence.json'),
    canonicalJson(receipt),
  );
  return Object.freeze({ receipt: Object.freeze(receipt), written });
}
