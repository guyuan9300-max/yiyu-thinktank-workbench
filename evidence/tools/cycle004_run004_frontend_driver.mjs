import { createHash, createPublicKey, verify as verifySignature } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

// Trust boundary: this module only consumes a permit already authenticated by the
// isolated-lab launch authority. It independently binds that permit to the UI
// scope and refuses shared runtime coordinates before any CDP/network activity.
export const RUN004_ID = 'cycle004-run004';
export const RUN004_CHAIN_ID = 'CHAIN-P0-DOC-QA-001';
export const RUN004_SCOPE_KIND = 'yiyu.cycle004-run004-frontend-scope.v2';
export const RUN004_STAGE_STATUS = Object.freeze({
  NOT_STARTED: 'NOT_STARTED',
  RUNNING: 'RUNNING',
  PASS: 'PASS',
  FAIL: 'FAIL',
  BLOCKED: 'BLOCKED',
});

export const RUN004_LOCATOR_TEMPLATES = Object.freeze({
  client_row_testid: 'workspace-client-row-${clientId}',
  tools_tab_testid: 'workspace-tab-tools-${clientId}',
  setup_document_import_trigger_testid: 'workspace-setup-document-import-trigger-${clientId}',
  setup_continue_testid: 'workspace-setup-continue-${clientId}',
  document_import_trigger_testid: 'workspace-document-import-trigger-${clientId}',
  document_card_testid: 'workspace-document-card-${documentId}',
  document_attach_testid: 'workspace-document-attach-${documentId}',
  document_open_original_testid: 'workspace-document-open-original-${documentId}',
  document_delete_testid: 'workspace-document-delete-${documentId}',
  delete_confirm_testid: 'workspace-delete-confirm-${documentId}',
  chat_input_testid: 'workspace-chat-input-${clientId}',
  chat_send_testid: 'workspace-chat-send-${clientId}',
  answer_message_testid: 'workspace-message-${messageId}',
  citation_card_testid: 'workspace-citation-${messageId}-${evidenceId}',
  citation_open_testid: 'workspace-citation-open-${messageId}-${evidenceId}',
  document_trash_open_testid: 'client-document-trash-open',
  document_restore_testid: 'client-document-trash-restore-${documentId}',
});

const stage = (stageId, nameZh, timeoutMs, requiredLocatorFields, documentRole, receiptKind) => Object.freeze({
  stageId,
  nameZh,
  timeoutMs,
  requiredLocatorFields: Object.freeze(requiredLocatorFields),
  documentRole,
  receiptKind,
});

export const RUN004_STAGES = Object.freeze([
  stage('DOCQA-LC-S01-OPEN-CLIENT', '打开隔离客户', 20_000, ['client_row_testid'], 'NONE', 'CLIENT_OPEN'),
  stage('DOCQA-LC-S02-IMPORT-V1', '前台提交V1导入', 30_000, ['setup_document_import_trigger_testid', 'setup_continue_testid'], 'NONE', 'IMPORT_V1_COMMAND'),
  stage('DOCQA-LC-S03-WAIT-V1-ACTIVE', '等待V1权威激活并动态捕获编号', 120_000, ['document_card_testid'], 'V1', 'V1_ACTIVATION'),
  stage('DOCQA-LC-S04-OPEN-V1-ORIGINAL', '打开V1原文', 30_000, ['document_open_original_testid'], 'V1', 'V1_ORIGINAL_OPEN'),
  stage('DOCQA-LC-S05-ATTACH-V1', '将V1加入对话引用', 20_000, ['document_attach_testid'], 'V1', 'V1_ATTACH'),
  stage('DOCQA-LC-S06-SEND-V1-QUESTION', '发送V1问题', 30_000, ['chat_input_testid', 'chat_send_testid'], 'V1', 'V1_QUESTION'),
  stage('DOCQA-LC-S07-VERIFY-V1-ANSWER', '验证V1回答并捕获回答编号', 120_000, ['answer_message_testid'], 'V1', 'V1_ANSWER'),
  stage('DOCQA-LC-S08-OPEN-V1-CITATION', '打开V1引用', 30_000, ['citation_card_testid', 'citation_open_testid'], 'V1', 'V1_CITATION_OPEN'),
  stage('DOCQA-LC-S09-REQUEST-V1-REVOKE', '请求撤销V1', 20_000, ['document_delete_testid'], 'V1', 'V1_REVOKE_REQUEST'),
  stage('DOCQA-LC-S10-CONFIRM-V1-REVOKE', '确认撤销V1并捕获命令回执', 30_000, ['delete_confirm_testid'], 'V1_REVOKED', 'V1_REVOKE_COMMAND'),
  stage('DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED', '验证旧引用失效并显示原因', 30_000, ['citation_card_testid', 'citation_open_testid'], 'V1_REVOKED', 'V1_REVOKED_CITATION'),
  stage('DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1', '打开垃圾箱并定位V1', 30_000, ['document_trash_open_testid', 'document_restore_testid'], 'V1_REVOKED', 'V1_TRASH_LOCATE'),
  stage('DOCQA-LC-S13-RESTORE-V1', '提交V1恢复命令', 30_000, ['document_restore_testid'], 'V1_REVOKED', 'V1_RESTORE_COMMAND'),
  stage('DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE', '等待V1恢复激活并验证编号复用', 120_000, ['document_card_testid'], 'V1_RESTORED', 'V1_RESTORED_ACTIVATION'),
  stage('DOCQA-LC-S15-ATTACH-RESTORED-V1', '将恢复后的V1加入引用', 20_000, ['document_attach_testid'], 'V1_RESTORED', 'V1_RESTORED_ATTACH'),
  stage('DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION', '发送恢复后V1问题', 30_000, ['chat_input_testid', 'chat_send_testid'], 'V1_RESTORED', 'V1_RESTORED_QUESTION'),
  stage('DOCQA-LC-S17-VERIFY-RESTORED-V1-ANSWER', '验证恢复后V1回答', 120_000, ['answer_message_testid'], 'V1_RESTORED', 'V1_RESTORED_ANSWER'),
  stage('DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION', '打开恢复后V1引用', 30_000, ['citation_card_testid', 'citation_open_testid'], 'V1_RESTORED', 'V1_RESTORED_CITATION_OPEN'),
  stage('DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL', '打开恢复后V1原文', 30_000, ['document_open_original_testid'], 'V1_RESTORED', 'V1_RESTORED_ORIGINAL_OPEN'),
  stage('DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2', '提交同名改内容V2导入', 30_000, ['tools_tab_testid', 'document_import_trigger_testid'], 'NONE', 'IMPORT_V2_COMMAND'),
  stage('DOCQA-LC-S21-WAIT-V2-ACTIVE', '等待V2激活并动态捕获新编号', 120_000, ['document_card_testid'], 'V2', 'V2_ACTIVATION'),
  stage('DOCQA-LC-S22-ATTACH-V2', '将V2加入对话引用', 20_000, ['document_attach_testid'], 'V2', 'V2_ATTACH'),
  stage('DOCQA-LC-S23-SEND-V2-QUESTION', '发送V2问题', 30_000, ['chat_input_testid', 'chat_send_testid'], 'V2', 'V2_QUESTION'),
  stage('DOCQA-LC-S24-VERIFY-V2-ANSWER', '验证V2回答', 120_000, ['answer_message_testid'], 'V2', 'V2_ANSWER'),
  stage('DOCQA-LC-S25-OPEN-V2-CITATION', '打开V2引用并排除前身', 30_000, ['citation_card_testid', 'citation_open_testid'], 'V2', 'V2_CITATION_OPEN'),
  stage('DOCQA-LC-S26-OPEN-V2-ORIGINAL', '打开V2原文', 30_000, ['document_open_original_testid'], 'V2', 'V2_ORIGINAL_OPEN'),
]);

export function createRun004StaticValidationPlan({ createdAt = new Date().toISOString() } = {}) {
  return {
    schemaVersion: 2,
    kind: 'yiyu.cycle004-run004-frontend-static-validation-plan.v2',
    runId: RUN004_ID,
    chainId: RUN004_CHAIN_ID,
    status: 'NOT_EXECUTED',
    createdAt,
    permissionBound: false,
    runtimeClaims: false,
    locatorTemplates: RUN004_LOCATOR_TEMPLATES,
    stages: RUN004_STAGES.map((item, index) => ({
      ...item,
      ordinal: index + 1,
      status: RUN004_STAGE_STATUS.NOT_STARTED,
      screenshotReceipt: null,
      traceReceipt: null,
      apiReceipt: null,
    })),
    unresolvedRuntimeDependencies: [
      'SIGNED_ONE_TIME_PERMIT',
      'HASH_BOUND_STAGE_ADAPTER',
      'HASH_BOUND_SYNTHETIC_FILE_CHOOSER_PAYLOAD',
      'ISOLATED_FRONTEND_BACKEND_CDP_RUNTIME',
    ],
  };
}

const TRUSTED_SIGNING_KEY_ID = 'yiyu-lab-execution-ed25519-20260722-01';
const TRUSTED_PUBLIC_KEY_PEM = `-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAZYmKbQ8Tw2CaBtqTJ9g0Be3iIN+QU/8V/fbl0/mrj3c=
-----END PUBLIC KEY-----`;
const TRUSTED_PUBLIC_KEY_DER_SHA256 = '1a81ec472d635695026915952580a1f6c51cce8f76552f156b3e909f4bd70e23';
const TRUSTED_PERMIT_KEYS = Object.freeze([
  'allowedChain', 'allowedTier', 'backendPort', 'buildReceiptDigest', 'candidateGoReceiptPath',
  'candidateGoReceiptSha256', 'cloudBackendPort', 'cloudDataDir', 'evidenceDir', 'experimentId',
  'externalModelsEnabled', 'expiresAt', 'issuedAt', 'kind', 'lockedDomains', 'nonce',
  'programManifestPath', 'programManifestSha256', 'remoteWritesEnabled', 'rendererPort',
  'riskPolicyPath', 'riskPolicySha256', 'runNamespace', 'schemaVersion', 'signatureAlgorithm',
  'signatureBase64', 'signingKeyId', 'syntheticFixtureManifestPath', 'syntheticFixtureManifestSha256',
  'syntheticFixtureRoot', 'userAuthorizationReceiptPath', 'userAuthorizationReceiptSha256',
  'workbenchDataDir',
]);
const TRUSTED_CONFIGS = new WeakSet();

const FORBIDDEN_PORTS = new Set([4174, 47831, 8080, 9231]);
const FORBIDDEN_PATH_MARKERS = [
  '/Library/Application Support/YiyuThinkTankWorkbench',
  '/candidate-runtime-20260720',
  '/cycle004-run002',
  '/cycle004-run003',
];
const REQUIRED_ENV = [
  'YIYU_E2E_PERMIT_PATH',
  'YIYU_E2E_PERMIT_SHA256',
  'YIYU_E2E_SCOPE_MANIFEST',
  'YIYU_E2E_SCOPE_MANIFEST_SHA256',
  'YIYU_E2E_RUN_ID',
  'YIYU_E2E_SCOPE_ID',
  'YIYU_E2E_NONCE',
  'YIYU_E2E_EVIDENCE_DIR',
  'YIYU_E2E_DATABASE_PATH',
  'YIYU_FRONTEND_BASE',
  'YIYU_BACKEND_BASE',
  'YIYU_CDP_BASE',
];

const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');

function fail(message) {
  throw new Error(`run004 前台驱动拒绝启动：${message}`);
}

function requireString(value, label) {
  if (typeof value !== 'string' || !value.trim()) fail(`${label} 必须是非空字符串`);
  return value;
}

function requireSha256(value, label) {
  if (!/^[a-f0-9]{64}$/.test(value || '')) fail(`${label} 必须是 64 位小写 SHA-256`);
  return value;
}

function readHashBoundJson(filePath, expectedHash, label) {
  const absolute = path.resolve(requireString(filePath, `${label}路径`));
  if (!path.isAbsolute(filePath)) fail(`${label}路径必须是绝对路径`);
  const raw = fs.readFileSync(absolute);
  const actualHash = sha256(raw);
  if (actualHash !== requireSha256(expectedHash, `${label}摘要`)) {
    fail(`${label}摘要漂移：期望 ${expectedHash}，实际 ${actualHash}`);
  }
  let payload;
  try {
    payload = JSON.parse(raw.toString('utf8'));
  } catch {
    fail(`${label}不是有效 JSON`);
  }
  if (!payload || Array.isArray(payload) || typeof payload !== 'object') fail(`${label}根节点必须是对象`);
  return { path: absolute, sha256: actualHash, payload };
}

function exactLoopbackUrl(value, port, label) {
  const expected = `http://127.0.0.1:${port}`;
  if (value !== expected) fail(`${label}必须精确等于 ${expected}`);
  return expected;
}

function assertSafePort(value, label) {
  if (!Number.isInteger(value) || value < 1024 || value > 65535) fail(`${label}不是有效的非特权端口`);
  if (FORBIDDEN_PORTS.has(value)) fail(`${label}命中共享/保留端口 ${value}`);
}

function assertSafeRun004Path(value, label) {
  const absolute = path.resolve(requireString(value, label));
  if (!path.isAbsolute(value)) fail(`${label}必须是绝对路径`);
  if (!absolute.includes('cycle004-run004') && !absolute.includes('cycle004_run004')) {
    fail(`${label}没有包含 run004 隔离命名空间`);
  }
  for (const marker of FORBIDDEN_PATH_MARKERS) {
    if (absolute.includes(marker)) fail(`${label}命中共享或旧实验路径：${marker}`);
  }
  return absolute;
}

function assertInside(parent, child, label) {
  const relative = path.relative(parent, child);
  if (!relative || relative.startsWith('..') || path.isAbsolute(relative)) {
    fail(`${label}必须位于 ${parent} 内部且不能等于根目录`);
  }
}

function assertPlainObject(value, label) {
  if (!value || Array.isArray(value) || typeof value !== 'object') fail(`${label}必须是对象`);
  return value;
}

function canonicalJson(value) {
  if (value === null || typeof value === 'boolean' || typeof value === 'string') return JSON.stringify(value);
  if (typeof value === 'number' && Number.isFinite(value)) return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (!value || typeof value !== 'object') fail('签名内容包含不可序列化类型');
  return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(',')}}`;
}

function verifyTrustedPermitSignature(permit) {
  const keys = Object.keys(permit).sort();
  const expected = [...TRUSTED_PERMIT_KEYS].sort();
  if (JSON.stringify(keys) !== JSON.stringify(expected)) fail('真实执行许可字段集合不属于生产签名合同');
  if (permit.signingKeyId !== TRUSTED_SIGNING_KEY_ID || permit.signatureAlgorithm !== 'Ed25519') {
    fail('真实执行许可签发者或算法不属于生产信任根');
  }
  const key = createPublicKey(TRUSTED_PUBLIC_KEY_PEM);
  const fingerprint = sha256(key.export({ type: 'spki', format: 'der' }));
  if (fingerprint !== TRUSTED_PUBLIC_KEY_DER_SHA256) fail('内置生产信任根指纹漂移');
  const signature = Buffer.from(permit.signatureBase64 || '', 'base64');
  if (signature.length !== 64 || signature.toString('base64') !== permit.signatureBase64) {
    fail('真实执行许可签名编码无效');
  }
  const unsigned = { ...permit };
  delete unsigned.signatureBase64;
  const valid = verifySignature(null, Buffer.from(canonicalJson(unsigned), 'utf8'), key, signature);
  if (!valid) fail('真实执行许可 Ed25519 签名无效');
  return true;
}

function validateFixtureDocument(document, label) {
  const item = assertPlainObject(document, label);
  const exactKeys = ['contentSha256', 'fileName'];
  if (JSON.stringify(Object.keys(item).sort()) !== JSON.stringify(exactKeys)) {
    fail(`${label} 只能声明文件名与内容摘要；禁止预填 document/evidence/source/versionFamily 等权威编号`);
  }
  const normalized = {
    fileName: requireString(item.fileName, `${label}.fileName`),
    contentSha256: requireSha256(item.contentSha256, `${label}.contentSha256`),
  };
  return Object.freeze(normalized);
}

export function loadRun004FrontendDriverConfig(env = process.env, {
  now = new Date(),
  requireTrustedSignature = false,
} = {}) {
  for (const name of REQUIRED_ENV) requireString(env[name], name);
  if (env.YIYU_E2E_RUN_ID !== RUN004_ID) fail(`YIYU_E2E_RUN_ID 必须精确等于 ${RUN004_ID}`);

  const permitReceipt = readHashBoundJson(
    env.YIYU_E2E_PERMIT_PATH,
    env.YIYU_E2E_PERMIT_SHA256,
    '一次性执行许可',
  );
  const permit = permitReceipt.payload;
  if (permit.kind !== 'yiyu.lifecycle-lab-execution-permit.v1' || permit.schemaVersion !== 1) {
    fail('执行许可类型或版本不受支持');
  }
  if (permit.experimentId !== RUN004_ID || permit.runNamespace !== 'cycle004_run004') {
    fail('执行许可未绑定 cycle004-run004 命名空间');
  }
  if (permit.allowedTier !== 'T1' || permit.allowedChain !== RUN004_CHAIN_ID) {
    fail('执行许可不允许 run004 第一条纯合成黄金链');
  }
  if (permit.remoteWritesEnabled !== false || permit.externalModelsEnabled !== false) {
    fail('纯合成隔离链必须关闭远端写入和外部模型');
  }
  if (permit.signatureAlgorithm !== 'Ed25519' || !permit.signatureBase64 || !permit.signingKeyId) {
    fail('执行许可缺少 Ed25519 签名元数据；签名真实性仍须由实验室启动权威验证');
  }
  const trustedSignatureVerified = requireTrustedSignature ? verifyTrustedPermitSignature(permit) : false;
  if (permit.nonce !== env.YIYU_E2E_NONCE) fail('执行许可 nonce 与驱动输入不一致');
  const nowMs = now.getTime();
  if (!Number.isFinite(Date.parse(permit.issuedAt)) || !Number.isFinite(Date.parse(permit.expiresAt))) {
    fail('执行许可时间窗口无效');
  }
  if (nowMs < Date.parse(permit.issuedAt) || nowMs >= Date.parse(permit.expiresAt)) fail('执行许可尚未生效或已经过期');

  const scopeReceipt = readHashBoundJson(
    env.YIYU_E2E_SCOPE_MANIFEST,
    env.YIYU_E2E_SCOPE_MANIFEST_SHA256,
    '前台范围清单',
  );
  const scope = scopeReceipt.payload;
  if (scope.kind !== RUN004_SCOPE_KIND || scope.schemaVersion !== 1) fail('前台范围清单类型或版本不受支持');
  if (scope.authorizationState !== 'AUTHORIZED' || scope.approval?.livePreflightPassed !== true) {
    fail('前台范围尚未通过一次性实时预检');
  }
  if (scope.runId !== RUN004_ID || scope.scopeId !== env.YIYU_E2E_SCOPE_ID) fail('前台范围没有绑定指定 run_id/scope_id');
  if (scope.nonce !== env.YIYU_E2E_NONCE || scope.permitSha256 !== permitReceipt.sha256) {
    fail('前台范围没有绑定本次许可摘要与 nonce');
  }
  if (scope.allowedEvidenceTier !== 'T1_SYNTHETIC_DISPOSABLE_ONLY' || scope.chainId !== RUN004_CHAIN_ID) {
    fail('前台范围越过纯合成一次性黄金链边界');
  }

  const ports = assertPlainObject(scope.ports, 'scope.ports');
  for (const [label, value] of Object.entries({ frontend: ports.frontend, backend: ports.backend, cdp: ports.cdp })) {
    assertSafePort(value, `${label} 端口`);
  }
  if (new Set([ports.frontend, ports.backend, ports.cdp]).size !== 3) fail('前台、后端和 CDP 端口必须互不相同');
  if (permit.rendererPort !== ports.frontend || permit.backendPort !== ports.backend) {
    fail('前台范围端口与一次性执行许可不一致');
  }
  const frontendBase = exactLoopbackUrl(env.YIYU_FRONTEND_BASE, ports.frontend, 'YIYU_FRONTEND_BASE');
  const backendBase = exactLoopbackUrl(env.YIYU_BACKEND_BASE, ports.backend, 'YIYU_BACKEND_BASE');
  const cdpBase = exactLoopbackUrl(env.YIYU_CDP_BASE, ports.cdp, 'YIYU_CDP_BASE');

  const paths = assertPlainObject(scope.paths, 'scope.paths');
  const workbenchDataDir = assertSafeRun004Path(permit.workbenchDataDir, '许可工作台数据目录');
  const evidenceDir = assertSafeRun004Path(env.YIYU_E2E_EVIDENCE_DIR, '前台证据目录');
  const databasePath = assertSafeRun004Path(env.YIYU_E2E_DATABASE_PATH, '隔离数据库路径');
  if (path.resolve(permit.evidenceDir) !== evidenceDir || path.resolve(paths.evidenceDir) !== evidenceDir) {
    fail('证据目录没有同时绑定许可、范围与驱动输入');
  }
  if (path.resolve(paths.workbenchDataDir) !== workbenchDataDir) fail('工作台目录没有绑定范围清单');
  if (path.resolve(paths.databasePath) !== databasePath || databasePath !== path.join(workbenchDataDir, 'app.db')) {
    fail('数据库必须精确绑定本次工作台目录中的 app.db');
  }
  if (fs.lstatSync(evidenceDir).isSymbolicLink() || fs.lstatSync(workbenchDataDir).isSymbolicLink()) {
    fail('证据目录和工作台目录不得是软链接');
  }

  const fixture = assertPlainObject(scope.fixture, 'scope.fixture');
  if (fixture.synthetic !== true || !fixture.clientId || !fixture.sandboxId) fail('必须显式绑定纯合成 client 与 sandbox');
  if (fixture.clientId === 'client_e82601d965' || fixture.sandboxId === 'sbx_local_default') {
    fail('拒绝共享 DEV client 或 sandbox');
  }
  if (!fixture.clientId.includes('run004') || !fixture.sandboxId.includes('run004')) {
    fail('纯合成 fixture 编号必须包含 run004 命名空间');
  }
  const fixtureDocuments = assertPlainObject(fixture.documents, 'scope.fixture.documents');
  const v1 = validateFixtureDocument(fixtureDocuments.v1, 'scope.fixture.documents.v1');
  const v2 = validateFixtureDocument(fixtureDocuments.v2, 'scope.fixture.documents.v2');
  if (v1.fileName !== v2.fileName) fail('V1 与 V2 必须使用完全相同文件名');
  if (v1.contentSha256 === v2.contentSha256) fail('V2 必须是同名但内容摘要不同的新版本');

  const config = Object.freeze({
    runId: RUN004_ID,
    scopeId: scope.scopeId,
    nonce: permit.nonce,
    chainId: RUN004_CHAIN_ID,
    permit: permitReceipt,
    scope: scopeReceipt,
    frontendBase,
    backendBase,
    cdpBase,
    ports: Object.freeze({ frontend: ports.frontend, backend: ports.backend, cdp: ports.cdp }),
    workbenchDataDir,
    evidenceDir,
    databasePath,
    trustedSignatureVerified,
    fixture: Object.freeze({
      clientId: fixture.clientId,
      sandboxId: fixture.sandboxId,
      documents: Object.freeze({ v1, v2 }),
    }),
  });
  if (trustedSignatureVerified) TRUSTED_CONFIGS.add(config);
  return config;
}

// A runtime adapter must not infer trust from a boolean copied onto a look-alike
// object.  Only the exact frozen object registered after the production
// Ed25519 verification above may cross the browser/network boundary.
export function requireRun004TrustedFrontendDriverConfig(config) {
  if (!config || !TRUSTED_CONFIGS.has(config) || config.trustedSignatureVerified !== true) {
    fail('浏览器 runtime 没有收到生产签名验证登记的同一 config 对象');
  }
  return config;
}

export function createRun004EvidenceLedger(config, { createdAt = new Date().toISOString() } = {}) {
  // Start pessimistically. A later real runner must earn every runtime claim from
  // frontend, API and query-only database evidence; this skeleton never upgrades it.
  return {
    schemaVersion: 2,
    kind: 'yiyu.cycle004-run004-frontend-evidence-ledger.v2',
    status: 'NOT_EXECUTED',
    createdAt,
    authority: {
      runId: config.runId,
      scopeId: config.scopeId,
      chainId: config.chainId,
      permitSha256: config.permit.sha256,
      scopeManifestSha256: config.scope.sha256,
      nonceSha256: sha256(config.nonce),
    },
    runtime: {
      frontendBase: config.frontendBase,
      backendBase: config.backendBase,
      cdpBase: config.cdpBase,
      databasePath: config.databasePath,
      clientId: config.fixture.clientId,
      sandboxId: config.fixture.sandboxId,
    },
    fixture: config.fixture.documents,
    authorityBindings: {
      v1: null,
      v1Revoked: null,
      v1Restored: null,
      v2: null,
      answers: { v1: null, v1Restored: null, v2: null },
      commands: { importV1: null, revokeV1: null, restoreV1: null, importV2: null },
    },
    stages: RUN004_STAGES.map((definition, index) => ({
      ...definition,
      ordinal: index + 1,
      status: RUN004_STAGE_STATUS.NOT_STARTED,
      startedAt: null,
      completedAt: null,
      screenshotReceipt: null,
      traceReceipt: null,
      apiReceipt: null,
      authorityReceipt: null,
      databaseBeforeReceipt: null,
      databaseAfterReceipt: null,
      assertions: null,
      error: null,
      blockedByStageId: null,
    })),
    uiSteps: [],
    apiTrace: [],
    screenshots: [],
    databaseSnapshots: { before: null, after: null },
    claims: {
      servicesStartedByDriver: false,
      sharedDevTouched: false,
      externalModelCalls: 0,
      remoteWrites: 0,
      frontendExecuted: false,
      overallArchitectureGo: false,
    },
  };
}

function ledgerStage(ledger, stageId) {
  const index = RUN004_STAGES.findIndex((item) => item.stageId === stageId);
  if (index < 0) fail(`未知阶段 ${stageId}`);
  return { stage: ledger.stages[index], index };
}

export function startRun004Stage(ledger, stageId, { at = new Date().toISOString() } = {}) {
  const { stage: current, index } = ledgerStage(ledger, stageId);
  if (ledger.status === RUN004_STAGE_STATUS.FAIL) fail('链已经失败，禁止继续启动后续阶段');
  if (current.status !== RUN004_STAGE_STATUS.NOT_STARTED) fail(`${stageId} 不是可启动状态`);
  if (index > 0 && ledger.stages[index - 1].status !== RUN004_STAGE_STATUS.PASS) {
    fail(`${stageId} 前序阶段尚未通过，禁止乱序执行`);
  }
  current.status = RUN004_STAGE_STATUS.RUNNING;
  current.startedAt = at;
  ledger.status = 'RUNNING';
  return current;
}

function validateArtifactReceipt(config, receipt, stageId, kind) {
  const item = assertPlainObject(receipt, `${stageId} ${kind}回执`);
  if (item.stageId !== stageId) fail(`${stageId} ${kind}回执阶段不一致`);
  const receiptPath = path.resolve(requireString(item.path, `${stageId} ${kind}回执路径`));
  assertInside(config.evidenceDir, receiptPath, `${stageId} ${kind}回执`);
  const expectedHash = requireSha256(item.sha256, `${stageId} ${kind}回执摘要`);
  let file;
  try {
    file = fs.lstatSync(receiptPath);
  } catch {
    fail(`${stageId} ${kind}回执文件不存在`);
  }
  if (!file.isFile() || file.isSymbolicLink()) fail(`${stageId} ${kind}回执必须是证据目录内的普通文件`);
  const actualHash = sha256(fs.readFileSync(receiptPath));
  if (actualHash !== expectedHash) fail(`${stageId} ${kind}回执摘要漂移`);
  return { ...item, path: receiptPath, sha256: actualHash };
}

const AUTHORITY_RECEIPT_KEYS = Object.freeze([
  'answerMessageId', 'authorityVersion', 'chainId', 'clientId', 'commandId', 'decision',
  'document', 'facts', 'kind', 'receiptId', 'runId', 'sandboxId', 'schemaVersion',
  'serverAuthoritative', 'stageId',
]);
const DOCUMENT_RECEIPT_KEYS = Object.freeze([
  'contentSha256', 'documentId', 'evidenceId', 'lifecycle', 'lifecycleVersion',
  'predecessorDocumentId', 'queryable', 'sourceId', 'versionFamilyId', 'versionNumber',
  'versionState',
]);
const AUTHORITY_ID_FIELDS = Object.freeze(['documentId', 'evidenceId', 'sourceId', 'versionFamilyId']);

function requirePositiveInteger(value, label) {
  if (!Number.isInteger(value) || value <= 0) fail(`${label} 必须是正整数`);
  return value;
}

function assertExactKeys(item, expected, label) {
  if (JSON.stringify(Object.keys(item).sort()) !== JSON.stringify([...expected].sort())) {
    fail(`${label} 字段必须精确匹配合同`);
  }
}

function validateAuthorityDocument(raw, stageId) {
  const item = assertPlainObject(raw, `${stageId} document权威回执`);
  assertExactKeys(item, DOCUMENT_RECEIPT_KEYS, `${stageId} document权威回执`);
  const normalized = {
    documentId: requireString(item.documentId, `${stageId}.documentId`),
    evidenceId: requireString(item.evidenceId, `${stageId}.evidenceId`),
    sourceId: requireString(item.sourceId, `${stageId}.sourceId`),
    versionFamilyId: requireString(item.versionFamilyId, `${stageId}.versionFamilyId`),
    versionNumber: requirePositiveInteger(item.versionNumber, `${stageId}.versionNumber`),
    predecessorDocumentId: item.predecessorDocumentId === null
      ? null
      : requireString(item.predecessorDocumentId, `${stageId}.predecessorDocumentId`),
    contentSha256: requireSha256(item.contentSha256, `${stageId}.contentSha256`),
    lifecycle: requireString(item.lifecycle, `${stageId}.lifecycle`),
    lifecycleVersion: requirePositiveInteger(item.lifecycleVersion, `${stageId}.lifecycleVersion`),
    versionState: requireString(item.versionState, `${stageId}.versionState`),
    queryable: item.queryable,
  };
  if (!['ACTIVE', 'REVOKED'].includes(normalized.lifecycle)) fail(`${stageId} 生命周期不受支持`);
  if (!['CURRENT', 'SUPERSEDED'].includes(normalized.versionState)) fail(`${stageId} 版本状态不受支持`);
  if (typeof normalized.queryable !== 'boolean') fail(`${stageId}.queryable 必须是布尔值`);
  if ((normalized.lifecycle === 'ACTIVE') !== normalized.queryable) {
    fail(`${stageId} 生命周期与可查询裁决矛盾`);
  }
  return normalized;
}

function assertSameAuthorityIds(actual, expected, stageId, label) {
  for (const field of AUTHORITY_ID_FIELDS) {
    if (actual[field] !== expected[field]) fail(`${stageId} ${label} 未复用已捕获的 ${field}`);
  }
}

function validateAuthorityReceipt(config, ledger, definition, raw) {
  const stageId = definition.stageId;
  const item = assertPlainObject(raw, `${stageId} authority回执`);
  assertExactKeys(item, AUTHORITY_RECEIPT_KEYS, `${stageId} authority回执`);
  if (item.kind !== 'yiyu.docqa-stage-authority-receipt.v2' || item.schemaVersion !== 2) {
    fail(`${stageId} authority回执类型或版本不受支持`);
  }
  if (item.stageId !== stageId || item.runId !== config.runId || item.chainId !== config.chainId) {
    fail(`${stageId} authority回执没有绑定本次运行和阶段`);
  }
  if (item.clientId !== config.fixture.clientId || item.sandboxId !== config.fixture.sandboxId) {
    fail(`${stageId} authority回执越过隔离 client/sandbox`);
  }
  if (item.serverAuthoritative !== true || item.decision !== 'ALLOW') {
    fail(`${stageId} 缺少服务器最终权威 ALLOW 裁决`);
  }
  requireString(item.receiptId, `${stageId}.receiptId`);
  requirePositiveInteger(item.authorityVersion, `${stageId}.authorityVersion`);
  const facts = assertPlainObject(item.facts, `${stageId}.facts`);
  if (facts.receiptKind !== definition.receiptKind) fail(`${stageId} authority回执种类与阶段合同不一致`);
  const document = item.document === null ? null : validateAuthorityDocument(item.document, stageId);
  const answerMessageId = item.answerMessageId === null
    ? null
    : requireString(item.answerMessageId, `${stageId}.answerMessageId`);
  const commandId = item.commandId === null ? null : requireString(item.commandId, `${stageId}.commandId`);
  const capture = {};

  if (definition.documentRole === 'NONE') {
    if (document !== null) fail(`${stageId} 在权威编号产生前不得预填 document 回执`);
  } else if (!document) {
    fail(`${stageId} 缺少阶段所需 document 权威回执`);
  }

  if (stageId === 'DOCQA-LC-S02-IMPORT-V1') {
    if (!commandId) fail(`${stageId} 缺少V1导入命令编号`);
    capture.command = ['importV1', commandId];
  }
  if (stageId === 'DOCQA-LC-S03-WAIT-V1-ACTIVE') {
    if (ledger.authorityBindings.v1) fail(`${stageId} 不得覆盖已经捕获的V1权威编号`);
    if (document.versionNumber !== 1 || document.predecessorDocumentId !== null) fail(`${stageId} V1版本链不正确`);
    if (document.contentSha256 !== config.fixture.documents.v1.contentSha256) fail(`${stageId} V1内容摘要不一致`);
    if (document.lifecycle !== 'ACTIVE' || document.versionState !== 'CURRENT') fail(`${stageId} V1尚未达到active/current`);
    capture.binding = ['v1', document];
  }

  const roleBinding = definition.documentRole === 'V1'
    ? ledger.authorityBindings.v1
    : definition.documentRole === 'V1_REVOKED'
      ? ledger.authorityBindings.v1Revoked
      : definition.documentRole === 'V1_RESTORED'
        ? ledger.authorityBindings.v1Restored
        : definition.documentRole === 'V2'
          ? ledger.authorityBindings.v2
          : null;
  const isCaptureStage = [
    'DOCQA-LC-S03-WAIT-V1-ACTIVE',
    'DOCQA-LC-S10-CONFIRM-V1-REVOKE',
    'DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE',
    'DOCQA-LC-S21-WAIT-V2-ACTIVE',
  ].includes(stageId);
  if (definition.documentRole !== 'NONE' && !isCaptureStage) {
    if (!roleBinding) fail(`${stageId} 缺少前序阶段动态捕获的权威编号`);
    assertSameAuthorityIds(document, roleBinding, stageId, definition.documentRole);
    if (document.lifecycleVersion !== roleBinding.lifecycleVersion) fail(`${stageId} 生命周期版本与前序权威回执漂移`);
    if (document.lifecycle !== roleBinding.lifecycle
      || document.queryable !== roleBinding.queryable
      || document.versionState !== roleBinding.versionState) {
      fail(`${stageId} 生命周期或版本状态与前序权威回执漂移`);
    }
  }

  if (stageId === 'DOCQA-LC-S10-CONFIRM-V1-REVOKE') {
    const v1 = ledger.authorityBindings.v1;
    if (!v1) fail(`${stageId} 缺少V1前序权威编号`);
    assertSameAuthorityIds(document, v1, stageId, '撤销V1');
    if (document.lifecycle !== 'REVOKED' || document.queryable !== false) fail(`${stageId} V1撤销未完成`);
    if (document.lifecycleVersion <= v1.lifecycleVersion) fail(`${stageId} 撤销后生命周期版本必须递增`);
    if (!commandId) fail(`${stageId} 缺少撤销命令编号`);
    capture.binding = ['v1Revoked', document];
    capture.command = ['revokeV1', commandId];
  }
  if (stageId === 'DOCQA-LC-S13-RESTORE-V1') {
    if (!commandId || facts.restoreSubmitted !== true) fail(`${stageId} 缺少独立恢复命令回执`);
    capture.command = ['restoreV1', commandId];
  }
  if (stageId === 'DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE') {
    const v1 = ledger.authorityBindings.v1;
    const revoked = ledger.authorityBindings.v1Revoked;
    if (!v1 || !revoked) fail(`${stageId} 缺少V1撤销前序回执`);
    assertSameAuthorityIds(document, v1, stageId, '恢复V1');
    if (document.lifecycle !== 'ACTIVE' || document.queryable !== true) fail(`${stageId} V1恢复后尚不可查询`);
    if (document.lifecycleVersion <= revoked.lifecycleVersion) fail(`${stageId} 恢复后生命周期版本必须再次递增`);
    capture.binding = ['v1Restored', document];
  }
  if (stageId === 'DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2') {
    if (!commandId || facts.predecessorDocumentId !== ledger.authorityBindings.v1?.documentId) {
      fail(`${stageId} V2导入命令未绑定V1前身`);
    }
    capture.command = ['importV2', commandId];
  }
  if (stageId === 'DOCQA-LC-S21-WAIT-V2-ACTIVE') {
    const v1 = ledger.authorityBindings.v1;
    if (!v1) fail(`${stageId} 缺少V1权威编号`);
    if (document.versionNumber !== 2 || document.predecessorDocumentId !== v1.documentId) fail(`${stageId} V2前身链错误`);
    if (document.contentSha256 !== config.fixture.documents.v2.contentSha256) fail(`${stageId} V2内容摘要不一致`);
    if (document.versionFamilyId !== v1.versionFamilyId) fail(`${stageId} V2必须复用V1版本家族`);
    for (const field of ['documentId', 'evidenceId', 'sourceId']) {
      if (document[field] === v1[field]) fail(`${stageId} V2必须产生新的 ${field}`);
    }
    if (document.lifecycle !== 'ACTIVE' || document.versionState !== 'CURRENT') fail(`${stageId} V2尚未达到active/current`);
    capture.binding = ['v2', document];
  }

  const answerSlot = stageId === 'DOCQA-LC-S07-VERIFY-V1-ANSWER'
    ? 'v1'
    : stageId === 'DOCQA-LC-S17-VERIFY-RESTORED-V1-ANSWER'
      ? 'v1Restored'
      : stageId === 'DOCQA-LC-S24-VERIFY-V2-ANSWER'
        ? 'v2'
        : null;
  if (answerSlot) {
    if (!answerMessageId) fail(`${stageId} 缺少回答消息编号`);
    capture.answer = [answerSlot, answerMessageId];
  }
  const expectedAnswerSlot = stageId === 'DOCQA-LC-S08-OPEN-V1-CITATION'
    || stageId === 'DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED'
    ? 'v1'
    : stageId === 'DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION'
      ? 'v1Restored'
      : stageId === 'DOCQA-LC-S25-OPEN-V2-CITATION'
        ? 'v2'
        : null;
  if (expectedAnswerSlot && answerMessageId !== ledger.authorityBindings.answers[expectedAnswerSlot]) {
    fail(`${stageId} 引用未绑定已捕获的回答消息编号`);
  }
  return { authorityReceipt: { ...item, document, facts: { ...facts } }, capture };
}

function validateStageAssertions(definition, document, raw) {
  const stageId = definition.stageId;
  const assertions = assertPlainObject(raw, `${stageId} assertions`);
  if (assertions.stageContractSatisfied !== true) fail(`${stageId} 缺少阶段完成断言`);
  if (definition.receiptKind.endsWith('ORIGINAL_OPEN')) {
    if (assertions.originalOpened !== true || assertions.originalDocumentId !== document.documentId) {
      fail(`${stageId} 缺少独立原文打开回执`);
    }
  }
  if (definition.receiptKind.endsWith('CITATION_OPEN')) {
    if (assertions.citationOpened !== true
      || assertions.citationDocumentId !== document.documentId
      || assertions.citationEvidenceId !== document.evidenceId) {
      fail(`${stageId} 缺少独立引用打开回执`);
    }
  }
  if (definition.receiptKind === 'V1_REVOKED_CITATION') {
    if (assertions.citationDisabled !== true || !requireString(assertions.disabledReason, '旧引用禁用原因')) {
      fail('撤销后旧引用必须禁用并显示非空原因');
    }
  }
  if (definition.receiptKind === 'V1_TRASH_LOCATE' && assertions.trashedDocumentLocated !== true) {
    fail(`${stageId} 缺少独立垃圾箱定位回执`);
  }
  if (definition.receiptKind === 'V1_RESTORE_COMMAND' && assertions.restoreSubmitted !== true) {
    fail(`${stageId} 缺少独立恢复动作回执`);
  }
  if (definition.receiptKind === 'V2_CITATION_OPEN' && assertions.predecessorMatched !== false) {
    fail(`${stageId} V2引用不得命中V1前身`);
  }
  return { ...assertions };
}

function validateStageReceipt(config, ledger, definition, receipt) {
  const item = assertPlainObject(receipt, `${definition.stageId} 运行回执`);
  const screenshotReceipt = validateArtifactReceipt(config, item.screenshotReceipt, definition.stageId, '截图');
  const traceReceipt = validateArtifactReceipt(config, item.traceReceipt, definition.stageId, 'trace');
  const apiReceipt = validateArtifactReceipt(config, item.apiReceipt, definition.stageId, 'API');
  const validateDatabaseReceipt = (raw, phase) => {
    const databaseReceipt = validateArtifactReceipt(
      config,
      raw,
      definition.stageId,
      `数据库${phase === 'before' ? '前' : '后'}快照`,
    );
    if (raw.phase !== phase || raw.queryOnly !== true
      || requireSha256(raw.logicalDigest, `${definition.stageId} 数据库 ${phase} 逻辑摘要`) !== raw.logicalDigest
      || typeof raw.requestId !== 'string' || !raw.requestId.trim()) {
      fail(`${definition.stageId} 数据库 ${phase} 快照未证明只读、逻辑摘要或请求绑定`);
    }
    return {
      ...databaseReceipt,
      logicalDigest: raw.logicalDigest,
      phase,
      queryOnly: true,
      requestId: raw.requestId,
    };
  };
  const databaseBeforeReceipt = validateDatabaseReceipt(item.databaseBeforeReceipt, 'before');
  const databaseAfterReceipt = validateDatabaseReceipt(item.databaseAfterReceipt, 'after');
  if (databaseBeforeReceipt.requestId !== databaseAfterReceipt.requestId) {
    fail(`${definition.stageId} 数据库前后快照没有绑定同一服务器请求`);
  }
  const apiUrl = requireString(apiReceipt.url, `${definition.stageId} API url`);
  if (!apiUrl.startsWith(`${config.backendBase}/`)) fail(`${definition.stageId} API 回执指向隔离后端之外`);
  if (!Number.isInteger(apiReceipt.status)) fail(`${definition.stageId} API 回执缺少 HTTP 状态`);
  const { authorityReceipt, capture } = validateAuthorityReceipt(config, ledger, definition, item.authorityReceipt);
  const assertions = validateStageAssertions(definition, authorityReceipt.document, item.assertions);
  return {
    screenshotReceipt,
    traceReceipt,
    apiReceipt,
    authorityReceipt,
    databaseBeforeReceipt,
    databaseAfterReceipt,
    assertions,
    capture,
  };
}

export function passRun004Stage(ledger, config, stageId, receipt, { at = new Date().toISOString() } = {}) {
  const { stage: current, index } = ledgerStage(ledger, stageId);
  if (current.status !== RUN004_STAGE_STATUS.RUNNING) fail(`${stageId} 未处于 RUNNING，禁止记 PASS`);
  const validated = validateStageReceipt(config, ledger, RUN004_STAGES[index], receipt);
  const { capture, ...stageEvidence } = validated;
  if (capture.binding) ledger.authorityBindings[capture.binding[0]] = Object.freeze({ ...capture.binding[1] });
  if (capture.answer) ledger.authorityBindings.answers[capture.answer[0]] = capture.answer[1];
  if (capture.command) ledger.authorityBindings.commands[capture.command[0]] = capture.command[1];
  Object.assign(current, stageEvidence, { status: RUN004_STAGE_STATUS.PASS, completedAt: at });
  if (index === RUN004_STAGES.length - 1) {
    ledger.status = RUN004_STAGE_STATUS.PASS;
    ledger.claims.frontendExecuted = true;
  }
  return current;
}

export function failRun004Stage(ledger, stageId, error, { at = new Date().toISOString() } = {}) {
  const { stage: current, index } = ledgerStage(ledger, stageId);
  if (current.status !== RUN004_STAGE_STATUS.RUNNING) fail(`${stageId} 未处于 RUNNING，禁止记 FAIL`);
  current.status = RUN004_STAGE_STATUS.FAIL;
  current.completedAt = at;
  current.error = error instanceof Error ? error.message : String(error || 'UNKNOWN_STAGE_FAILURE');
  for (const later of ledger.stages.slice(index + 1)) {
    later.status = RUN004_STAGE_STATUS.BLOCKED;
    later.blockedByStageId = stageId;
  }
  ledger.status = RUN004_STAGE_STATUS.FAIL;
  return current;
}

export async function executeRun004FrontendChain(config, {
  runStage,
  now = () => new Date().toISOString(),
} = {}) {
  if (config.trustedSignatureVerified !== true || !TRUSTED_CONFIGS.has(config)) {
    fail('真实执行必须先通过内置生产信任根的 Ed25519 验签');
  }
  if (typeof runStage !== 'function') fail('真实执行缺少经过摘要绑定的阶段适配器');
  const ledger = createRun004EvidenceLedger(config, { createdAt: now() });
  for (const definition of RUN004_STAGES) {
    startRun004Stage(ledger, definition.stageId, { at: now() });
    let timer;
    const abortController = new AbortController();
    try {
      const receipt = await Promise.race([
        Promise.resolve(runStage({ config, definition, ledger, signal: abortController.signal })),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error(`${definition.stageId} 超过 ${definition.timeoutMs}ms`)), definition.timeoutMs);
        }),
      ]);
      clearTimeout(timer);
      passRun004Stage(ledger, config, definition.stageId, receipt, { at: now() });
    } catch (error) {
      clearTimeout(timer);
      abortController.abort(error);
      failRun004Stage(ledger, definition.stageId, error, { at: now() });
      break;
    }
  }
  return ledger;
}

export function recordUiStep(ledger, entry) {
  const step = assertPlainObject(entry, 'UI 步骤');
  requireString(step.id, 'UI 步骤 id');
  requireString(step.action, 'UI 步骤 action');
  ledger.uiSteps.push({ id: step.id, action: step.action, at: step.at || new Date().toISOString(), outcome: step.outcome || 'RECORDED' });
}

export function recordApiTrace(ledger, config, entry) {
  const trace = assertPlainObject(entry, 'API trace');
  const url = requireString(trace.url, 'API trace url');
  if (!url.startsWith(`${config.backendBase}/`)) fail('API trace 指向隔离后端之外');
  ledger.apiTrace.push({
    method: requireString(trace.method, 'API trace method').toUpperCase(),
    url,
    status: Number.isInteger(trace.status) ? trace.status : null,
    requestId: trace.requestId || null,
    at: trace.at || new Date().toISOString(),
  });
}

export function recordScreenshot(ledger, config, entry) {
  const screenshot = assertPlainObject(entry, '截图回执');
  const screenshotPath = path.resolve(requireString(screenshot.path, '截图路径'));
  assertInside(config.evidenceDir, screenshotPath, '截图');
  ledger.screenshots.push({
    stage: requireString(screenshot.stage, '截图阶段'),
    path: screenshotPath,
    sha256: requireSha256(screenshot.sha256, '截图摘要'),
    at: screenshot.at || new Date().toISOString(),
  });
}

export function recordDatabaseSnapshot(ledger, config, entry) {
  const snapshot = assertPlainObject(entry, '数据库快照回执');
  if (!['before', 'after'].includes(snapshot.phase)) fail('数据库快照 phase 只能是 before 或 after');
  if (ledger.databaseSnapshots[snapshot.phase]) fail(`数据库 ${snapshot.phase} 快照已经记录，禁止覆盖`);
  if (path.resolve(snapshot.databasePath || '') !== config.databasePath) fail('数据库快照指向许可范围之外');
  if (snapshot.queryOnly !== true) fail('数据库快照必须声明 queryOnly=true');
  ledger.databaseSnapshots[snapshot.phase] = {
    databasePath: config.databasePath,
    receiptPath: path.resolve(requireString(snapshot.receiptPath, '数据库快照回执路径')),
    sha256: requireSha256(snapshot.sha256, '数据库快照摘要'),
    queryOnly: true,
    quickCheck: snapshot.quickCheck || null,
    foreignKeyViolations: Number.isInteger(snapshot.foreignKeyViolations) ? snapshot.foreignKeyViolations : null,
    at: snapshot.at || new Date().toISOString(),
  };
  assertInside(config.evidenceDir, ledger.databaseSnapshots[snapshot.phase].receiptPath, '数据库快照回执');
}

export async function connectNativeCdp(config, { fetchImpl = fetch, WebSocketImpl = WebSocket } = {}) {
  const response = await fetchImpl(`${config.cdpBase}/json/list`);
  if (!response.ok) fail(`CDP target 列表返回 HTTP ${response.status}`);
  const targets = await response.json();
  const target = Array.isArray(targets)
    ? targets.find((item) => item?.type === 'page' && typeof item.url === 'string' && item.url.startsWith(config.frontendBase))
    : null;
  if (!target?.webSocketDebuggerUrl) fail('找不到绑定本次隔离前台的 CDP page target');
  const socket = new WebSocketImpl(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true });
    socket.addEventListener('error', reject, { once: true });
  });
  return { socket, target };
}
