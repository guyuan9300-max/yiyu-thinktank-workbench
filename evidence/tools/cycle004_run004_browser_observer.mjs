import { spawnSync } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { inflateSync } from 'node:zlib';

import {
  requireRun004TrustedFrontendDriverConfig,
  RUN004_CHAIN_ID,
  RUN004_LOCATOR_TEMPLATES,
  RUN004_STAGES,
} from './cycle004_run004_frontend_driver.mjs';

export const RUN004_BROWSER_OBSERVER_KIND = 'yiyu.cycle004-run004-browser-observer.v1';
export const RUN004_BROWSER_IDENTITY_KINDS = Object.freeze({
  build: 'yiyu-lifecycle-lab-build-identity',
  runtime: 'yiyu.run004-browser-runtime-identity.v1',
  database: 'yiyu.run004-database-identity.v1',
});

const SHA256 = /^[a-f0-9]{64}$/;
const PNG_MAGIC = '89504e470d0a1a0a';
const FORBIDDEN_PORTS = new Set([4174, 47831, 8080, 9231]);
const FORBIDDEN_PATH_MARKERS = Object.freeze([
  '/Library/Application Support/YiyuThinkTankWorkbench',
  '/candidate-runtime-20260720',
  '/cycle004-run002',
  '/cycle004-run003',
]);
const EXACT_OBSERVE_KEYS = Object.freeze([
  'chainId',
  'config',
  'definition',
  'knownAuthorityBindings',
  'requiredLocatorFields',
  'signal',
]);
const EXACT_IDENTITY_BUNDLE_KEYS = Object.freeze(['build', 'database', 'runtime', 'source']);
const EXACT_IDENTITY_REF_KEYS = Object.freeze(['path', 'sha256']);
const EXACT_BUILD_KEYS = Object.freeze([
  'compiled',
  'dependencies',
  'kind',
  'receiptDigest',
  'schemaVersion',
  'source',
]);
const EXACT_RUNTIME_KEYS = Object.freeze([
  'backendBase',
  'backendPid',
  'buildReceiptDigest',
  'cdpBase',
  'cdpTargetId',
  'databasePath',
  'electronPid',
  'evidenceDir',
  'frontendBase',
  'kind',
  'permitSha256',
  'runId',
  'runtimeBindingPath',
  'runtimeBindingSha256',
  'schemaVersion',
  'scopeId',
  'scopeManifestSha256',
  'sourceManifestSha256',
  'workbenchDataDir',
]);
const EXACT_DATABASE_KEYS = Object.freeze([
  'databasePath',
  'databaseSha256',
  'device',
  'inode',
  'kind',
  'permitSha256',
  'queryOnlyProbe',
  'quickCheck',
  'runId',
  'runtimeBindingSha256',
  'schemaVersion',
  'scopeId',
  'size',
]);
const ALLOWED_BINDING_KEYS = new Set([
  'allowedChain',
  'allowedTier',
  'authorizationPermitSha256',
  'backendPort',
  'buildReceiptDigest',
  'candidateGoReceiptSha256',
  'cloudBackendPort',
  'cloudDataDir',
  'evidenceDir',
  'experimentId',
  'externalModelsEnabled',
  'issuedAt',
  'kind',
  'lockedDomains',
  'programManifestSha256',
  'remoteWritesEnabled',
  'rendererPort',
  'riskPolicySha256',
  'runNamespace',
  'runtimeManifestSha256',
  'runtimeRunId',
  'schemaVersion',
  'supervisorLeasePath',
  'supervisorLeaseTokenSha256',
  'syntheticFixtureManifestPath',
  'syntheticFixtureManifestSha256',
  'syntheticFixtureRoot',
  'userAuthorizationReceiptSha256',
  'workbenchDataDir',
]);
const REQUIRED_BINDING_KEYS = Object.freeze([
  'authorizationPermitSha256',
  'backendPort',
  'buildReceiptDigest',
  'evidenceDir',
  'experimentId',
  'externalModelsEnabled',
  'kind',
  'programManifestSha256',
  'remoteWritesEnabled',
  'rendererPort',
  'runNamespace',
  'schemaVersion',
  'workbenchDataDir',
]);
const EXACT_RAW_STAGE_KEYS = Object.freeze([
  'actionExchange',
  'api',
  'databaseSnapshots',
  'domResultSnapshot',
  'locatorStates',
  'resultLocatorStates',
  'screenshotBytes',
  'traceEvents',
  'uiProof',
]);
const EXACT_DATABASE_SNAPSHOT_PAIR_KEYS = Object.freeze(['after', 'before']);
const EXACT_DATABASE_SNAPSHOT_KEYS = Object.freeze([
  'authorizerMutationActionsDenied',
  'consistencyChecks',
  'databaseFiles',
  'databasePath',
  'kind',
  'logicalDigest',
  'mutationProbeDenied',
  'phase',
  'queryOnly',
  'requestId',
  'runId',
  'schemaVersion',
  'scope',
  'scopeId',
  'sqlite',
  'stageId',
  'tables',
]);
const EXACT_API_KEYS = Object.freeze([
  'method',
  'requestId',
  'responseBodyRaw',
  'status',
  'url',
]);
const EXACT_UI_PROOF_KEYS = Object.freeze([
  'actionPerformed',
  'kind',
  'observationPerformed',
  'resultSnapshotSha256',
  'source',
  'stageId',
]);
const EXACT_ACTION_EXCHANGE_KEYS = Object.freeze([
  'method',
  'requestId',
  'responseBodyRaw',
  'responseSha256',
  'status',
  'url',
]);
const RUN004_RESULT_LOCATOR_TEMPLATE = 'workspace-stage-result-${stageId}';
const QUESTION = '星港试验项目的当前计划日期、计划动作和负责角色分别是什么？';
const EXPECTED_ANSWER_PARTS = Object.freeze({
  V1: Object.freeze(['2042-03-14', '蓝色灯塔检查', '虚构角色甲']),
  V1_RESTORED: Object.freeze(['2042-03-14', '蓝色灯塔检查', '虚构角色甲']),
  V2: Object.freeze(['2042-04-22', '绿色灯塔复核', '虚构角色乙']),
});
const OBSERVATION_PERMIT_CONTRACT_ID = 'DOCQA-STAGE-OBSERVATION-PERMIT-v1.0.0';
const OBSERVATION_PERMIT_HEADER = 'X-Yiyu-Lab-Observation-Permit';
const UI_ACTION_HEADER = 'X-Yiyu-Lab-Ui-Action-Id';
const STAGE_HEADER = 'X-Yiyu-Lab-Stage-Id';
const UI_ACTION_ATTRIBUTE = 'data-yiyu-lab-ui-action-id';
const STAGE_ATTRIBUTE = 'data-yiyu-lab-stage-id';
const ACTION_EXPIRES_ATTRIBUTE = 'data-yiyu-lab-action-expires-at-ms';
const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));
const DATABASE_SNAPSHOT_TOOL = path.join(THIS_DIR, 'cycle004_run004_database_snapshot.py');
const DATABASE_SNAPSHOT_PYTHON = '/usr/bin/python3';

const ACTIONS = Object.freeze({
  'DOCQA-LC-S01-OPEN-CLIENT': Object.freeze({ type: 'click', field: 'client_row_testid' }),
  'DOCQA-LC-S02-IMPORT-V1': Object.freeze({ type: 'import', field: 'setup_document_import_trigger_testid', continueField: 'setup_continue_testid', fixtureRole: 'v1' }),
  'DOCQA-LC-S03-WAIT-V1-ACTIVE': Object.freeze({ type: 'wait' }),
  'DOCQA-LC-S04-OPEN-V1-ORIGINAL': Object.freeze({ type: 'click', field: 'document_open_original_testid' }),
  'DOCQA-LC-S05-ATTACH-V1': Object.freeze({ type: 'click', field: 'document_attach_testid' }),
  'DOCQA-LC-S06-SEND-V1-QUESTION': Object.freeze({ type: 'question', inputField: 'chat_input_testid', sendField: 'chat_send_testid' }),
  'DOCQA-LC-S07-VERIFY-V1-ANSWER': Object.freeze({ type: 'wait' }),
  'DOCQA-LC-S08-OPEN-V1-CITATION': Object.freeze({ type: 'click', field: 'citation_open_testid' }),
  'DOCQA-LC-S09-REQUEST-V1-REVOKE': Object.freeze({ type: 'click', field: 'document_delete_testid' }),
  'DOCQA-LC-S10-CONFIRM-V1-REVOKE': Object.freeze({ type: 'click', field: 'delete_confirm_testid' }),
  'DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED': Object.freeze({ type: 'wait' }),
  'DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1': Object.freeze({ type: 'trash' }),
  'DOCQA-LC-S13-RESTORE-V1': Object.freeze({ type: 'click', field: 'document_restore_testid' }),
  'DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE': Object.freeze({ type: 'wait' }),
  'DOCQA-LC-S15-ATTACH-RESTORED-V1': Object.freeze({ type: 'click', field: 'document_attach_testid' }),
  'DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION': Object.freeze({ type: 'question', inputField: 'chat_input_testid', sendField: 'chat_send_testid' }),
  'DOCQA-LC-S17-VERIFY-RESTORED-V1-ANSWER': Object.freeze({ type: 'wait' }),
  'DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION': Object.freeze({ type: 'click', field: 'citation_open_testid' }),
  'DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL': Object.freeze({ type: 'click', field: 'document_open_original_testid' }),
  'DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2': Object.freeze({ type: 'import', field: 'document_import_trigger_testid', fixtureRole: 'v2' }),
  'DOCQA-LC-S21-WAIT-V2-ACTIVE': Object.freeze({ type: 'wait' }),
  'DOCQA-LC-S22-ATTACH-V2': Object.freeze({ type: 'click', field: 'document_attach_testid' }),
  'DOCQA-LC-S23-SEND-V2-QUESTION': Object.freeze({ type: 'question', inputField: 'chat_input_testid', sendField: 'chat_send_testid' }),
  'DOCQA-LC-S24-VERIFY-V2-ANSWER': Object.freeze({ type: 'wait' }),
  'DOCQA-LC-S25-OPEN-V2-CITATION': Object.freeze({ type: 'click', field: 'citation_open_testid' }),
  'DOCQA-LC-S26-OPEN-V2-ORIGINAL': Object.freeze({ type: 'click', field: 'document_open_original_testid' }),
});
export const RUN004_SERVER_CAPTURED_STAGE_IDS = Object.freeze([
  'DOCQA-LC-S02-IMPORT-V1',
  'DOCQA-LC-S04-OPEN-V1-ORIGINAL',
  'DOCQA-LC-S05-ATTACH-V1',
  'DOCQA-LC-S06-SEND-V1-QUESTION',
  'DOCQA-LC-S08-OPEN-V1-CITATION',
  'DOCQA-LC-S10-CONFIRM-V1-REVOKE',
  'DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1',
  'DOCQA-LC-S13-RESTORE-V1',
  'DOCQA-LC-S15-ATTACH-RESTORED-V1',
  'DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION',
  'DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION',
  'DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL',
  'DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2',
  'DOCQA-LC-S22-ATTACH-V2',
  'DOCQA-LC-S23-SEND-V2-QUESTION',
  'DOCQA-LC-S25-OPEN-V2-CITATION',
  'DOCQA-LC-S26-OPEN-V2-ORIGINAL',
]);
const SERVER_CAPTURED_STAGES = new Set(RUN004_SERVER_CAPTURED_STAGE_IDS);
export const RUN004_ELECTRON_OPEN_STAGE_IDS = Object.freeze([
  'DOCQA-LC-S04-OPEN-V1-ORIGINAL',
  'DOCQA-LC-S08-OPEN-V1-CITATION',
  'DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION',
  'DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL',
  'DOCQA-LC-S25-OPEN-V2-CITATION',
  'DOCQA-LC-S26-OPEN-V2-ORIGINAL',
]);
const ELECTRON_OPEN_STAGES = new Set(RUN004_ELECTRON_OPEN_STAGE_IDS);
const ELECTRON_OPEN_OBSERVATION_CONTRACT = 'DOCQA-LAB-ELECTRON-OPEN-OBSERVATION-v1';
const ELECTRON_IMPORT_SELECTION_CONTRACT = 'DOCQA-LAB-ELECTRON-IMPORT-SELECTION-v1';

const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');
function crc32(raw) {
  let crc = 0xffffffff;
  for (const byte of raw) {
    crc ^= byte;
    for (let bit = 0; bit < 8; bit += 1) {
      crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
    }
  }
  return (crc ^ 0xffffffff) >>> 0;
}
const canonicalJson = (value) => JSON.stringify(value, (_key, item) => {
  if (!item || Array.isArray(item) || typeof item !== 'object') return item;
  return Object.fromEntries(Object.keys(item).sort().map((key) => [key, item[key]]));
});

function refuse(message) {
  throw new Error(`run004 浏览器观察器拒绝：${message}`);
}

function plainObject(value, label) {
  if (!value || Array.isArray(value) || typeof value !== 'object' || Object.getPrototypeOf(value) !== Object.prototype) {
    refuse(`${label}必须是普通对象`);
  }
  return value;
}

function nonempty(value, label) {
  if (typeof value !== 'string' || !value.trim()) refuse(`${label}必须是非空字符串`);
  return value;
}

function exactKeys(value, expected, label) {
  const actual = Object.keys(plainObject(value, label)).sort();
  const frozen = [...expected].sort();
  if (JSON.stringify(actual) !== JSON.stringify(frozen)) refuse(`${label}字段集合不属于冻结合同`);
}

function assertHash(value, label) {
  if (!SHA256.test(value || '')) refuse(`${label}必须是 64 位小写 SHA-256`);
  return value;
}

function assertInteger(value, label) {
  if (!Number.isInteger(value) || value <= 0) refuse(`${label}必须是正整数`);
  return value;
}

function assertSafePort(value, label) {
  assertInteger(value, label);
  if (value < 1024 || value > 65535 || FORBIDDEN_PORTS.has(value)) {
    refuse(`${label}命中共享/保留端口或不属于隔离非特权端口`);
  }
  return value;
}

function assertSafeRunPath(value, label) {
  const raw = nonempty(value, label);
  if (!path.isAbsolute(raw)) refuse(`${label}必须是绝对路径`);
  const absolute = path.resolve(raw);
  if (!absolute.includes('cycle004-run004') && !absolute.includes('cycle004_run004')) {
    refuse(`${label}没有 run004 隔离命名空间`);
  }
  for (const marker of FORBIDDEN_PATH_MARKERS) {
    if (absolute.includes(marker)) refuse(`${label}命中共享或旧实验路径 ${marker}`);
  }
  return absolute;
}

function assertExactLoopback(value, port, label) {
  const expected = `http://127.0.0.1:${port}`;
  if (value !== expected) refuse(`${label}必须精确等于 ${expected}`);
  return expected;
}

function readHashBoundFile(reference, label) {
  exactKeys(reference, EXACT_IDENTITY_REF_KEYS, `${label}引用`);
  const filePath = assertSafeRunPath(reference.path, `${label}.path`);
  const expectedHash = assertHash(reference.sha256, `${label}.sha256`);
  const noFollow = typeof fs.constants.O_NOFOLLOW === 'number' ? fs.constants.O_NOFOLLOW : 0;
  let descriptor;
  try {
    descriptor = fs.openSync(filePath, fs.constants.O_RDONLY | noFollow);
    const stat = fs.fstatSync(descriptor);
    if (!stat.isFile()) refuse(`${label}必须是普通文件`);
    const raw = fs.readFileSync(descriptor);
    const actualHash = sha256(raw);
    if (actualHash !== expectedHash) refuse(`${label}身份摘要漂移`);
    return Object.freeze({ path: filePath, sha256: actualHash, raw, stat });
  } catch (error) {
    if (error instanceof Error && error.message.startsWith('run004 浏览器观察器拒绝：')) throw error;
    refuse(`${label}无法按禁止软链接模式读取：${error instanceof Error ? error.message : String(error)}`);
  } finally {
    if (descriptor !== undefined) fs.closeSync(descriptor);
  }
}

function parseJsonFile(receipt, label) {
  let parsed;
  try {
    parsed = JSON.parse(receipt.raw.toString('utf8'));
  } catch {
    refuse(`${label}不是有效 JSON`);
  }
  return plainObject(parsed, label);
}

function digestBuildEntries(entries) {
  const hash = createHash('sha256');
  for (const entry of entries) {
    hash.update(entry.path);
    hash.update('\0');
    hash.update(String(entry.size));
    hash.update('\0');
    hash.update(entry.sha256);
    hash.update('\n');
  }
  return hash.digest('hex');
}

function validateBuildCategory(category, label, { requireFiles = false } = {}) {
  exactKeys(category, ['digest', 'fileCount', 'files'], label);
  if (!Array.isArray(category.files)
    || !Number.isInteger(category.fileCount)
    || category.fileCount !== category.files.length
    || (requireFiles && category.fileCount < 1)) {
    refuse(`${label}文件数量无效`);
  }
  let priorPath = null;
  for (const entry of category.files) {
    exactKeys(entry, ['path', 'sha256', 'size'], `${label}.file`);
    if (typeof entry.path !== 'string' || !entry.path || path.isAbsolute(entry.path)
      || entry.path.split(/[\\/]/u).includes('..') || entry.path.includes('\\')
      || !Number.isInteger(entry.size) || entry.size < 0
      || !SHA256.test(entry.sha256 || '')
      || (priorPath !== null && priorPath.localeCompare(entry.path) >= 0)) {
      refuse(`${label}文件条目无效或未按路径稳定排序`);
    }
    priorPath = entry.path;
  }
  if (category.digest !== digestBuildEntries(category.files)) refuse(`${label}内部摘要无效`);
  return category;
}

function validateBuildIdentityPayload(buildPayload, expectedReceiptDigest) {
  exactKeys(buildPayload, EXACT_BUILD_KEYS, 'build identity');
  if (
    buildPayload.schemaVersion !== 1
    || buildPayload.kind !== 'yiyu-lifecycle-lab-build-identity'
    || !SHA256.test(buildPayload.receiptDigest || '')
  ) {
    refuse('build 身份版本、类型或回执摘要无效');
  }
  validateBuildCategory(buildPayload.source, 'build.source', { requireFiles: true });
  validateBuildCategory(buildPayload.dependencies, 'build.dependencies', { requireFiles: true });
  validateBuildCategory(buildPayload.compiled, 'build.compiled', { requireFiles: true });
  const core = {
    schemaVersion: buildPayload.schemaVersion,
    kind: buildPayload.kind,
    source: buildPayload.source,
    dependencies: buildPayload.dependencies,
    compiled: buildPayload.compiled,
  };
  if (sha256(Buffer.from(JSON.stringify(core), 'utf8')) !== buildPayload.receiptDigest) {
    refuse('build 身份总摘要无效');
  }
  if (buildPayload.receiptDigest !== expectedReceiptDigest) {
    refuse('build 身份内部回执摘要没有绑定签名许可');
  }
  return buildPayload;
}

function validateConfigCoordinates(config) {
  const item = plainObject(config, 'config');
  if (item.runId !== 'cycle004-run004' || item.chainId !== RUN004_CHAIN_ID) refuse('config 未绑定 run004 黄金链');
  if (item.trustedSignatureVerified !== true) refuse('config 没有生产签名验证标记');
  const ports = plainObject(item.ports, 'config.ports');
  const frontend = assertSafePort(ports.frontend, 'config.ports.frontend');
  const backend = assertSafePort(ports.backend, 'config.ports.backend');
  const cdp = assertSafePort(ports.cdp, 'config.ports.cdp');
  if (new Set([frontend, backend, cdp]).size !== 3) refuse('前台、后端、CDP 端口必须互不相同');
  assertExactLoopback(item.frontendBase, frontend, 'config.frontendBase');
  assertExactLoopback(item.backendBase, backend, 'config.backendBase');
  assertExactLoopback(item.cdpBase, cdp, 'config.cdpBase');
  const workbenchDataDir = assertSafeRunPath(item.workbenchDataDir, 'config.workbenchDataDir');
  const evidenceDir = assertSafeRunPath(item.evidenceDir, 'config.evidenceDir');
  const databasePath = assertSafeRunPath(item.databasePath, 'config.databasePath');
  if (databasePath !== path.join(workbenchDataDir, 'app.db')) refuse('数据库不是本次隔离工作台唯一 app.db');
  if (evidenceDir === workbenchDataDir) refuse('证据目录不能与候选数据目录重合');
  const permit = plainObject(item.permit, 'config.permit');
  const payload = plainObject(permit.payload, 'config.permit.payload');
  if (permit.sha256 !== assertHash(permit.sha256, 'config.permit.sha256')
    || payload.experimentId !== item.runId
    || payload.runNamespace !== 'cycle004_run004'
    || payload.allowedTier !== 'T1'
    || payload.allowedChain !== RUN004_CHAIN_ID
    || payload.remoteWritesEnabled !== false
    || payload.externalModelsEnabled !== false
    || payload.rendererPort !== frontend
    || payload.backendPort !== backend
    || path.resolve(payload.workbenchDataDir || '') !== workbenchDataDir
    || path.resolve(payload.evidenceDir || '') !== evidenceDir) {
    refuse('签名许可与候选端口、目录或纯合成边界不一致');
  }
  const scope = plainObject(item.scope, 'config.scope');
  assertHash(scope.sha256, 'config.scope.sha256');
  const fixture = plainObject(item.fixture, 'config.fixture');
  if (!String(fixture.clientId || '').includes('run004') || !String(fixture.sandboxId || '').includes('run004')) {
    refuse('fixture client/sandbox 不属于 run004');
  }
  return { item, payload, workbenchDataDir, evidenceDir, databasePath };
}

function validateRuntimeBinding(binding, config, identity) {
  for (const key of Object.keys(binding)) {
    if (!ALLOWED_BINDING_KEYS.has(key)) refuse(`runtime authority binding 含未声明字段 ${key}`);
  }
  for (const key of REQUIRED_BINDING_KEYS) {
    if (!(key in binding)) refuse(`runtime authority binding 缺少 ${key}`);
  }
  if (binding.schemaVersion !== 1
    || binding.kind !== 'yiyu.lifecycle-lab-authority-binding.v1'
    || binding.experimentId !== config.runId
    || binding.runNamespace !== 'cycle004_run004'
    || binding.authorizationPermitSha256 !== config.permit.sha256
    || binding.programManifestSha256 !== identity.source.sha256
    || binding.buildReceiptDigest !== identity.build.receiptDigest
    || path.resolve(binding.workbenchDataDir || '') !== config.workbenchDataDir
    || path.resolve(binding.evidenceDir || '') !== config.evidenceDir
    || binding.rendererPort !== config.ports.frontend
    || binding.backendPort !== config.ports.backend
    || binding.remoteWritesEnabled !== false
    || binding.externalModelsEnabled !== false) {
    refuse('runtime authority binding 与签名许可、构建或候选运行不一致');
  }
}

export function validateRun004BrowserIdentityBundle(config, identityBundle) {
  const { item, payload, databasePath } = validateConfigCoordinates(config);
  exactKeys(identityBundle, EXACT_IDENTITY_BUNDLE_KEYS, 'identityBundle');
  const source = readHashBoundFile(identityBundle.source, 'source');
  const build = readHashBoundFile(identityBundle.build, 'build');
  const runtime = readHashBoundFile(identityBundle.runtime, 'runtime');
  const database = readHashBoundFile(identityBundle.database, 'database');
  if (path.resolve(payload.programManifestPath || '') !== source.path
    || payload.programManifestSha256 !== source.sha256) {
    refuse('source 身份没有绑定签名许可中的程序清单');
  }
  const buildPayload = parseJsonFile(build, 'build identity');
  validateBuildIdentityPayload(buildPayload, payload.buildReceiptDigest);

  const runtimePayload = parseJsonFile(runtime, 'runtime identity');
  exactKeys(runtimePayload, EXACT_RUNTIME_KEYS, 'runtime identity');
  if (runtimePayload.schemaVersion !== 1
    || runtimePayload.kind !== RUN004_BROWSER_IDENTITY_KINDS.runtime
    || runtimePayload.runId !== item.runId
    || runtimePayload.scopeId !== item.scopeId
    || runtimePayload.permitSha256 !== item.permit.sha256
    || runtimePayload.scopeManifestSha256 !== item.scope.sha256
    || runtimePayload.sourceManifestSha256 !== source.sha256
    || runtimePayload.buildReceiptDigest !== buildPayload.receiptDigest
    || runtimePayload.frontendBase !== item.frontendBase
    || runtimePayload.backendBase !== item.backendBase
    || runtimePayload.cdpBase !== item.cdpBase
    || path.resolve(runtimePayload.workbenchDataDir || '') !== item.workbenchDataDir
    || path.resolve(runtimePayload.evidenceDir || '') !== item.evidenceDir
    || path.resolve(runtimePayload.databasePath || '') !== databasePath
    || !Number.isInteger(runtimePayload.electronPid)
    || runtimePayload.electronPid <= 1
    || !Number.isInteger(runtimePayload.backendPid)
    || runtimePayload.backendPid <= 1
    || !nonempty(runtimePayload.cdpTargetId, 'runtime.cdpTargetId')) {
    refuse('runtime 身份没有绑定 source/build/permit/scope/端口/目录/进程');
  }
  const bindingReference = {
    path: runtimePayload.runtimeBindingPath,
    sha256: runtimePayload.runtimeBindingSha256,
  };
  const bindingReceipt = readHashBoundFile(bindingReference, 'runtime authority binding');
  validateRuntimeBinding(parseJsonFile(bindingReceipt, 'runtime authority binding'), item, {
    source, build: buildPayload,
  });

  const databasePayload = parseJsonFile(database, 'database identity');
  exactKeys(databasePayload, EXACT_DATABASE_KEYS, 'database identity');
  const databaseStat = fs.lstatSync(databasePath);
  if (!databaseStat.isFile() || databaseStat.isSymbolicLink()) refuse('候选数据库必须是普通文件且不能是软链接');
  const actualDatabaseSha = sha256(fs.readFileSync(databasePath));
  if (databasePayload.schemaVersion !== 1
    || databasePayload.kind !== RUN004_BROWSER_IDENTITY_KINDS.database
    || databasePayload.runId !== item.runId
    || databasePayload.scopeId !== item.scopeId
    || databasePayload.permitSha256 !== item.permit.sha256
    || databasePayload.runtimeBindingSha256 !== bindingReceipt.sha256
    || path.resolve(databasePayload.databasePath || '') !== databasePath
    || databasePayload.databaseSha256 !== actualDatabaseSha
    || databasePayload.size !== databaseStat.size
    || databasePayload.device !== databaseStat.dev
    || databasePayload.inode !== databaseStat.ino
    || databasePayload.quickCheck !== 'ok'
    || databasePayload.queryOnlyProbe !== true) {
    refuse('database 身份没有绑定当前候选库、运行权威或只读完整性探针');
  }
  return Object.freeze({
    source: Object.freeze({ path: source.path, sha256: source.sha256 }),
    build: Object.freeze({ path: build.path, sha256: build.sha256, payload: buildPayload }),
    runtime: Object.freeze({ path: runtime.path, sha256: runtime.sha256, payload: runtimePayload }),
    database: Object.freeze({ path: database.path, sha256: database.sha256, payload: databasePayload }),
    authorityBinding: Object.freeze({ path: bindingReceipt.path, sha256: bindingReceipt.sha256 }),
  });
}

function validateDefinition(definition) {
  const item = plainObject(definition, 'definition');
  const expected = RUN004_STAGES.find((stage) => stage.stageId === item.stageId);
  if (!expected) refuse('阶段不属于冻结 26 阶段');
  for (const key of ['nameZh', 'timeoutMs', 'documentRole', 'receiptKind']) {
    if (item[key] !== expected[key]) refuse(`${item.stageId}.${key} 与冻结阶段不一致`);
  }
  if (JSON.stringify(item.requiredLocatorFields) !== JSON.stringify(expected.requiredLocatorFields)) {
    refuse(`${item.stageId}.requiredLocatorFields 与冻结阶段不一致`);
  }
  return expected;
}

function interpolate(template, values, label) {
  const result = template.replace(/\$\{([^}]+)\}/g, (_, key) => nonempty(values[key], `${label}.${key}`));
  if (result.includes('${')) refuse(`${label}仍有未解析动态编号`);
  return result;
}

function validateRawApi(config, definition, api) {
  exactKeys(api, EXACT_API_KEYS, `${definition.stageId}.raw.api`);
  const url = nonempty(api.url, `${definition.stageId}.api.url`);
  if (!url.startsWith(`${config.backendBase}/`)) refuse(`${definition.stageId} API 越过隔离后端`);
  const method = nonempty(api.method, `${definition.stageId}.api.method`).toUpperCase();
  if (!Number.isInteger(api.status)) refuse(`${definition.stageId} API 状态无效`);
  const requestId = nonempty(api.requestId, `${definition.stageId}.api.requestId`);
  const responseBodyRaw = nonempty(api.responseBodyRaw, `${definition.stageId}.api.responseBodyRaw`);
  let responseBody;
  try {
    responseBody = JSON.parse(responseBodyRaw);
  } catch {
    refuse(`${definition.stageId} 原始 API 响应不是 JSON`);
  }
  plainObject(responseBody, `${definition.stageId}.responseBody`);
  const authorityReceipt = plainObject(responseBody.authorityReceipt, `${definition.stageId}.authorityReceipt`);
  if (authorityReceipt.stageId !== definition.stageId
    || authorityReceipt.runId !== config.runId
    || authorityReceipt.chainId !== RUN004_CHAIN_ID
    || authorityReceipt.clientId !== config.fixture.clientId
    || authorityReceipt.sandboxId !== config.fixture.sandboxId
    || authorityReceipt.serverAuthoritative !== true
    || authorityReceipt.decision !== 'ALLOW') {
    refuse(`${definition.stageId} 原始 API 权威回执未绑定本阶段和隔离范围`);
  }
  return { method, url, status: api.status, requestId, responseBodyRaw, responseBody, authorityReceipt };
}

function validateLocatorStates(config, definition, authorityReceipt, rawStates) {
  const states = plainObject(rawStates, `${definition.stageId}.locatorStates`);
  if (JSON.stringify(Object.keys(states).sort()) !== JSON.stringify([...definition.requiredLocatorFields].sort())) {
    refuse(`${definition.stageId} locatorStates 未精确覆盖冻结字段`);
  }
  const document = authorityReceipt.document || {};
  const values = {
    clientId: config.fixture.clientId,
    documentId: document.documentId,
    evidenceId: document.evidenceId,
    messageId: authorityReceipt.answerMessageId,
  };
  const receipts = {};
  for (const field of definition.requiredLocatorFields) {
    const state = plainObject(states[field], `${definition.stageId}.${field}`);
    for (const key of ['testId', 'count', 'visible', 'enabled', 'text']) {
      if (!(key in state)) refuse(`${definition.stageId}.${field} 缺少浏览器状态 ${key}`);
    }
    const template = RUN004_LOCATOR_TEMPLATES[field];
    const expected = interpolate(template, values, `${definition.stageId}.${field}`);
    if (state.testId !== expected) refuse(`${definition.stageId}.${field} 未使用服务器回执动态编号 testid`);
    if (state.count !== 1) refuse(`${definition.stageId}.${field} 必须精确命中 1 个元素`);
    if (state.visible !== true) refuse(`${definition.stageId}.${field} 未在真实界面可见`);
    if (typeof state.enabled !== 'boolean' || typeof state.text !== 'string') {
      refuse(`${definition.stageId}.${field} 浏览器状态类型无效`);
    }
    receipts[field] = { testId: expected, count: 1 };
  }
  return receipts;
}

function validateActionExchange(definition, authorityReceipt, rawExchange, authorityResponseBody) {
  if (!SERVER_CAPTURED_STAGES.has(definition.stageId)) {
    if (rawExchange !== null) refuse(`${definition.stageId} 没有服务器业务动作，不得伪造动作请求`);
    return null;
  }
  exactKeys(rawExchange, EXACT_ACTION_EXCHANGE_KEYS, `${definition.stageId}.actionExchange`);
  const requestId = nonempty(rawExchange.requestId, `${definition.stageId}.actionExchange.requestId`);
  const responseSha256 = nonempty(rawExchange.responseSha256, `${definition.stageId}.actionExchange.responseSha256`);
  let responseBodyRaw = rawExchange.responseBodyRaw;
  if (ELECTRON_OPEN_STAGES.has(definition.stageId)) {
    if (responseBodyRaw !== null || !/^[a-f0-9]{64}$/.test(responseSha256)) {
      refuse(`${definition.stageId} Electron 原文响应不得暴露正文，且必须携带主进程摘要`);
    }
  } else {
    responseBodyRaw = typeof responseBodyRaw === 'string'
      ? responseBodyRaw : refuse(`${definition.stageId}.actionExchange.responseBodyRaw 类型无效`);
    if (responseSha256 !== sha256(Buffer.from(responseBodyRaw, 'utf8'))) {
      refuse(`${definition.stageId} 动作响应摘要不是实际响应正文摘要`);
    }
  }
  if (!Number.isInteger(rawExchange.status) || rawExchange.status < 200 || rawExchange.status >= 300) {
    refuse(`${definition.stageId} 动作没有得到成功的服务器提交回执`);
  }
  if (authorityReceipt.facts?.actionRequestId !== requestId
    || authorityReceipt.facts?.actionResponseSha256 !== responseSha256) {
    refuse(`${definition.stageId} 权威回执没有绑定实际 UI 动作 requestId 和响应摘要`);
  }
  if (authorityResponseBody.requestId !== requestId) {
    refuse(`${definition.stageId} 权威验证请求没有使用实际 UI 动作 requestId 作为关联编号`);
  }
  return { ...rawExchange, requestId, responseBodyRaw, responseSha256 };
}

function validateDomResultSnapshot(definition, authorityReceipt, rawSnapshot, rawStates) {
  const snapshot = plainObject(rawSnapshot, `${definition.stageId}.domResultSnapshot`);
  exactKeys(snapshot, ['capturedAt', 'kind', 'resultLocatorStates', 'stageId'], `${definition.stageId}.domResultSnapshot`);
  if (snapshot.kind !== 'yiyu.run004-dom-result-snapshot.v1' || snapshot.stageId !== definition.stageId) {
    refuse(`${definition.stageId} DOM 结果快照未绑定当前阶段`);
  }
  nonempty(snapshot.capturedAt, `${definition.stageId}.domResultSnapshot.capturedAt`);
  const states = plainObject(snapshot.resultLocatorStates, `${definition.stageId}.resultLocatorStates`);
  if (canonicalJson(states) !== canonicalJson(rawStates)) refuse(`${definition.stageId} DOM 结果快照与原始结果 locator 漂移`);
  exactKeys(states, ['stage_result_testid'], `${definition.stageId}.resultLocatorStates`);
  const state = plainObject(states.stage_result_testid, `${definition.stageId}.stage_result_testid`);
  for (const key of ['testId', 'count', 'visible', 'enabled', 'text']) {
    if (!(key in state)) refuse(`${definition.stageId} 结果态缺少 ${key}`);
  }
  const expectedTestId = RUN004_RESULT_LOCATOR_TEMPLATE.replace('${stageId}', definition.stageId);
  if (state.testId !== expectedTestId || state.count !== 1 || state.visible !== true) {
    refuse(`${definition.stageId} 未观察到独立于动作按钮的唯一结果态 DOM`);
  }
  const resultText = nonempty(state.text, `${definition.stageId}.resultText`);
  const stableIds = [
    definition.stageId,
    authorityReceipt.document?.documentId,
    authorityReceipt.document?.evidenceId,
    authorityReceipt.answerMessageId,
    authorityReceipt.commandId,
  ].filter(Boolean);
  if (!stableIds.some((value) => resultText.includes(value))) {
    refuse(`${definition.stageId} 结果态没有任何可与服务器回执核对的稳定编号`);
  }
  return {
    snapshot: structuredClone(snapshot),
    sha256: sha256(Buffer.from(canonicalJson(snapshot), 'utf8')),
    resultText,
  };
}

function validateUiProof(definition, authorityReceipt, locatorStates, uiProof, domResult) {
  exactKeys(uiProof, EXACT_UI_PROOF_KEYS, `${definition.stageId}.uiProof`);
  const expectedActionPerformed = ACTIONS[definition.stageId]?.type !== 'wait';
  if (uiProof.kind !== 'yiyu.run004-ui-stage-proof.v1'
    || uiProof.stageId !== definition.stageId
    || uiProof.source !== 'CDP_DOM_AND_NETWORK'
    || uiProof.observationPerformed !== true
    || uiProof.actionPerformed !== expectedActionPerformed) {
    refuse(`${definition.stageId} 没有 CDP DOM 与原始网络共同形成的 UI 行为证据`);
  }
  if (uiProof.resultSnapshotSha256 !== domResult.sha256) refuse(`${definition.stageId} UI 证明没有绑定 DOM 结果快照`);
  if (definition.receiptKind === 'V1_REVOKED_CITATION') {
    const open = locatorStates.citation_open_testid;
    if (open.enabled !== false) refuse(`${definition.stageId} 旧引用打开控件仍可用`);
    if (!domResult.resultText.includes('撤销')) refuse(`${definition.stageId} 结果态没有说明旧引用已撤销`);
  }
  if (definition.receiptKind.endsWith('ANSWER')) {
    const answerState = locatorStates.answer_message_testid;
    for (const expected of EXPECTED_ANSWER_PARTS[definition.documentRole] || []) {
      if (!answerState.text.includes(expected)) refuse(`${definition.stageId} 回答内容缺少 ${expected}，不能只证明消息框出现`);
    }
  }
  return {
    stageContractSatisfied: true,
    domResultSnapshotSha256: domResult.sha256,
    resultText: domResult.resultText,
  };
}

function validateScreenshot(definition, screenshotBytes) {
  if (!Buffer.isBuffer(screenshotBytes) || screenshotBytes.length < 45) refuse(`${definition.stageId} 截图为空或不完整`);
  if (screenshotBytes.subarray(0, 8).toString('hex') !== PNG_MAGIC) refuse(`${definition.stageId} 截图不是 PNG 原始字节`);
  let offset = 8;
  let width = 0;
  let height = 0;
  let colorType = null;
  let bitDepth = null;
  let interlace = null;
  const idat = [];
  let sawIend = false;
  while (offset + 12 <= screenshotBytes.length) {
    const length = screenshotBytes.readUInt32BE(offset);
    const type = screenshotBytes.subarray(offset + 4, offset + 8).toString('ascii');
    const dataStart = offset + 8;
    const dataEnd = dataStart + length;
    if (dataEnd + 4 > screenshotBytes.length) refuse(`${definition.stageId} PNG chunk 越界`);
    const data = screenshotBytes.subarray(dataStart, dataEnd);
    const declaredCrc = screenshotBytes.readUInt32BE(dataEnd);
    const actualCrc = crc32(screenshotBytes.subarray(offset + 4, dataEnd));
    if (declaredCrc !== actualCrc) refuse(`${definition.stageId} PNG chunk CRC 校验失败`);
    if (type === 'IHDR') {
      if (length !== 13 || width || height) refuse(`${definition.stageId} PNG IHDR 无效`);
      width = data.readUInt32BE(0);
      height = data.readUInt32BE(4);
      bitDepth = data[8];
      colorType = data[9];
      interlace = data[12];
    } else if (type === 'IDAT') {
      idat.push(data);
    } else if (type === 'IEND') {
      if (length !== 0) refuse(`${definition.stageId} PNG IEND 无效`);
      sawIend = true;
      offset = dataEnd + 4;
      break;
    }
    offset = dataEnd + 4;
  }
  if (!width || !height || !sawIend || idat.length === 0) refuse(`${definition.stageId} PNG 缺少可解码结构或尺寸为零`);
  if (bitDepth !== 8 || ![0, 2, 4, 6].includes(colorType) || interlace !== 0) {
    refuse(`${definition.stageId} PNG 像素格式不属于本证据解码器允许范围`);
  }
  let inflated;
  try {
    inflated = inflateSync(Buffer.concat(idat));
  } catch {
    refuse(`${definition.stageId} PNG IDAT 无法解码`);
  }
  const channels = { 0: 1, 2: 3, 4: 2, 6: 4 }[colorType];
  const expectedBytes = height * (1 + width * channels);
  if (inflated.length !== expectedBytes) refuse(`${definition.stageId} PNG 解码后的扫描线长度不匹配尺寸`);
  return { bytes: Buffer.from(screenshotBytes), width, height };
}

function captureStageDatabaseSnapshot(plan, permit, phase) {
  for (const [candidate, label] of [
    [DATABASE_SNAPSHOT_PYTHON, '数据库快照 Python'],
    [DATABASE_SNAPSHOT_TOOL, '数据库快照工具'],
  ]) {
    const metadata = fs.lstatSync(candidate);
    if (!metadata.isFile() || metadata.isSymbolicLink()) refuse(`${label}必须是普通文件且不得为软链接`);
  }
  const result = spawnSync(DATABASE_SNAPSHOT_PYTHON, [
    DATABASE_SNAPSHOT_TOOL,
    '--database', plan.config.databasePath,
    '--stage-id', plan.definition.stageId,
    '--phase', phase,
    '--request-id', permit.observationRequestId,
    '--client-id', plan.config.fixture.clientId,
    '--sandbox-id', plan.config.fixture.sandboxId,
    '--run-id', plan.config.runId,
    '--scope-id', plan.config.scopeId,
  ], {
    encoding: 'utf8',
    maxBuffer: 32 * 1024 * 1024,
    timeout: 20_000,
    windowsHide: true,
  });
  if (result.error || result.status !== 0 || result.signal) {
    refuse(`${plan.definition.stageId} ${phase} 数据库只读快照失败：${
      result.error?.message || result.stderr?.trim() || `status=${result.status},signal=${result.signal}`
    }`);
  }
  try {
    return JSON.parse(result.stdout);
  } catch {
    refuse(`${plan.definition.stageId} ${phase} 数据库只读快照不是有效 JSON`);
  }
}

function validateStageDatabaseSnapshot(config, definition, permitRequestId, raw, phase) {
  const snapshot = plainObject(raw, `${definition.stageId}.databaseSnapshots.${phase}`);
  exactKeys(snapshot, EXACT_DATABASE_SNAPSHOT_KEYS, `${definition.stageId}.databaseSnapshots.${phase}`);
  if (snapshot.kind !== 'yiyu.run004-stage-database-snapshot.v1'
    || snapshot.schemaVersion !== 1
    || snapshot.runId !== config.runId
    || snapshot.scopeId !== config.scopeId
    || snapshot.stageId !== definition.stageId
    || snapshot.phase !== phase
    || snapshot.requestId !== permitRequestId
    || snapshot.databasePath !== config.databasePath
    || snapshot.queryOnly !== true
    || snapshot.mutationProbeDenied !== true
    || !Number.isInteger(snapshot.authorizerMutationActionsDenied)
    || snapshot.authorizerMutationActionsDenied < 1
    || !SHA256.test(snapshot.logicalDigest || '')) {
    refuse(`${definition.stageId} ${phase} 数据库快照没有绑定本次阶段、请求、范围和只读探针`);
  }
  const sqlite = plainObject(snapshot.sqlite, `${definition.stageId}.${phase}.sqlite`);
  if (JSON.stringify(sqlite.quickCheck) !== JSON.stringify(['ok'])
    || sqlite.foreignKeyViolations !== 0
    || !Number.isInteger(sqlite.userVersion)
    || !Number.isInteger(sqlite.schemaVersion)
    || !Number.isInteger(sqlite.dataVersion)) {
    refuse(`${definition.stageId} ${phase} 数据库完整性或版本回执无效`);
  }
  const scope = plainObject(snapshot.scope, `${definition.stageId}.${phase}.scope`);
  if (scope.clientId !== config.fixture.clientId || scope.sandboxId !== config.fixture.sandboxId
    || !Array.isArray(scope.observedClientIds) || !Array.isArray(scope.observedSandboxIds)
    || scope.observedClientIds.some((value) => value !== config.fixture.clientId)
    || scope.observedSandboxIds.some((value) => value !== config.fixture.sandboxId)) {
    refuse(`${definition.stageId} ${phase} 数据库快照发现跨客户或跨 sandbox 数据`);
  }
  const checks = Array.isArray(snapshot.consistencyChecks) ? snapshot.consistencyChecks : [];
  if (checks.length < 14 || checks.some((check) => !check || check.passed !== true || check.violationCount !== 0)) {
    refuse(`${definition.stageId} ${phase} 数据库来源、版本、块、索引、回答、引用或投影一致性失败`);
  }
  const tables = plainObject(snapshot.tables, `${definition.stageId}.${phase}.tables`);
  if (Object.keys(tables).length < 28) refuse(`${definition.stageId} ${phase} 数据库证据表覆盖不足`);
  for (const [table, item] of Object.entries(tables)) {
    const receipt = plainObject(item, `${definition.stageId}.${phase}.tables.${table}`);
    if (!Number.isInteger(receipt.count) || receipt.count < 0 || !Array.isArray(receipt.rows)
      || receipt.rows.length !== receipt.count || !SHA256.test(receipt.logicalDigest || '')) {
      refuse(`${definition.stageId} ${phase} 数据库表 ${table} 回执无效`);
    }
  }
  return structuredClone(snapshot);
}

function validateStageDatabaseSnapshotPair(config, definition, permitRequestId, rawPair) {
  const pair = plainObject(rawPair, `${definition.stageId}.databaseSnapshots`);
  exactKeys(pair, EXACT_DATABASE_SNAPSHOT_PAIR_KEYS, `${definition.stageId}.databaseSnapshots`);
  return {
    before: validateStageDatabaseSnapshot(config, definition, permitRequestId, pair.before, 'before'),
    after: validateStageDatabaseSnapshot(config, definition, permitRequestId, pair.after, 'after'),
  };
}

function validateTrace(definition, api, actionExchange, traceEvents) {
  if (!Array.isArray(traceEvents) || traceEvents.length === 0) refuse(`${definition.stageId} trace 为空`);
  const events = traceEvents.map((event, index) => ({ ...plainObject(event, `${definition.stageId}.trace[${index}]`) }));
  const networkEvents = events.filter((event) => event.name === 'network-authority-receipt');
  const authorityResponseSha256 = sha256(Buffer.from(api.responseBodyRaw, 'utf8'));
  if (networkEvents.length !== 1
    || networkEvents[0].requestId !== api.requestId
    || networkEvents[0].responseSha256 !== authorityResponseSha256) {
    refuse(`${definition.stageId} trace requestId 或响应摘要与原始 API 错配`);
  }
  const actionEvents = events.filter((event) => event.name === 'network-ui-action-response');
  if (actionExchange) {
    if (actionEvents.length !== 1
      || actionEvents[0].requestId !== actionExchange.requestId
      || actionEvents[0].responseSha256 !== actionExchange.responseSha256) {
      refuse(`${definition.stageId} trace 没有绑定实际 UI 动作请求与响应摘要`);
    }
  } else if (actionEvents.length !== 0) {
    refuse(`${definition.stageId} 只读观察阶段出现伪造动作网络证据`);
  }
  return {
    stageId: definition.stageId,
    requestId: api.requestId,
    responseSha256: authorityResponseSha256,
    events,
  };
}

function validateFixturePath(config, identity, role) {
  const fixture = config.fixture.documents[role];
  const root = assertSafeRunPath(config.permit.payload.syntheticFixtureRoot, 'syntheticFixtureRoot');
  const target = path.resolve(root, role, fixture.fileName);
  const relative = path.relative(root, target);
  if (relative.startsWith('..') || path.isAbsolute(relative)) refuse(`${role} fixture 路径越界`);
  const stat = fs.lstatSync(target);
  if (!stat.isFile() || stat.isSymbolicLink()) refuse(`${role} fixture 不是普通文件`);
  const actual = sha256(fs.readFileSync(target));
  if (actual !== fixture.contentSha256) refuse(`${role} fixture 摘要与签名配置不一致`);
  if (identity.runtime.payload.sourceManifestSha256 !== identity.source.sha256) refuse('fixture 使用前 source 身份已漂移');
  return target;
}

function stagePlan(config, identities, definition, knownAuthorityBindings) {
  const action = ACTIONS[definition.stageId];
  if (!action) refuse(`${definition.stageId} 没有冻结浏览器动作`);
  return Object.freeze({
    observerKind: RUN004_BROWSER_OBSERVER_KIND,
    config,
    identities,
    definition,
    knownAuthorityBindings: structuredClone(knownAuthorityBindings),
    action,
    question: action.type === 'question' ? QUESTION : null,
    fixturePath: action.type === 'import' ? validateFixturePath(config, identities, action.fixtureRole) : null,
  });
}

function assertTestSeamAllowed() {
  if (!process.env.NODE_TEST_CONTEXT) refuse('测试 config 绕过只允许 Node test 子进程');
}

function createBrowserRuntime({
  config,
  identityBundle,
  browserFactory,
  testOnlyAllowUnregisteredConfig = false,
  fetchImpl = globalThis.fetch,
  WebSocketImpl = globalThis.WebSocket,
} = {}) {
  if (testOnlyAllowUnregisteredConfig) {
    assertTestSeamAllowed();
    validateConfigCoordinates(config);
  } else {
    try {
      requireRun004TrustedFrontendDriverConfig(config);
    } catch (error) {
      refuse(`缺少生产信任签名配置：${error instanceof Error ? error.message : String(error)}`);
    }
  }
  const identities = validateRun004BrowserIdentityBundle(config, identityBundle);
  if (typeof browserFactory !== 'function') refuse('browserFactory 无效');
  let browserPromise = null;
  let poisoned = false;
  let expectedStageIndex = 0;

  const runtime = {
    kind: RUN004_BROWSER_OBSERVER_KIND,
    config,
    identities,
    async observeStage(args) {
      if (poisoned) refuse('前序观察失败后 runtime 已锁死，禁止复用');
      try {
        exactKeys(args, EXACT_OBSERVE_KEYS, 'observeStage args');
        if (args.config !== config) refuse('同一 runtime 禁止切换 config 对象');
        if (args.chainId !== RUN004_CHAIN_ID) refuse('observeStage chainId 漂移');
        if (!(args.signal instanceof AbortSignal)) refuse('observeStage 缺少 AbortSignal');
        if (args.signal.aborted) refuse('observeStage 在开始前已经取消');
        const definition = validateDefinition(args.definition);
        if (RUN004_STAGES[expectedStageIndex]?.stageId !== definition.stageId) {
          refuse(`${definition.stageId} 不是真实浏览器链的下一阶段`);
        }
        if (JSON.stringify(args.requiredLocatorFields) !== JSON.stringify(definition.requiredLocatorFields)) {
          refuse(`${definition.stageId} requiredLocatorFields 漂移`);
        }
        plainObject(args.knownAuthorityBindings, `${definition.stageId}.knownAuthorityBindings`);
        const plan = stagePlan(config, identities, definition, args.knownAuthorityBindings);
        if (!browserPromise) {
          browserPromise = Promise.resolve(browserFactory({
            config,
            identities,
            fetchImpl,
            WebSocketImpl,
            signal: args.signal,
          }));
        }
        const browser = await browserPromise;
        if (!browser || typeof browser.observeRawStage !== 'function') refuse('浏览器会话缺少 observeRawStage');
        const raw = await browser.observeRawStage(plan, args.signal);
        exactKeys(raw, EXACT_RAW_STAGE_KEYS, `${definition.stageId}.raw`);
        const api = validateRawApi(config, definition, raw.api);
        const databaseSnapshots = validateStageDatabaseSnapshotPair(
          config,
          definition,
          nonempty(api.responseBody.requestId, `${definition.stageId}.authorityResponse.requestId`),
          raw.databaseSnapshots,
        );
        const actionExchange = validateActionExchange(
          definition,
          api.authorityReceipt,
          raw.actionExchange,
          api.responseBody,
        );
        const locatorReceipts = validateLocatorStates(config, definition, api.authorityReceipt, raw.locatorStates);
        const domResult = validateDomResultSnapshot(
          definition,
          api.authorityReceipt,
          raw.domResultSnapshot,
          raw.resultLocatorStates,
        );
        const assertions = validateUiProof(definition, api.authorityReceipt, raw.locatorStates, raw.uiProof, domResult);
        const screenshot = validateScreenshot(definition, raw.screenshotBytes);
        const trace = validateTrace(definition, api, actionExchange, raw.traceEvents);
        expectedStageIndex += 1;
        return {
          actionExchange,
          apiExchange: {
            method: api.method,
            requestId: api.requestId,
            responseBody: api.responseBody,
            responseBodyRaw: api.responseBodyRaw,
            status: api.status,
            url: api.url,
          },
          assertions,
          authorityReceipt: api.authorityReceipt,
          databaseSnapshots,
          domResultSnapshot: domResult.snapshot,
          locatorReceipts,
          screenshotBytes: screenshot.bytes,
          screenshotMetadata: { width: screenshot.width, height: screenshot.height },
          stageId: definition.stageId,
          trace,
        };
      } catch (error) {
        poisoned = true;
        if (error instanceof Error && error.message.startsWith('run004 浏览器观察器拒绝：')) throw error;
        refuse(error instanceof Error ? error.message : String(error));
      }
    },
  };
  return Object.freeze(runtime);
}

export function createRun004DocqaBrowserRuntime(options = {}) {
  if ('browserFactory' in options || 'testOnlyAllowUnregisteredConfig' in options
    || 'fetchImpl' in options || 'WebSocketImpl' in options) {
    refuse('生产 runtime 禁止注入测试浏览器、网络实现或绕过信任配置');
  }
  return createBrowserRuntime({
    ...options,
    browserFactory: createNativeCdpBrowser,
    testOnlyAllowUnregisteredConfig: false,
    fetchImpl: globalThis.fetch,
    WebSocketImpl: globalThis.WebSocket,
  });
}

export function createRun004DocqaBrowserRuntimeForTest(options = {}) {
  assertTestSeamAllowed();
  return createBrowserRuntime({
    ...options,
    testOnlyAllowUnregisteredConfig: true,
  });
}

class NativeCdpClient {
  constructor(socket, target) {
    this.socket = socket;
    this.target = target;
    this.nextId = 1;
    this.pending = new Map();
    this.events = [];
    this.waiters = [];
    this.listeners = new Set();
    socket.addEventListener('message', (message) => this.onMessage(message));
    socket.addEventListener('close', () => {
      const error = new Error('CDP 连接提前关闭');
      for (const pending of this.pending.values()) pending.reject(error);
      this.pending.clear();
    });
  }

  onMessage(message) {
    let payload;
    try {
      payload = JSON.parse(String(message.data));
    } catch {
      return;
    }
    if (payload.id) {
      const pending = this.pending.get(payload.id);
      if (!pending) return;
      this.pending.delete(payload.id);
      if (payload.error) pending.reject(new Error(payload.error.message || 'CDP command failed'));
      else pending.resolve(payload.result || {});
      return;
    }
    if (!payload.method) return;
    const event = { method: payload.method, params: payload.params || {}, at: new Date().toISOString() };
    this.events.push(event);
    for (const listener of [...this.listeners]) listener(event);
    for (const waiter of [...this.waiters]) {
      if (waiter.predicate(event)) {
        this.waiters.splice(this.waiters.indexOf(waiter), 1);
        waiter.resolve(event);
      }
    }
  }

  send(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }

  waitFor(predicate, timeoutMs, signal) {
    return new Promise((resolve, reject) => {
      const waiter = { predicate, resolve: finish(resolve), reject: finish(reject) };
      const timeout = setTimeout(() => waiter.reject(new Error('等待 CDP 事件超时')), timeoutMs);
      const onAbort = () => waiter.reject(new Error('观察已取消'));
      signal?.addEventListener('abort', onAbort, { once: true });
      const client = this;
      function finish(callback) {
        return (value) => {
          clearTimeout(timeout);
          signal?.removeEventListener('abort', onAbort);
          const index = client.waiters.indexOf(waiter);
          if (index >= 0) client.waiters.splice(index, 1);
          callback(value);
        };
      }
      this.waiters.push(waiter);
    });
  }

  async evaluate(expression) {
    const result = await this.send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
      userGesture: true,
    });
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.text || '页面脚本执行失败');
    return result.result?.value;
  }

  subscribe(listener) {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }
}

function domExpression(testId, operation, value = null) {
  return `(() => {
    const testId = ${JSON.stringify(testId)};
    const nodes = [...document.querySelectorAll('[data-testid]')].filter((node) => node.getAttribute('data-testid') === testId);
    const visible = (node) => {
      const style = getComputedStyle(node);
      const rect = node.getBoundingClientRect();
      return style.visibility !== 'hidden' && style.display !== 'none' && rect.width > 0 && rect.height > 0;
    };
    if (${JSON.stringify(operation)} === 'state') {
      const node = nodes[0];
      return {
        testId,
        count: nodes.length,
        visible: Boolean(node && visible(node)),
        enabled: Boolean(node && !node.disabled && node.getAttribute('aria-disabled') !== 'true'),
        text: node ? String(node.innerText || node.textContent || node.value || '') : '',
      };
    }
    if (nodes.length !== 1 || !visible(nodes[0])) throw new Error('locator-not-unique-visible:' + testId);
    const node = nodes[0];
    if (${JSON.stringify(operation)} === 'click') {
      if (node.disabled || node.getAttribute('aria-disabled') === 'true') throw new Error('locator-disabled:' + testId);
      node.click();
      return { clicked: true, testId };
    }
    if (${JSON.stringify(operation)} === 'type') {
      const next = ${JSON.stringify(value)};
      const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), 'value')?.set;
      if (setter) setter.call(node, next); else node.value = next;
      node.dispatchEvent(new Event('input', { bubbles: true }));
      node.dispatchEvent(new Event('change', { bubbles: true }));
      return { typed: true, testId, value: next };
    }
    throw new Error('unsupported-operation');
  })()`;
}

async function queryLocator(client, testId) {
  return client.evaluate(domExpression(testId, 'state'));
}

async function clickLocator(client, testId) {
  return client.evaluate(domExpression(testId, 'click'));
}

async function clickLocatorWithLabAction(
  client,
  testId,
  plan,
  uiActionId,
  authorizedExpiresAtMs = null,
) {
  const expiresAtMs = authorizedExpiresAtMs ?? (Date.now() + plan.definition.timeoutMs);
  const expression = `(() => {
    const testId = ${JSON.stringify(testId)};
    const nodes = [...document.querySelectorAll('[data-testid]')]
      .filter((node) => node.getAttribute('data-testid') === testId);
    const visible = (node) => {
      const style = getComputedStyle(node);
      const rect = node.getBoundingClientRect();
      return style.visibility !== 'hidden' && style.display !== 'none' && rect.width > 0 && rect.height > 0;
    };
    if (nodes.length !== 1 || !visible(nodes[0])) throw new Error('locator-not-unique-visible:' + testId);
    const node = nodes[0];
    if (node.disabled || node.getAttribute('aria-disabled') === 'true') throw new Error('locator-disabled:' + testId);
    node.setAttribute(${JSON.stringify(STAGE_ATTRIBUTE)}, ${JSON.stringify(plan.definition.stageId)});
    node.setAttribute(${JSON.stringify(UI_ACTION_ATTRIBUTE)}, ${JSON.stringify(uiActionId)});
    node.setAttribute(${JSON.stringify(ACTION_EXPIRES_ATTRIBUTE)}, ${JSON.stringify(String(expiresAtMs))});
    try {
      node.click();
    } finally {
      node.removeAttribute(${JSON.stringify(STAGE_ATTRIBUTE)});
      node.removeAttribute(${JSON.stringify(UI_ACTION_ATTRIBUTE)});
      node.removeAttribute(${JSON.stringify(ACTION_EXPIRES_ATTRIBUTE)});
    }
    return { clicked: true, testId };
  })()`;
  return client.evaluate(expression);
}

async function typeLocator(client, testId, value) {
  return client.evaluate(domExpression(testId, 'type', value));
}

async function waitForStageDomResult(client, plan, authorityReceipt, signal) {
  const document = authorityReceipt.document || {};
  const values = {
    clientId: plan.config.fixture.clientId,
    documentId: document.documentId,
    evidenceId: document.evidenceId,
    messageId: authorityReceipt.answerMessageId,
  };
  const resultTestId = RUN004_RESULT_LOCATOR_TEMPLATE.replace(
    '${stageId}',
    plan.definition.stageId,
  );
  const deadline = Date.now() + plan.definition.timeoutMs;
  let latest = null;
  while (Date.now() < deadline) {
    if (signal?.aborted) refuse(`${plan.definition.stageId} DOM 等待已取消`);
    const locatorStates = {};
    for (const field of plan.definition.requiredLocatorFields) {
      const testId = interpolate(RUN004_LOCATOR_TEMPLATES[field], values, field);
      locatorStates[field] = await queryLocator(client, testId);
    }
    const resultLocatorStates = {
      stage_result_testid: await queryLocator(client, resultTestId),
    };
    latest = { locatorStates, resultLocatorStates, resultTestId };
    const requiredVisible = Object.values(locatorStates)
      .every((state) => state.count === 1 && state.visible === true);
    const resultState = resultLocatorStates.stage_result_testid;
    const stableIds = [
      plan.definition.stageId,
      document.documentId,
      document.evidenceId,
      authorityReceipt.answerMessageId,
      authorityReceipt.commandId,
    ].filter(Boolean);
    let complete = requiredVisible
      && resultState.count === 1
      && resultState.visible === true
      && stableIds.some((value) => resultState.text.includes(value));
    if (complete && plan.definition.receiptKind.endsWith('ANSWER')) {
      const answer = locatorStates.answer_message_testid?.text || '';
      complete = EXPECTED_ANSWER_PARTS[plan.definition.documentRole]
        .every((part) => answer.includes(part));
    }
    if (complete && plan.definition.receiptKind === 'V1_REVOKED_CITATION') {
      complete = resultState.text.includes('撤销')
        && locatorStates.citation_open_testid?.enabled === false;
    }
    if (complete) return latest;
    await pause(100);
  }
  refuse(`${plan.definition.stageId} 真实界面没有在时限内呈现完整业务结果`);
}

async function waitForSocketOpen(socket, signal) {
  if (socket.readyState === 1) return;
  await new Promise((resolve, reject) => {
    const done = (callback) => (event) => {
      socket.removeEventListener('open', onOpen);
      socket.removeEventListener('error', onError);
      signal?.removeEventListener('abort', onAbort);
      callback(event);
    };
    const onOpen = done(resolve);
    const onError = done(() => reject(new Error('CDP WebSocket 连接失败')));
    const onAbort = done(() => reject(new Error('CDP 连接已取消')));
    socket.addEventListener('open', onOpen, { once: true });
    socket.addEventListener('error', onError, { once: true });
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

function knownValues(plan) {
  const bindings = plan.knownAuthorityBindings;
  const role = plan.definition.documentRole;
  const document = role === 'V1' ? bindings.v1
    : role === 'V1_REVOKED' ? bindings.v1Revoked
      : role === 'V1_RESTORED' ? bindings.v1Restored
        : role === 'V2' ? bindings.v2 : null;
  const answerKey = role === 'V1_RESTORED' ? 'v1Restored' : role === 'V2' ? 'v2' : 'v1';
  return {
    clientId: plan.config.fixture.clientId,
    documentId: document?.documentId,
    evidenceId: document?.evidenceId,
    messageId: bindings.answers?.[answerKey],
  };
}

function canonicalBusinessRequest(plan, request) {
  const values = knownValues(plan);
  let parsed;
  try {
    parsed = new URL(String(request?.url || ''));
  } catch {
    return false;
  }
  if (parsed.origin !== new URL(plan.config.backendBase).origin) return false;
  const method = String(request?.method || '').toUpperCase();
  const client = encodeURIComponent(values.clientId || '');
  const document = encodeURIComponent(values.documentId || '');
  const path = parsed.pathname;
  const stageId = plan.definition.stageId;
  if (stageId === 'DOCQA-LC-S02-IMPORT-V1'
    || stageId === 'DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2') {
    return method === 'POST' && path === '/api/v1/imports';
  }
  if (stageId === 'DOCQA-LC-S06-SEND-V1-QUESTION'
    || stageId === 'DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION'
    || stageId === 'DOCQA-LC-S23-SEND-V2-QUESTION') {
    return method === 'POST'
      && path === `/api/v1/clients/${client}/workspace/chat/start`;
  }
  if (stageId === 'DOCQA-LC-S05-ATTACH-V1'
    || stageId === 'DOCQA-LC-S15-ATTACH-RESTORED-V1'
    || stageId === 'DOCQA-LC-S22-ATTACH-V2') {
    return method === 'POST'
      && path === `/api/v1/clients/${client}/workspace/working-documents/authorize`;
  }
  if (stageId === 'DOCQA-LC-S10-CONFIRM-V1-REVOKE') {
    return Boolean(document) && method === 'DELETE'
      && path === `/api/v1/clients/${client}/documents/${document}`;
  }
  if (stageId === 'DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1') {
    return method === 'GET'
      && path === `/api/v1/clients/${client}/documents/recoverable`;
  }
  if (stageId === 'DOCQA-LC-S13-RESTORE-V1') {
    return Boolean(document) && method === 'POST'
      && path === `/api/v1/clients/${client}/documents/${document}/restore`;
  }
  if (new Set([
    'DOCQA-LC-S04-OPEN-V1-ORIGINAL',
    'DOCQA-LC-S08-OPEN-V1-CITATION',
    'DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION',
    'DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL',
    'DOCQA-LC-S25-OPEN-V2-CITATION',
    'DOCQA-LC-S26-OPEN-V2-ORIGINAL',
  ]).has(stageId)) {
    return Boolean(document) && method === 'GET'
      && path === `/api/v1/clients/${client}/documents/${document}/authorized-content`;
  }
  return false;
}

function fetchHeadersWithObservationPermit(request, plan, permit, uiActionId) {
  const sourceHeaders = request.headers || {};
  const headerValue = (name) => {
    const entry = Object.entries(sourceHeaders)
      .find(([candidate]) => candidate.toLowerCase() === name.toLowerCase());
    return entry ? String(entry[1]) : null;
  };
  if (
    headerValue(STAGE_HEADER) !== plan.definition.stageId
    || headerValue(UI_ACTION_HEADER) !== uiActionId
    || headerValue(OBSERVATION_PERMIT_HEADER) !== null
  ) {
    refuse(`${plan.definition.stageId} 业务请求没有携带真实点击处理器的一次性动作标记`);
  }
  const headers = Object.entries(sourceHeaders)
    .filter(([name]) => !new Set([
      OBSERVATION_PERMIT_HEADER.toLowerCase(),
      UI_ACTION_HEADER.toLowerCase(),
      STAGE_HEADER.toLowerCase(),
    ]).has(name.toLowerCase()))
    .map(([name, value]) => ({ name, value: String(value) }));
  headers.push(
    { name: OBSERVATION_PERMIT_HEADER, value: permit.observationPermit },
    { name: UI_ACTION_HEADER, value: uiActionId },
    { name: STAGE_HEADER, value: plan.definition.stageId },
  );
  return headers;
}

function requestCarriesExactUiAction(request, plan, uiActionId) {
  const headers = request?.headers || {};
  const value = (name) => {
    const entry = Object.entries(headers)
      .find(([candidate]) => candidate.toLowerCase() === name.toLowerCase());
    return entry ? String(entry[1]) : null;
  };
  return value(STAGE_HEADER) === plan.definition.stageId
    && value(UI_ACTION_HEADER) === uiActionId
    && value(OBSERVATION_PERMIT_HEADER) === null;
}

function renderKnownLocator(field, values) {
  const template = RUN004_LOCATOR_TEMPLATES[field];
  if (!template) refuse(`未知 locator 字段 ${field}`);
  try {
    return interpolate(template, values, field);
  } catch {
    return null;
  }
}

async function performNativeAction(
  client,
  plan,
  signal,
  traceEvents,
  labUiActionId = null,
  labUiActionExpiresAtMs = null,
) {
  const values = knownValues(plan);
  const action = plan.action;
  const record = (name, data = {}) => traceEvents.push({ name, at: new Date().toISOString(), ...data });
  if (action.type === 'wait') {
    record('ui-wait-started');
    return;
  }
  if (action.type === 'click') {
    const testId = renderKnownLocator(action.field, values);
    if (!testId) refuse(`${plan.definition.stageId} 动作前缺少服务器已捕获动态编号`);
    if (labUiActionId) {
      await clickLocatorWithLabAction(
        client,
        testId,
        plan,
        labUiActionId,
        labUiActionExpiresAtMs,
      );
    } else {
      await clickLocator(client, testId);
    }
    record('ui-click', { testId });
    return;
  }
  if (action.type === 'question') {
    const inputId = renderKnownLocator(action.inputField, values);
    const sendId = renderKnownLocator(action.sendField, values);
    await typeLocator(client, inputId, plan.question);
    if (labUiActionId) {
      await clickLocatorWithLabAction(
        client,
        sendId,
        plan,
        labUiActionId,
        labUiActionExpiresAtMs,
      );
    } else {
      await clickLocator(client, sendId);
    }
    record('ui-question-submit', { inputTestId: inputId, sendTestId: sendId, question: plan.question });
    return;
  }
  if (action.type === 'trash') {
    const openId = RUN004_LOCATOR_TEMPLATES.document_trash_open_testid;
    if (labUiActionId) {
      await clickLocatorWithLabAction(
        client,
        openId,
        plan,
        labUiActionId,
        labUiActionExpiresAtMs,
      );
    } else {
      await clickLocator(client, openId);
    }
    record('ui-trash-open', { testId: openId });
    return;
  }
  if (action.type === 'import') {
    const triggerId = renderKnownLocator(action.field, values);
    if (labUiActionId) {
      await clickLocatorWithLabAction(
        client,
        triggerId,
        plan,
        labUiActionId,
        labUiActionExpiresAtMs,
      );
    } else {
      await clickLocator(client, triggerId);
    }
    // Electron uses dialog.showOpenDialog rather than an HTML file input, so
    // A browser file-chooser CDP event can never authoritatively drive this action.
    // In LAB only, the real click carries a one-time binding to the main
    // process, which resolves the exact immutable fixture from the signed
    // execution permit.  The subsequent import API remains server-captured.
    record('ui-lab-signed-fixture-selection', { testId: triggerId, filePath: plan.fixturePath });
    if (action.continueField) {
      const continueId = renderKnownLocator(action.continueField, values);
      await clickLocator(client, continueId);
      record('ui-click', { testId: continueId });
    }
    return;
  }
  refuse(`${plan.definition.stageId} 未知浏览器动作`);
}

export async function performNativeActionForTest(
  client,
  plan,
  labUiActionId = null,
  labUiActionExpiresAtMs = null,
) {
  const traceEvents = [];
  await performNativeAction(
    client,
    plan,
    new AbortController().signal,
    traceEvents,
    labUiActionId,
    labUiActionExpiresAtMs,
  );
  return traceEvents;
}

async function responseBodyFor(client, event, signal, timeoutMs) {
  const requestId = event.params.requestId;
  const response = event.params.response || {};
  const alreadyFinished = client.events.some((item) => item.method === 'Network.loadingFinished'
    && item.params.requestId === requestId);
  if (!alreadyFinished) {
    await client.waitFor(
      (item) => item.method === 'Network.loadingFinished' && item.params.requestId === requestId,
      timeoutMs,
      signal,
    );
  }
  const body = await client.send('Network.getResponseBody', { requestId });
  const raw = body.base64Encoded
    ? Buffer.from(body.body || '', 'base64').toString('utf8')
    : String(body.body || '');
  return {
    method: event.params.type === 'Preflight' ? 'OPTIONS' : null,
    url: String(response.url || ''),
    status: Number(response.status),
    requestId,
    responseBodyRaw: raw,
  };
}

function responseHeader(response, name) {
  const headers = response?.headers;
  if (!headers || Array.isArray(headers) || typeof headers !== 'object') return '';
  const matches = Object.entries(headers)
    .filter(([key]) => key.toLowerCase() === name.toLowerCase())
    .map(([, value]) => String(value || '').trim())
    .filter(Boolean);
  return matches.length === 1 ? matches[0] : '';
}

async function issueNextObservationPermit(client, plan) {
  const url = `${plan.config.backendBase}/api/v1/lab/docqa-stage-observation-permits/next`;
  const expression = `fetch(${JSON.stringify(url)}, {method:"POST",cache:"no-store",headers:{"accept":"application/json"}})`
    + '.then(async response => ({status: response.status, body: await response.text()}))';
  const evaluated = await client.send('Runtime.evaluate', {
    expression,
    awaitPromise: true,
    returnByValue: true,
  });
  const result = evaluated?.result?.value;
  if (!result || result.status !== 200) refuse(`${plan.definition.stageId} 无法领取服务器下一阶段许可`);
  let permit;
  try {
    permit = JSON.parse(result.body);
  } catch {
    refuse(`${plan.definition.stageId} 服务器阶段许可不是 JSON`);
  }
  exactKeys(permit, [
    'chainId',
    'contractId',
    'expiresAt',
    'observationPermit',
    'observationRequestId',
    'runtimeRunId',
    'stageId',
    'stageOrdinal',
  ], `${plan.definition.stageId}.observationPermit`);
  if (permit.contractId !== OBSERVATION_PERMIT_CONTRACT_ID
    || permit.chainId !== RUN004_CHAIN_ID
    || permit.runtimeRunId !== plan.config.permit.payload.runtimeRunId
    || permit.stageId !== plan.definition.stageId
    || permit.stageOrdinal !== plan.definition.ordinal) {
    refuse(`${plan.definition.stageId} 服务器阶段许可与冻结运行或顺序不一致`);
  }
  nonempty(permit.observationRequestId, `${plan.definition.stageId}.observationRequestId`);
  nonempty(permit.observationPermit, `${plan.definition.stageId}.observationPermit.token`);
  const expiresAt = Date.parse(permit.expiresAt);
  if (!Number.isFinite(expiresAt) || expiresAt <= Date.now()) {
    refuse(`${plan.definition.stageId} 服务器阶段许可已过期`);
  }
  return Object.freeze(permit);
}

async function requestAuthorityApi(client, plan, observationPermit) {
  const permit = nonempty(observationPermit, `${plan.definition.stageId}.observationPermit`);
  const url = `${plan.config.backendBase}/api/v1/lab/docqa-stage-authority/${encodeURIComponent(plan.definition.stageId)}`
    + `?observationPermit=${encodeURIComponent(permit)}`;
  const expression = `fetch(${JSON.stringify(url)}, {method:"GET",cache:"no-store",headers:{"accept":"application/json"}})`
    + '.then(async response => ({status: response.status, body: await response.text()}))';
  const evaluated = await client.send('Runtime.evaluate', {
    expression,
    awaitPromise: true,
    returnByValue: true,
  });
  return evaluated?.result?.value;
}

async function waitForAuthorityApi(client, plan, signal, eventStartIndex) {
  const deadline = Date.now() + plan.definition.timeoutMs;
  let cursor = eventStartIndex;
  while (Date.now() < deadline) {
    const remaining = Math.max(1, deadline - Date.now());
    const isCandidate = (item) => item.method === 'Network.responseReceived'
      && String(item.params.response?.url || '').startsWith(`${plan.config.backendBase}/`);
    const relativeIndex = client.events.slice(cursor).findIndex(isCandidate);
    let event;
    if (relativeIndex >= 0) {
      cursor += relativeIndex;
      event = client.events[cursor];
      cursor += 1;
    } else {
      event = await client.waitFor(isCandidate, remaining, signal);
      const absoluteIndex = client.events.indexOf(event);
      cursor = absoluteIndex >= 0 ? absoluteIndex + 1 : client.events.length;
    }
    let api;
    try {
      api = await responseBodyFor(client, event, signal, Math.max(1, deadline - Date.now()));
      const parsed = JSON.parse(api.responseBodyRaw);
      if (parsed?.authorityReceipt?.stageId !== plan.definition.stageId) continue;
    } catch {
      continue;
    }
    const request = client.events.findLast((item) => item.method === 'Network.requestWillBeSent'
      && item.params.requestId === api.requestId);
    api.method = String(request?.params?.request?.method || '').toUpperCase();
    return api;
  }
  refuse(`${plan.definition.stageId} 未观察到绑定本阶段的原始 API 权威回执`);
}

const pause = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

async function armCanonicalBusinessRequest(client, plan, permit, uiActionId, signal) {
  const matching = [];
  const backgroundContinuations = [];
  let actionStarted = false;
  let preActionMatch = false;
  let closed = false;
  const continuedMatchingRequestIds = new Set();
  await client.send('Fetch.enable', {
    patterns: [{ urlPattern: `${plan.config.backendBase}/*`, requestStage: 'Request' }],
  });
  const unsubscribe = client.subscribe((event) => {
    if (closed || event.method !== 'Fetch.requestPaused') return;
    const request = event.params.request || {};
    if (canonicalBusinessRequest(plan, request)
      && requestCarriesExactUiAction(request, plan, uiActionId)) {
      if (!actionStarted) preActionMatch = true;
      matching.push(event);
      return;
    }
    backgroundContinuations.push(
      client.send('Fetch.continueRequest', { requestId: event.params.requestId }),
    );
  });

  async function continueHeldWithoutPermit() {
    const pending = matching.filter(
      (event) => !continuedMatchingRequestIds.has(event.params.requestId),
    );
    pending.forEach((event) => continuedMatchingRequestIds.add(event.params.requestId));
    await Promise.allSettled(pending.map((event) => client.send(
      'Fetch.continueRequest',
      { requestId: event.params.requestId },
    )));
  }

  return {
    beginAction() {
      actionStarted = true;
    },
    async releaseSingle() {
      const deadline = Date.now() + plan.definition.timeoutMs;
      while (matching.length === 0 && Date.now() < deadline) {
        if (signal?.aborted) refuse(`${plan.definition.stageId} 观察已取消`);
        await pause(10);
      }
      // Let requests emitted by the same UI action reach the interception
      // boundary before selecting the one authoritative exchange.
      await pause(75);
      if (preActionMatch || matching.length !== 1) {
        await continueHeldWithoutPermit();
        refuse(`${plan.definition.stageId} UI 动作没有产生唯一、动作后、精确匹配的业务请求`);
      }
      const event = matching[0];
      const networkRequestId = nonempty(
        event.params.networkId,
        `${plan.definition.stageId}.networkRequestId`,
      );
      continuedMatchingRequestIds.add(event.params.requestId);
      await client.send('Fetch.continueRequest', {
        requestId: event.params.requestId,
        headers: fetchHeadersWithObservationPermit(
          event.params.request || {},
          plan,
          permit,
          uiActionId,
        ),
      });
      return networkRequestId;
    },
    async finish() {
      await pause(75);
      if (matching.length !== 1) {
        await continueHeldWithoutPermit();
        refuse(`${plan.definition.stageId} 同一动作产生了多个权威候选请求`);
      }
    },
    async close() {
      closed = true;
      unsubscribe();
      await continueHeldWithoutPermit();
      await Promise.allSettled(backgroundContinuations);
      await client.send('Fetch.disable');
    },
  };
}

export function canonicalBusinessRequestForTest(plan, request) {
  assertTestSeamAllowed();
  return canonicalBusinessRequest(plan, request);
}

export function fetchHeadersWithObservationPermitForTest(request, plan, permit, uiActionId) {
  assertTestSeamAllowed();
  return fetchHeadersWithObservationPermit(request, plan, permit, uiActionId);
}

export async function armCanonicalBusinessRequestForTest(
  client,
  plan,
  permit,
  uiActionId,
  signal,
) {
  assertTestSeamAllowed();
  return armCanonicalBusinessRequest(client, plan, permit, uiActionId, signal);
}

const ELECTRON_OPEN_RECEIPT_KEYS = new Set([
  'contract',
  'opened',
  'requestedPath',
  'openedPath',
  'contentSha256',
  'sizeBytes',
  'modifiedAtMs',
  'integrityStable',
  'authorityReceiptId',
  'authorityGeneratedAt',
  'purpose',
  'clientId',
  'documentId',
  'answerMessageId',
  'citationId',
  'evidenceId',
  'knowledgeDocumentId',
  'v2DocumentId',
  'versionNumber',
  'expectedContentSha256',
  'labObservationRequestId',
  'labActionResponseSha256',
  'labActionMethod',
  'labActionCanonicalPath',
  'labActionStatus',
  'errorCode',
  'errorMessage',
]);

function validateElectronOpenReceipt(plan, permit, rawReceipt) {
  const stageId = plan.definition.stageId;
  if (!ELECTRON_OPEN_STAGES.has(stageId)) refuse(`${stageId} 不是 Electron 原文观察阶段`);
  const receipt = plainObject(rawReceipt, `${stageId}.electronOpenReceipt`);
  const unknownKeys = Object.keys(receipt).filter((key) => !ELECTRON_OPEN_RECEIPT_KEYS.has(key));
  if (unknownKeys.length) refuse(`${stageId} Electron 原文回执出现未声明字段 ${unknownKeys.join(',')}`);
  const values = knownValues(plan);
  const isCitation = stageId.includes('CITATION');
  const expectedPath = `/api/v1/clients/${encodeURIComponent(values.clientId)}/documents/`
    + `${encodeURIComponent(values.documentId || '')}/authorized-content`;
  if (receipt.contract !== 'exact-file-open-receipt-v1'
    || receipt.opened !== true
    || receipt.integrityStable !== true
    || receipt.requestedPath !== ''
    || receipt.openedPath !== '') {
    refuse(`${stageId} Electron 没有返回成功且不泄露路径的精确打开回执`);
  }
  if (!/^[a-f0-9]{64}$/.test(String(receipt.contentSha256 || ''))
    || receipt.expectedContentSha256 !== receipt.contentSha256
    || !Number.isSafeInteger(receipt.sizeBytes) || receipt.sizeBytes < 0
    || typeof receipt.modifiedAtMs !== 'number' || !Number.isFinite(receipt.modifiedAtMs)) {
    refuse(`${stageId} Electron 打开内容指纹或文件快照元数据无效`);
  }
  if (receipt.labObservationRequestId !== permit.observationRequestId
    || !/^[a-f0-9]{64}$/.test(String(receipt.labActionResponseSha256 || ''))
    || receipt.labActionMethod !== 'GET'
    || receipt.labActionCanonicalPath !== expectedPath
    || !Number.isInteger(receipt.labActionStatus)
    || receipt.labActionStatus < 200
    || receipt.labActionStatus >= 300) {
    refuse(`${stageId} Electron 主进程业务请求没有绑定当前服务器观察许可`);
  }
  if (receipt.clientId !== values.clientId
    || receipt.documentId !== values.documentId
    || receipt.purpose !== (isCitation ? 'citation' : 'original_open')
    || !nonempty(receipt.authorityReceiptId, `${stageId}.authorityReceiptId`)
    || !nonempty(receipt.authorityGeneratedAt, `${stageId}.authorityGeneratedAt`)) {
    refuse(`${stageId} Electron 打开回执与冻结客户、文档或用途不一致`);
  }
  if (isCitation) {
    if (receipt.answerMessageId !== values.messageId
      || receipt.evidenceId !== values.evidenceId
      || !nonempty(receipt.citationId, `${stageId}.citationId`)
      || !nonempty(receipt.knowledgeDocumentId, `${stageId}.knowledgeDocumentId`)
      || !nonempty(receipt.v2DocumentId, `${stageId}.v2DocumentId`)) {
      refuse(`${stageId} Electron 引用回执缺少回答、引用或证据稳定编号`);
    }
  } else if (receipt.answerMessageId !== null
    || receipt.citationId !== null
    || receipt.evidenceId !== null) {
    refuse(`${stageId} 原件打开回执夹带了引用专属身份`);
  }
  return {
    method: 'GET',
    url: `${plan.config.backendBase}${expectedPath}`,
    status: receipt.labActionStatus,
    requestId: receipt.labObservationRequestId,
    responseBodyRaw: null,
    responseSha256: receipt.labActionResponseSha256,
  };
}

async function prepareElectronOpenObservation(client, plan, permit, uiActionId, signal) {
  const stageId = plan.definition.stageId;
  if (!ELECTRON_OPEN_STAGES.has(stageId)) refuse(`${stageId} 不能启动 Electron 原文观察`);
  const armRequest = {
    contract: ELECTRON_OPEN_OBSERVATION_CONTRACT,
    stageId,
    observationPermit: permit.observationPermit,
    observationRequestId: permit.observationRequestId,
    uiActionId,
    expiresAt: permit.expiresAt,
  };
  const armResult = await client.evaluate(
    `window.yiyuWorkbench.armDocqaLabObservation(${JSON.stringify(armRequest)})`,
  );
  if (armResult?.contract !== ELECTRON_OPEN_OBSERVATION_CONTRACT
    || armResult?.armed !== true
    || armResult?.stageId !== stageId
    || armResult?.observationRequestId !== permit.observationRequestId
    || armResult?.expiresAt !== permit.expiresAt) {
    refuse(`${stageId} Electron 主进程拒绝或错绑观察许可`);
  }
  const listenerKey = `lab-open-${randomUUID()}`;
  const installed = await client.evaluate(`(() => {
    const key = ${JSON.stringify(listenerKey)};
    const rootKey = '__YIYU_DOCQA_LAB_OPEN_OBSERVATIONS__';
    const root = window[rootKey] || (window[rootKey] = Object.create(null));
    if (root[key]) return false;
    const state = { count: 0, receipt: null };
    state.handler = (event) => {
      state.count += 1;
      if (state.count === 1) state.receipt = event.detail;
    };
    root[key] = state;
    window.addEventListener('yiyu:exact-file-open-receipt', state.handler);
    return true;
  })()`);
  if (installed !== true) refuse(`${stageId} 无法安装唯一 Electron 打开回执监听器`);
  let closed = false;
  const close = async () => {
    if (closed) return;
    closed = true;
    await client.evaluate(`(() => {
      const root = window.__YIYU_DOCQA_LAB_OPEN_OBSERVATIONS__;
      const state = root && root[${JSON.stringify(listenerKey)}];
      if (!state) return true;
      window.removeEventListener('yiyu:exact-file-open-receipt', state.handler);
      delete root[${JSON.stringify(listenerKey)}];
      return true;
    })()`).catch(() => {});
  };
  return {
    async wait() {
      const deadline = Date.now() + plan.definition.timeoutMs;
      while (Date.now() < deadline) {
        if (signal?.aborted) refuse(`${stageId} Electron 打开观察已取消`);
        const state = await client.evaluate(`(() => {
          const item = window.__YIYU_DOCQA_LAB_OPEN_OBSERVATIONS__?.[${JSON.stringify(listenerKey)}];
          return item ? { count: item.count, receipt: item.receipt } : null;
        })()`);
        if (state?.count > 0) {
          await new Promise((resolve) => setTimeout(resolve, 50));
          const settled = await client.evaluate(`(() => {
            const item = window.__YIYU_DOCQA_LAB_OPEN_OBSERVATIONS__?.[${JSON.stringify(listenerKey)}];
            return item ? { count: item.count, receipt: item.receipt } : null;
          })()`);
          if (settled?.count !== 1) refuse(`${stageId} 一次真实点击产生了多个 Electron 打开回执`);
          return settled.receipt;
        }
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
      refuse(`${stageId} UI 点击后没有收到 Electron 精确打开回执`);
    },
    close,
  };
}

async function prepareElectronImportSelection(client, plan, permit, uiActionId) {
  const stageId = plan.definition.stageId;
  if (plan.action.type !== 'import') refuse(`${stageId} 不能启动 Electron 导入选择观察`);
  const armRequest = {
    contract: ELECTRON_IMPORT_SELECTION_CONTRACT,
    stageId,
    observationPermit: permit.observationPermit,
    observationRequestId: permit.observationRequestId,
    uiActionId,
    expiresAt: permit.expiresAt,
  };
  const armResult = await client.evaluate(
    `window.yiyuWorkbench.armDocqaLabImportSelection(${JSON.stringify(armRequest)})`,
  );
  if (armResult?.contract !== ELECTRON_IMPORT_SELECTION_CONTRACT
    || armResult?.armed !== true
    || armResult?.stageId !== stageId
    || armResult?.observationRequestId !== permit.observationRequestId
    || armResult?.expiresAt !== permit.expiresAt) {
    refuse(`${stageId} Electron 主进程拒绝或错绑导入选择许可`);
  }
  const expiresAtMs = Date.parse(armResult.expiresAt);
  if (!Number.isSafeInteger(expiresAtMs)) {
    refuse(`${stageId} Electron 主进程返回了无法验证的导入选择到期时间`);
  }
  return expiresAtMs;
}

export function validateElectronOpenReceiptForTest(plan, permit, rawReceipt) {
  assertTestSeamAllowed();
  return validateElectronOpenReceipt(plan, permit, rawReceipt);
}

async function waitForBusinessActionApi(
  client,
  plan,
  permit,
  signal,
  expectedNetworkRequestId,
) {
  if (!SERVER_CAPTURED_STAGES.has(plan.definition.stageId)) return null;
  const deadline = Date.now() + plan.definition.timeoutMs;
  while (Date.now() < deadline) {
    const isCandidate = (item) => item.method === 'Network.responseReceived'
      && item.params.requestId === expectedNetworkRequestId;
    const event = client.events.findLast(isCandidate)
      || await client.waitFor(isCandidate, Math.max(1, deadline - Date.now()), signal);
    const exchange = await responseBodyFor(client, event, signal, Math.max(1, deadline - Date.now()));
    const cdpRequestId = exchange.requestId;
    const serverRequestId = responseHeader(event.params.response, 'x-yiyu-lab-api-request-id');
    if (serverRequestId !== permit.observationRequestId) {
      refuse(`${plan.definition.stageId} 业务响应没有返回当前服务器观察编号`);
    }
    const request = client.events.findLast((item) => item.method === 'Network.requestWillBeSent'
      && item.params.requestId === cdpRequestId);
    exchange.method = String(request?.params?.request?.method || '').toUpperCase();
    if (!canonicalBusinessRequest(plan, request?.params?.request)) {
      refuse(`${plan.definition.stageId} CDP 响应没有绑定冻结的精确业务请求`);
    }
    exchange.requestId = serverRequestId;
    exchange.responseSha256 = sha256(Buffer.from(exchange.responseBodyRaw, 'utf8'));
    return exchange;
  }
  refuse(`${plan.definition.stageId} UI 动作后未观察到独立业务 API 响应`);
}

export async function createNativeCdpBrowser({
  config,
  identities,
  fetchImpl = globalThis.fetch,
  WebSocketImpl = globalThis.WebSocket,
  signal,
}) {
  if (typeof fetchImpl !== 'function' || typeof WebSocketImpl !== 'function') refuse('当前 Node 环境缺少 fetch/WebSocket CDP 能力');
  const response = await fetchImpl(`${config.cdpBase}/json/list`, { signal });
  if (!response.ok) refuse(`CDP target 列表返回 ${response.status}`);
  const targets = await response.json();
  if (!Array.isArray(targets)) refuse('CDP target 列表不是数组');
  const exactTargets = targets.filter((target) => target?.id === identities.runtime.payload.cdpTargetId
    && typeof target.url === 'string'
    && (target.url === config.frontendBase || target.url.startsWith(`${config.frontendBase}/`))
    && typeof target.webSocketDebuggerUrl === 'string');
  if (exactTargets.length !== 1) refuse('CDP 没有精确命中 runtime 身份绑定的唯一前台 target');
  const socket = new WebSocketImpl(exactTargets[0].webSocketDebuggerUrl);
  await waitForSocketOpen(socket, signal);
  const client = new NativeCdpClient(socket, exactTargets[0]);
  await Promise.all([
    client.send('Network.enable'),
    client.send('Page.enable'),
    client.send('Runtime.enable'),
    client.send('DOM.enable'),
  ]);
  return {
    async observeRawStage(plan, stageSignal) {
      const traceEvents = [{ name: 'stage-begin', stageId: plan.definition.stageId, at: new Date().toISOString() }];
      const permit = await issueNextObservationPermit(client, plan);
      const databaseBefore = captureStageDatabaseSnapshot(plan, permit, 'before');
      const requiresServerCapture = SERVER_CAPTURED_STAGES.has(plan.definition.stageId);
      let actionExchange = null;
      if (requiresServerCapture) {
        const uiActionId = `lab-ui-${randomUUID()}`;
        if (ELECTRON_OPEN_STAGES.has(plan.definition.stageId)) {
          const observation = await prepareElectronOpenObservation(
            client,
            plan,
            permit,
            uiActionId,
            stageSignal,
          );
          try {
            await performNativeAction(
              client,
              plan,
              stageSignal,
              traceEvents,
              uiActionId,
            );
            const receipt = await observation.wait();
            actionExchange = validateElectronOpenReceipt(plan, permit, receipt);
          } finally {
            await observation.close();
          }
        } else {
          let labUiActionExpiresAtMs = null;
          if (plan.action.type === 'import') {
            labUiActionExpiresAtMs = await prepareElectronImportSelection(
              client,
              plan,
              permit,
              uiActionId,
            );
          }
          const interception = await armCanonicalBusinessRequest(
            client,
            plan,
            permit,
            uiActionId,
            stageSignal,
          );
          try {
            interception.beginAction();
            await performNativeAction(
              client,
              plan,
              stageSignal,
              traceEvents,
              uiActionId,
              labUiActionExpiresAtMs,
            );
            const networkRequestId = await interception.releaseSingle();
            actionExchange = await waitForBusinessActionApi(
              client,
              plan,
              permit,
              stageSignal,
              networkRequestId,
            );
            await interception.finish();
          } finally {
            await interception.close();
          }
        }
      } else {
        await performNativeAction(client, plan, stageSignal, traceEvents);
      }
      if (actionExchange) {
        traceEvents.push({
          name: 'network-ui-action-response',
          requestId: actionExchange.requestId,
          url: actionExchange.url,
          status: actionExchange.status,
          responseSha256: actionExchange.responseSha256,
          at: new Date().toISOString(),
        });
      }
      let api = null;
      const authorityDeadline = Date.now() + plan.definition.timeoutMs;
      do {
        const authorityEventStartIndex = client.events.length;
        const result = await requestAuthorityApi(
          client,
          plan,
          permit.observationPermit,
        );
        if (result?.status >= 200 && result.status < 300) {
          api = await waitForAuthorityApi(
            client,
            plan,
            stageSignal,
            authorityEventStartIndex,
          );
          break;
        }
        if (plan.action.type !== 'wait' || result?.status !== 423) {
          refuse(`${plan.definition.stageId} 服务端权威读取没有成功`);
        }
        await pause(250);
      } while (Date.now() < authorityDeadline);
      if (!api) refuse(`${plan.definition.stageId} 等待业务状态达成超时`);
      const parsed = JSON.parse(api.responseBodyRaw);
      traceEvents.push({
        name: 'network-authority-receipt',
        requestId: api.requestId,
        url: api.url,
        status: api.status,
        responseSha256: sha256(Buffer.from(api.responseBodyRaw, 'utf8')),
        at: new Date().toISOString(),
      });
      const authorityReceipt = parsed.authorityReceipt;
      const databaseAfter = captureStageDatabaseSnapshot(plan, permit, 'after');
      const observedDom = await waitForStageDomResult(
        client,
        plan,
        authorityReceipt,
        stageSignal,
      );
      const { locatorStates, resultLocatorStates, resultTestId } = observedDom;
      for (const field of plan.definition.requiredLocatorFields) {
        traceEvents.push({
          name: 'ui-locator-snapshot',
          field,
          testId: locatorStates[field].testId,
          count: locatorStates[field].count,
          visible: locatorStates[field].visible,
          enabled: locatorStates[field].enabled,
          at: new Date().toISOString(),
        });
      }
      const domResultSnapshot = {
        kind: 'yiyu.run004-dom-result-snapshot.v1',
        stageId: plan.definition.stageId,
        capturedAt: new Date().toISOString(),
        resultLocatorStates,
      };
      traceEvents.push({
        name: 'ui-result-locator-snapshot',
        testId: resultTestId,
        count: resultLocatorStates.stage_result_testid.count,
        visible: resultLocatorStates.stage_result_testid.visible,
        enabled: resultLocatorStates.stage_result_testid.enabled,
        textSha256: sha256(Buffer.from(resultLocatorStates.stage_result_testid.text, 'utf8')),
        at: new Date().toISOString(),
      });
      const capture = await client.send('Page.captureScreenshot', { format: 'png', fromSurface: true });
      const screenshotBytes = Buffer.from(capture.data || '', 'base64');
      return {
        actionExchange,
        api,
        databaseSnapshots: {
          before: databaseBefore,
          after: databaseAfter,
        },
        domResultSnapshot,
        locatorStates,
        resultLocatorStates,
        screenshotBytes,
        traceEvents,
        uiProof: {
          kind: 'yiyu.run004-ui-stage-proof.v1',
          stageId: plan.definition.stageId,
          source: 'CDP_DOM_AND_NETWORK',
          actionPerformed: plan.action.type !== 'wait',
          observationPerformed: true,
          resultSnapshotSha256: sha256(Buffer.from(canonicalJson(domResultSnapshot), 'utf8')),
        },
      };
    },
  };
}
