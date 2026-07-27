#!/usr/bin/env node

import { createHash, randomBytes } from 'node:crypto';
import { execFileSync, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { LAB_BUILD_IDENTITY_FILENAME } from './lab-build-identity.mjs';
import { validateRun004DatabaseFixtureBundle } from './lab-database-template.mjs';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const projectRoot = path.resolve(scriptDir, '..');
const SCOPE_ID = 'cycle004-run004-frontend-golden-chain';
const CHAIN_ID = 'CHAIN-P0-DOC-QA-001';
const HEX64 = /^[a-f0-9]{64}$/;

export class Run004RuntimeEvidenceError extends Error {
  constructor(code, message) {
    super(message);
    this.name = 'Run004RuntimeEvidenceError';
    this.code = code;
  }
}

const fail = (code, message) => {
  throw new Run004RuntimeEvidenceError(code, message);
};
const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');
const canonicalJson = (value) => `${JSON.stringify(value, null, 2)}\n`;

function regularFile(target, label, { readonly = false } = {}) {
  let stat;
  try { stat = fs.lstatSync(target); } catch { fail('MISSING_FILE', `${label}不存在`); }
  if (!stat.isFile() || stat.isSymbolicLink()) fail('UNSAFE_FILE', `${label}必须是普通文件且不得为软链接`);
  if (readonly && (stat.mode & 0o222) !== 0) fail('MUTABLE_FILE', `${label}必须只读`);
  return stat;
}

function readHashBoundJson(target, expectedSha256, label) {
  if (!path.isAbsolute(target) || !HEX64.test(expectedSha256 || '')) fail('INVALID_IDENTITY', `${label}路径或摘要无效`);
  regularFile(target, label);
  const raw = fs.readFileSync(target);
  if (sha256(raw) !== expectedSha256) fail('IDENTITY_DRIFT', `${label}摘要漂移`);
  try { return { raw, payload: JSON.parse(raw), sha256: expectedSha256 }; } catch { fail('INVALID_JSON', `${label}不是有效 JSON`); }
}

function writeImmutableJson(target, payload) {
  const raw = Buffer.from(canonicalJson(payload), 'utf8');
  const descriptor = fs.openSync(target, 'wx', 0o400);
  try {
    fs.writeFileSync(descriptor, raw);
    fs.fsyncSync(descriptor);
  } finally {
    fs.closeSync(descriptor);
  }
  fs.chmodSync(target, 0o444);
  return { path: fs.realpathSync(target), sha256: sha256(raw), raw };
}

function runtimeNamespace(binding) {
  const runtimeToken = String(binding.runtimeRunId || '').toLowerCase().replace(/[^a-z0-9]+/gu, '_').replace(/^_+|_+$/gu, '').slice(0, 8);
  if (!runtimeToken) fail('INVALID_BINDING', 'runtimeRunId 无法派生合成命名空间');
  return `${binding.runNamespace}_${runtimeToken}`;
}

function validateStartupReceipt(receipt, binding, databasePath) {
  const failures = [];
  if (receipt?.kind !== 'yiyu.run004-database-startup-schema-receipt.v1') failures.push('kind');
  if (receipt?.schemaVersion !== 1) failures.push('schemaVersion');
  if (receipt?.experimentId !== 'cycle004-run004') failures.push('experimentId');
  if (receipt?.runNamespace !== 'cycle004_run004') failures.push('runNamespace');
  if (receipt?.runtimeRunId !== binding.runtimeRunId) failures.push('runtimeRunId');
  if (receipt?.runtimeBindingSha256 !== binding.sha256) failures.push('runtimeBindingSha256');
  let receiptDatabasePath = '';
  try { receiptDatabasePath = fs.realpathSync(receipt?.databasePath || ''); } catch { /* recorded below */ }
  if (receiptDatabasePath !== fs.realpathSync(databasePath)) failures.push('databasePath');
  if (!receipt?.templateSchemaDigest || receipt.templateSchemaDigest !== receipt.runtimeSchemaDigest) failures.push('schemaDigest');
  if (receipt?.runtimeOpenedVerifyOnly !== true) failures.push('runtimeOpenedVerifyOnly');
  if (receipt?.migrationBackupCreated !== false) failures.push('migrationBackupCreated');
  if (receipt?.quickCheck?.length !== 1 || receipt.quickCheck[0] !== 'ok') failures.push('quickCheck');
  const authorizer = receipt?.schemaAuthorizer;
  if (
    authorizer?.schemaSealed !== true
    || authorizer?.schemaMutationActionsSeen !== 0
    || authorizer?.schemaMutationActionsAllowed !== 0
    || authorizer?.schemaMutationActionsDenied !== 0
  ) failures.push('schemaAuthorizer');
  if (failures.length) {
    fail('STARTUP_SCHEMA_PROOF_FAILED', `后端启动零 Schema 写入回执没有闭合：${failures.join(',')}`);
  }
}

function processRows() {
  const raw = execFileSync('/bin/ps', ['-axo', 'pid=,ppid=,command='], { encoding: 'utf8' });
  return raw.split(/\r?\n/u).map((line) => {
    const match = line.match(/^\s*(\d+)\s+(\d+)\s+(.*)$/u);
    return match ? { pid: Number(match[1]), ppid: Number(match[2]), command: match[3] } : null;
  }).filter(Boolean);
}

export function discoverRun004ProcessFacts(electronWrapperPid, backendPort) {
  const rows = processRows();
  const descendants = new Set([electronWrapperPid]);
  let changed = true;
  while (changed) {
    changed = false;
    for (const row of rows) {
      if (descendants.has(row.ppid) && !descendants.has(row.pid)) {
        descendants.add(row.pid);
        changed = true;
      }
    }
  }
  const electron = rows.find((row) => (
    row.ppid === electronWrapperPid
    && /Electron\.app\/Contents\/MacOS\/Electron/u.test(row.command)
  ));
  const backend = rows.find((row) => (
    descendants.has(row.pid)
    && row.command.includes('-m uvicorn app.main:app')
    && row.command.includes(`--port ${backendPort}`)
  ));
  if (!electron || !backend) fail('PROCESS_IDENTITY_MISSING', '无法从受监督进程树识别 Electron 主进程或候选后端');
  return { electronPid: electron.pid, backendPid: backend.pid };
}

function databaseQueryOnlyProbe(databasePath, pythonPath = path.join(projectRoot, 'backend', '.venv', 'bin', 'python')) {
  const code = [
    'import json,sqlite3,sys',
    'from pathlib import Path',
    'p=Path(sys.argv[1]).resolve(strict=True)',
    'c=sqlite3.connect(p.as_uri()+"?mode=ro",uri=True)',
    'c.execute("PRAGMA query_only=ON")',
    'q=[str(r[0]) for r in c.execute("PRAGMA quick_check").fetchall()]',
    'blocked=False',
    'try:',
    ' c.execute("CREATE TABLE forbidden_probe(id TEXT)")',
    'except sqlite3.DatabaseError:',
    ' blocked=True',
    'c.close()',
    'print(json.dumps({"quickCheck":q,"queryOnlyProbe":blocked},sort_keys=True))',
  ].join('\n');
  const result = spawnSync(pythonPath, ['-c', code, databasePath], {
    encoding: 'utf8',
    env: { ...process.env, YIYU_LAB_MODE: '0', PYTHONDONTWRITEBYTECODE: '1' },
  });
  if (result.status !== 0) fail('DATABASE_PROBE_FAILED', `数据库只读探针失败：${(result.stderr || result.stdout).trim()}`);
  let probe;
  try { probe = JSON.parse(result.stdout); } catch { fail('DATABASE_PROBE_FAILED', '数据库只读探针输出无效'); }
  if (JSON.stringify(probe.quickCheck) !== JSON.stringify(['ok']) || probe.queryOnlyProbe !== true) {
    fail('DATABASE_PROBE_FAILED', '数据库只读探针没有证明 quick_check 与写入阻断');
  }
  return probe;
}

async function fetchJson(url, label) {
  const response = await fetch(url, {
    cache: 'no-store',
    headers: { Accept: 'application/json' },
    signal: AbortSignal.timeout(5_000),
  });
  const raw = await response.text();
  if (!response.ok) fail('RUNTIME_PREFLIGHT_FAILED', `${label}失败 status=${response.status} body=${raw.slice(0, 400)}`);
  try { return JSON.parse(raw); } catch { fail('RUNTIME_PREFLIGHT_FAILED', `${label}不是 JSON`); }
}

export async function observeLiveRun004Runtime({
  loadedPermit,
  electronWrapperPid,
}) {
  const permit = loadedPermit.permit;
  const backendBase = `http://127.0.0.1:${permit.backendPort}`;
  const cdpBase = `http://127.0.0.1:${permit.cloudBackendPort}`;
  const startupReceipt = await fetchJson(
    `${backendBase}/api/v1/lab/database-startup-schema-receipt`,
    '数据库启动零 Schema 写入回执',
  );
  const targets = await fetchJson(`${cdpBase}/json/list`, 'CDP target 清单');
  if (!Array.isArray(targets)) fail('CDP_TARGET_MISSING', 'CDP target 清单不是数组');
  const frontendBase = `http://127.0.0.1:${permit.rendererPort}`;
  const target = targets.find((item) => (
    item?.type === 'page'
    && typeof item.id === 'string'
    && typeof item.webSocketDebuggerUrl === 'string'
    && String(item.url || '').startsWith(frontendBase)
  ));
  if (!target) fail('CDP_TARGET_MISSING', 'CDP 没有绑定隔离前台的 page target');
  const processFacts = discoverRun004ProcessFacts(electronWrapperPid, permit.backendPort);
  return {
    ...processFacts,
    cdpTargetId: target.id,
    startupReceipt,
  };
}

export function writeRun004RuntimeEvidence({
  loadedPermit,
  runtimeFacts,
  buildIdentityPath = path.join(projectRoot, 'build', LAB_BUILD_IDENTITY_FILENAME),
  pythonPath,
}) {
  const { permit, permitPath, permitSha256 } = loadedPermit;
  if (
    permit.experimentId !== 'cycle004-run004'
    || permit.runNamespace !== 'cycle004_run004'
    || permit.allowedChain !== CHAIN_ID
    || permit.remoteWritesEnabled !== false
    || permit.externalModelsEnabled !== false
  ) {
    fail('INVALID_PERMIT', '运行证据只能绑定获签 run004 纯合成链');
  }
  const evidenceDir = fs.realpathSync(permit.evidenceDir);
  const workbenchDataDir = fs.realpathSync(permit.workbenchDataDir);
  const databasePath = path.join(workbenchDataDir, 'app.db');
  const bundle = validateRun004DatabaseFixtureBundle(
    permit.syntheticFixtureRoot,
    permit.syntheticFixtureManifestPath,
  );
  if (bundle.manifestSha256 !== permit.syntheticFixtureManifestSha256) fail('FIXTURE_DRIFT', '运行夹具没有绑定许可');
  const bindingPath = path.join(workbenchDataDir, '.yiyu-lab-authority-binding.json');
  const bindingRaw = fs.readFileSync(bindingPath);
  const bindingSha256 = sha256(bindingRaw);
  const bindingPayload = JSON.parse(bindingRaw);
  const binding = { ...bindingPayload, sha256: bindingSha256 };
  if (
    bindingPayload.authorizationPermitSha256 !== permitSha256
    || bindingPayload.buildReceiptDigest !== permit.buildReceiptDigest
    || bindingPayload.programManifestSha256 !== permit.programManifestSha256
  ) {
    fail('BINDING_DRIFT', '运行绑定没有闭合许可、构建和程序清单');
  }
  validateStartupReceipt(runtimeFacts.startupReceipt, binding, databasePath);
  const namespace = runtimeNamespace(bindingPayload);
  const fixtureManifest = JSON.parse(fs.readFileSync(bundle.manifestPath, 'utf8'));
  const documentEntries = fixtureManifest.files.slice(0, 2);
  const scopePayload = {
    schemaVersion: 1,
    kind: 'yiyu.cycle004-run004-frontend-scope.v2',
    authorizationState: 'AUTHORIZED',
    approval: { livePreflightPassed: true },
    runId: 'cycle004-run004',
    scopeId: SCOPE_ID,
    nonce: permit.nonce,
    permitSha256,
    allowedEvidenceTier: 'T1_SYNTHETIC_DISPOSABLE_ONLY',
    chainId: CHAIN_ID,
    ports: {
      frontend: permit.rendererPort,
      backend: permit.backendPort,
      cdp: permit.cloudBackendPort,
    },
    paths: { workbenchDataDir, evidenceDir, databasePath },
    fixture: {
      synthetic: true,
      clientId: `client_${namespace}_fixture`,
      sandboxId: `sbx_${namespace}_workbench`,
      documents: {
        v1: { fileName: path.basename(documentEntries[0].relativePath), contentSha256: documentEntries[0].sha256 },
        v2: { fileName: path.basename(documentEntries[1].relativePath), contentSha256: documentEntries[1].sha256 },
      },
    },
  };
  const scope = writeImmutableJson(path.join(evidenceDir, 'run004-frontend-scope.json'), scopePayload);

  const buildRaw = fs.readFileSync(buildIdentityPath);
  const buildPayload = JSON.parse(buildRaw);
  if (buildPayload.receiptDigest !== permit.buildReceiptDigest) fail('BUILD_DRIFT', '构建身份内部摘要与许可不一致');
  const buildSha256 = sha256(buildRaw);
  const databaseProbe = databaseQueryOnlyProbe(databasePath, pythonPath);
  const databaseStat = regularFile(databasePath, '候选数据库');
  const databaseIdentity = writeImmutableJson(
    path.join(evidenceDir, 'run004-database-identity.json'),
    {
      schemaVersion: 1,
      kind: 'yiyu.run004-database-identity.v1',
      runId: 'cycle004-run004',
      scopeId: SCOPE_ID,
      permitSha256,
      runtimeBindingSha256: bindingSha256,
      databasePath,
      databaseSha256: sha256(fs.readFileSync(databasePath)),
      size: databaseStat.size,
      device: databaseStat.dev,
      inode: databaseStat.ino,
      quickCheck: databaseProbe.quickCheck[0],
      queryOnlyProbe: databaseProbe.queryOnlyProbe,
    },
  );
  const runtimeIdentity = writeImmutableJson(
    path.join(evidenceDir, 'run004-browser-runtime-identity.json'),
    {
      schemaVersion: 1,
      kind: 'yiyu.run004-browser-runtime-identity.v1',
      runId: 'cycle004-run004',
      scopeId: SCOPE_ID,
      permitSha256,
      scopeManifestSha256: scope.sha256,
      runtimeBindingPath: bindingPath,
      runtimeBindingSha256: bindingSha256,
      sourceManifestSha256: permit.programManifestSha256,
      buildReceiptDigest: permit.buildReceiptDigest,
      frontendBase: `http://127.0.0.1:${permit.rendererPort}`,
      backendBase: `http://127.0.0.1:${permit.backendPort}`,
      cdpBase: `http://127.0.0.1:${permit.cloudBackendPort}`,
      workbenchDataDir,
      evidenceDir,
      databasePath,
      electronPid: runtimeFacts.electronPid,
      backendPid: runtimeFacts.backendPid,
      cdpTargetId: runtimeFacts.cdpTargetId,
    },
  );
  const liveAdapterPath = path.join(projectRoot, 'evidence', 'tools', 'cycle004_run004_live_stage_adapter.mjs');
  const liveAdapterSha256 = sha256(fs.readFileSync(liveAdapterPath));
  return Object.freeze({
    scope,
    runtimeIdentity,
    databaseIdentity,
    driverEnv: Object.freeze({
      YIYU_E2E_PERMIT_PATH: permitPath,
      YIYU_E2E_PERMIT_SHA256: permitSha256,
      YIYU_E2E_SCOPE_MANIFEST: scope.path,
      YIYU_E2E_SCOPE_MANIFEST_SHA256: scope.sha256,
      YIYU_E2E_RUN_ID: 'cycle004-run004',
      YIYU_E2E_SCOPE_ID: SCOPE_ID,
      YIYU_E2E_NONCE: permit.nonce,
      YIYU_E2E_EVIDENCE_DIR: evidenceDir,
      YIYU_E2E_DATABASE_PATH: databasePath,
      YIYU_FRONTEND_BASE: `http://127.0.0.1:${permit.rendererPort}`,
      YIYU_BACKEND_BASE: `http://127.0.0.1:${permit.backendPort}`,
      YIYU_CDP_BASE: `http://127.0.0.1:${permit.cloudBackendPort}`,
      YIYU_E2E_SOURCE_IDENTITY_PATH: permit.programManifestPath,
      YIYU_E2E_SOURCE_IDENTITY_SHA256: permit.programManifestSha256,
      YIYU_E2E_BUILD_IDENTITY_PATH: fs.realpathSync(buildIdentityPath),
      YIYU_E2E_BUILD_IDENTITY_SHA256: buildSha256,
      YIYU_E2E_RUNTIME_IDENTITY_PATH: runtimeIdentity.path,
      YIYU_E2E_RUNTIME_IDENTITY_SHA256: runtimeIdentity.sha256,
      YIYU_E2E_DATABASE_IDENTITY_PATH: databaseIdentity.path,
      YIYU_E2E_DATABASE_IDENTITY_SHA256: databaseIdentity.sha256,
      YIYU_E2E_STAGE_ADAPTER_PATH: liveAdapterPath,
      YIYU_E2E_STAGE_ADAPTER_SHA256: liveAdapterSha256,
    }),
  });
}

export async function waitForRun004RuntimeEvidence({
  loadedPermit,
  electronWrapperPid,
  timeoutMs = 90_000,
}) {
  const startedAt = Date.now();
  let lastError = null;
  while (Date.now() - startedAt < timeoutMs) {
    try {
      const facts = await observeLiveRun004Runtime({ loadedPermit, electronWrapperPid });
      return writeRun004RuntimeEvidence({ loadedPermit, runtimeFacts: facts });
    } catch (error) {
      lastError = error;
      await new Promise((resolve) => setTimeout(resolve, 300));
    }
  }
  throw lastError || new Run004RuntimeEvidenceError('RUNTIME_TIMEOUT', '等待 run004 runtime 超时');
}
