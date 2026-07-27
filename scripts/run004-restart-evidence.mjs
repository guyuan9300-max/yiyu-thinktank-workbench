#!/usr/bin/env node

import { spawnSync } from 'node:child_process';
import { createHash, randomBytes } from 'node:crypto';
import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { discoverRun004ProcessFacts } from './run004-runtime-evidence.mjs';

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

export class Run004RestartEvidenceError extends Error {
  constructor(code, message) {
    super(message);
    this.name = 'Run004RestartEvidenceError';
    this.code = code;
  }
}

const fail = (code, message) => {
  throw new Run004RestartEvidenceError(code, message);
};
const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');
const canonicalJson = (value) => `${JSON.stringify(value, null, 2)}\n`;
const pause = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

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

async function waitFor(predicate, label, timeoutMs) {
  const startedAt = Date.now();
  let lastError = null;
  while (Date.now() - startedAt < timeoutMs) {
    try {
      const value = await predicate();
      if (value) return value;
    } catch (error) {
      lastError = error;
    }
    await pause(150);
  }
  fail('RESTART_TIMEOUT', `${label}超时${lastError ? `：${lastError.message || lastError}` : ''}`);
}

function canConnect(port) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host: '127.0.0.1', port });
    const finish = (value) => {
      socket.destroy();
      resolve(value);
    };
    socket.setTimeout(250);
    socket.once('connect', () => finish(true));
    socket.once('timeout', () => finish(false));
    socket.once('error', () => finish(false));
  });
}

function pidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error?.code === 'EPERM';
  }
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
      result.error?.message || result.stderr?.trim() || `status=${result.status},signal=${result.signal}`,
    );
  }
  try {
    return JSON.parse(result.stdout);
  } catch {
    fail('DATABASE_SNAPSHOT_FAILED', '重启数据库快照不是有效JSON');
  }
}

function authorityStateDigest(snapshot) {
  const payload = Object.fromEntries(AUTHORITY_TABLES.map((table) => {
    const receipt = snapshot.tables?.[table];
    if (!receipt || !Number.isInteger(receipt.count) || !HEX64.test(receipt.logicalDigest || '')) {
      fail('DATABASE_SNAPSHOT_FAILED', `重启数据库快照缺少权威表 ${table}`);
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
      const { resolve, reject } = this.pending.get(payload.id);
      this.pending.delete(payload.id);
      if (payload.error) reject(new Error(payload.error.message || 'CDP error'));
      else resolve(payload.result || {});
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
    if (result.exceptionDetails) fail('CDP_EVALUATION_FAILED', result.exceptionDetails.text || '页面执行失败');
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
  if (!target) fail('CDP_FAILED', '重启后原Electron前台target不再存在');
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

async function fetchJson(url, label) {
  const response = await fetch(url, {
    cache: 'no-store',
    headers: { accept: 'application/json' },
    signal: AbortSignal.timeout(5_000),
  });
  const raw = await response.text();
  if (!response.ok) fail('BACKEND_RESTART_FAILED', `${label} status=${response.status} body=${raw.slice(0, 400)}`);
  try {
    return JSON.parse(raw);
  } catch {
    fail('BACKEND_RESTART_FAILED', `${label}不是JSON`);
  }
}

function validatePassedLedger(ledger) {
  if (ledger?.status !== 'PASS' || !Array.isArray(ledger.stages)
    || ledger.stages.length !== 26 || ledger.stages.some((stage) => stage?.status !== 'PASS')) {
    fail('LEDGER_NOT_PASS', '只有同一次获签运行的26阶段账本全PASS后才能执行重启探针');
  }
  const clientId = ledger.runtime?.clientId;
  const sandboxId = ledger.runtime?.sandboxId;
  const v2 = ledger.authorityBindings?.v2;
  if (!clientId || !sandboxId || !v2?.documentId || !v2?.sourceId || !v2?.evidenceId) {
    fail('LEDGER_NOT_PASS', '26阶段账本缺少重启复验所需动态权威编号');
  }
  const oldBackendPids = new Set(
    ledger.stages.map((stage) => stage?.authorityReceipt?.facts?.labServerPid),
  );
  const oldSpawnGenerationIds = new Set(
    ledger.stages.map((stage) => stage?.authorityReceipt?.facts?.labSpawnGenerationId),
  );
  if (oldBackendPids.size !== 1 || oldSpawnGenerationIds.size !== 1
    || !Number.isInteger([...oldBackendPids][0])
    || typeof [...oldSpawnGenerationIds][0] !== 'string') {
    fail('LEDGER_NOT_PASS', '26阶段并非由同一个候选后端进程和启动代际签发');
  }
  return {
    clientId,
    sandboxId,
    v2,
    oldBackendPid: [...oldBackendPids][0],
    oldSpawnGenerationId: [...oldSpawnGenerationIds][0],
  };
}

export async function executeRun004BackendRestartProbe({
  loadedPermit,
  runtimeEvidence,
  ledger,
  electronWrapperPid,
}) {
  const { permit, permitSha256 } = loadedPermit;
  const {
    clientId,
    sandboxId,
    v2,
    oldBackendPid: ledgerBackendPid,
    oldSpawnGenerationId,
  } = validatePassedLedger(ledger);
  const databasePath = path.join(fs.realpathSync(permit.workbenchDataDir), 'app.db');
  const evidenceDir = fs.realpathSync(permit.evidenceDir);
  const runtimeIdentity = JSON.parse(fs.readFileSync(runtimeEvidence.runtimeIdentity.path, 'utf8'));
  const oldBackendPid = runtimeIdentity.backendPid;
  if (!Number.isInteger(oldBackendPid) || oldBackendPid !== ledgerBackendPid || !pidAlive(oldBackendPid)) {
    fail('BACKEND_PID_INVALID', '运行身份绑定的旧后端PID已经不存在');
  }
  const injectionId = `restart-probe-${randomBytes(12).toString('hex')}`;
  const before = databaseSnapshot({
    databasePath,
    stageId: 'DOCQA-LC-S26-OPEN-V2-ORIGINAL',
    phase: 'before',
    requestId: injectionId,
    clientId,
    sandboxId,
    runId: 'cycle004-run004',
    scopeId: runtimeIdentity.scopeId,
  });
  const beforeReceipt = writeImmutable(
    path.join(evidenceDir, 'run004-restart-database-before.json'),
    canonicalJson(before),
  );
  const authorityDigestBefore = authorityStateDigest(before);
  const signalSentAt = new Date().toISOString();
  try {
    process.kill(oldBackendPid, 'SIGTERM');
  } catch (error) {
    fail('BACKEND_SIGNAL_FAILED', `无法向受监督后端发送SIGTERM：${error.message}`);
  }
  await waitFor(() => !pidAlive(oldBackendPid), '旧后端PID退出', 15_000);
  const portUnavailableObserved = await waitFor(
    async () => !(await canConnect(permit.backendPort)),
    '后端端口进入不可用窗口',
    8_000,
  );
  await waitFor(() => canConnect(permit.backendPort), 'Electron watchdog恢复后端端口', 60_000);
  const newFacts = await waitFor(() => {
    const facts = discoverRun004ProcessFacts(electronWrapperPid, permit.backendPort);
    return facts.backendPid !== oldBackendPid ? facts : null;
  }, '新的候选后端PID', 20_000);
  const startupReceipt = await fetchJson(
    `http://127.0.0.1:${permit.backendPort}/api/v1/lab/database-startup-schema-receipt`,
    '重启后零Schema写入回执',
  );
  if (
    startupReceipt.runtimeOpenedVerifyOnly !== true
    || startupReceipt.migrationBackupCreated !== false
    || startupReceipt.templateSchemaDigest !== startupReceipt.runtimeSchemaDigest
    || startupReceipt.schemaAuthorizer?.schemaMutationActionsSeen !== 0
  ) {
    fail('RESTART_SCHEMA_DRIFT', '重启后Schema只读启动证明没有闭合');
  }

  const frontendBase = `http://127.0.0.1:${permit.rendererPort}`;
  const cdpBase = `http://127.0.0.1:${permit.cloudBackendPort}`;
  const cdp = await connectCdp(cdpBase, frontendBase, runtimeIdentity.cdpTargetId);
  let browserAuthority;
  let uiState;
  let screenshot;
  try {
    await cdp.send('Page.reload', { ignoreCache: true });
    await waitFor(async () => {
      const ready = await cdp.evaluate('document.readyState');
      return ready === 'complete';
    }, '重启后Electron前台重新加载', 20_000);
    const permitResponse = await cdp.evaluate(`fetch(${JSON.stringify(
      `http://127.0.0.1:${permit.backendPort}/api/v1/lab/docqa-stage-observation-permits/next`,
    )},{method:"POST",cache:"no-store",headers:{accept:"application/json"}}).then(async r=>({status:r.status,body:await r.text()}))`);
    if (permitResponse?.status !== 200) fail('RESTART_AUTHORITY_FAILED', '重启后浏览器无法领取S01服务器许可');
    const stagePermit = JSON.parse(permitResponse.body);
    const authorityResponse = await cdp.evaluate(`fetch(${JSON.stringify(
      `http://127.0.0.1:${permit.backendPort}/api/v1/lab/docqa-stage-authority/DOCQA-LC-S01-OPEN-CLIENT`,
    )}+${JSON.stringify(`?observationPermit=${encodeURIComponent(stagePermit.observationPermit)}`)},{method:"GET",cache:"no-store",headers:{accept:"application/json"}}).then(async r=>({status:r.status,body:await r.text()}))`);
    if (authorityResponse?.status !== 200) fail('RESTART_AUTHORITY_FAILED', '重启后浏览器无法取得S01服务器权威回执');
    browserAuthority = JSON.parse(authorityResponse.body);
    if (
      browserAuthority.requestId !== stagePermit.observationRequestId
      || browserAuthority.authorityReceipt?.stageId !== 'DOCQA-LC-S01-OPEN-CLIENT'
      || browserAuthority.authorityReceipt?.serverAuthoritative !== true
      || browserAuthority.authorityReceipt?.decision !== 'ALLOW'
      || browserAuthority.authorityReceipt?.facts?.scopeResolved !== true
      || browserAuthority.authorityReceipt?.facts?.clientVisible !== true
      || browserAuthority.authorityReceipt?.facts?.labServerPid !== newFacts.backendPid
      || browserAuthority.authorityReceipt?.facts?.labSpawnGenerationId === oldSpawnGenerationId
    ) {
      fail('RESTART_AUTHORITY_FAILED', '重启后S01回执没有绑定新服务器请求和客户可见性');
    }
    uiState = await cdp.evaluate(`(()=>{const selectors=${JSON.stringify([
      `workspace-client-row-${clientId}`,
      `workspace-document-card-${v2.documentId}`,
      'workspace-stage-result-DOCQA-LC-S26-OPEN-V2-ORIGINAL',
    ])};const hits=selectors.map(testId=>({testId,count:document.querySelectorAll('[data-testid="'+CSS.escape(testId)+'"]').length}));return{readyState:document.readyState,url:location.href,bodyTextLength:(document.body?.innerText||'').trim().length,hits};})()`);
    if (
      uiState?.readyState !== 'complete'
      || !String(uiState.url || '').startsWith(frontendBase)
      || !Number.isInteger(uiState.bodyTextLength)
      || uiState.bodyTextLength < 20
      || !Array.isArray(uiState.hits)
      || !uiState.hits.some((item) => item.count === 1)
    ) {
      fail('RESTART_UI_FAILED', '后端重启后Electron前台没有恢复到含动态稳定编号的真实界面');
    }
    const captured = await cdp.send('Page.captureScreenshot', { format: 'png', fromSurface: true });
    screenshot = Buffer.from(captured.data || '', 'base64');
    if (screenshot.length < 45 || screenshot.subarray(0, 8).toString('hex') !== '89504e470d0a1a0a') {
      fail('RESTART_UI_FAILED', '重启后前台截图无效');
    }
  } finally {
    cdp.close();
  }

  const after = databaseSnapshot({
    databasePath,
    stageId: 'DOCQA-LC-S01-OPEN-CLIENT',
    phase: 'after',
    requestId: browserAuthority.requestId,
    clientId,
    sandboxId,
    runId: 'cycle004-run004',
    scopeId: runtimeIdentity.scopeId,
  });
  const afterReceipt = writeImmutable(
    path.join(evidenceDir, 'run004-restart-database-after.json'),
    canonicalJson(after),
  );
  const authorityDigestAfter = authorityStateDigest(after);
  if (authorityDigestAfter !== authorityDigestBefore) {
    fail('RESTART_AUTHORITY_DRIFT', '后端重启改变了文档生命周期、版本、块、索引、回答、引用或投影权威状态');
  }
  const screenshotReceipt = writeImmutable(
    path.join(evidenceDir, 'run004-restart-ui.png'),
    screenshot,
  );
  const browserAuthorityReceipt = writeImmutable(
    path.join(evidenceDir, 'run004-restart-browser-authority-response.json'),
    canonicalJson(browserAuthority),
  );
  const receipt = {
    schemaVersion: 1,
    kind: 'yiyu.run004-backend-restart-evidence.v1',
    runId: 'cycle004-run004',
    permitSha256,
    runtimeBindingSha256: runtimeIdentity.runtimeBindingSha256,
    injectionId,
    signal: 'SIGTERM',
    signalSentAt,
    oldBackendPid,
    oldBackendExited: true,
    portUnavailableObserved: Boolean(portUnavailableObserved),
    newBackendPid: newFacts.backendPid,
    pidChanged: newFacts.backendPid !== oldBackendPid,
    watchdogRecovered: true,
    startupSchemaReceipt: startupReceipt,
    browserAuthorityRequestId: browserAuthority.requestId,
    browserAuthorityReceiptId: browserAuthority.authorityReceipt.receiptId,
    browserAuthorityResponseReceipt: browserAuthorityReceipt,
    oldSpawnGenerationId,
    newSpawnGenerationId: browserAuthority.authorityReceipt.facts.labSpawnGenerationId,
    spawnGenerationChanged:
      browserAuthority.authorityReceipt.facts.labSpawnGenerationId !== oldSpawnGenerationId,
    uiState,
    screenshotReceipt,
    databaseBeforeReceipt: beforeReceipt,
    databaseAfterReceipt: afterReceipt,
    authorityStateDigestBefore: authorityDigestBefore,
    authorityStateDigestAfter: authorityDigestAfter,
    authorityStatePreserved: true,
    externalModelsUsed: false,
    remoteWritesUsed: false,
    completedAt: new Date().toISOString(),
  };
  const written = writeImmutable(
    path.join(evidenceDir, 'run004-backend-restart-evidence.json'),
    canonicalJson(receipt),
  );
  return Object.freeze({ receipt: Object.freeze(receipt), written });
}
