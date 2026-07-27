import fs from 'node:fs';
import path from 'node:path';
import {
  createHash,
  createPublicKey,
  randomBytes,
  verify as verifySignature,
  type KeyObject,
} from 'node:crypto';
import { execFileSync } from 'node:child_process';

import type { LifecycleLabRuntimeConfig } from './runtimePortPolicy.js';

export const LAB_EXECUTION_PERMIT_ENV = 'YIYU_LAB_EXECUTION_PERMIT_PATH';
export const LAB_EXECUTION_PERMIT_SHA_ENV = 'YIYU_LAB_EXECUTION_PERMIT_SHA256';
export const LAB_RUNTIME_BINDING_ENV = 'YIYU_LAB_RUNTIME_BINDING_PATH';
export const LAB_RUNTIME_BINDING_SHA_ENV = 'YIYU_LAB_RUNTIME_BINDING_SHA256';
export const LAB_SUPERVISOR_LEASE_ENV = 'YIYU_LAB_SUPERVISOR_LEASE_PATH';
export const LAB_SUPERVISOR_TOKEN_ENV = 'YIYU_LAB_SUPERVISOR_LEASE_TOKEN';
export const LAB_RUNTIME_BINDING_FILE = '.yiyu-lab-authority-binding.json';

const HEX64 = /^[a-f0-9]{64}$/;
const NONCE = /^[A-Za-z0-9_-]{32,128}$/;
const NAMESPACE = /^[a-z0-9]+(?:_[a-z0-9]+)*$/;
const SIGNATURE_KEY_ID = 'yiyu-lab-execution-ed25519-20260722-01';
const RUNTIME_AUTHORITY_CONTRACT_ID = 'YIYU-LAB-RUNTIME-AUTHORITY-CONTRACT-v2.0.0';
const CANDIDATE_GO_RECEIPT_TYPE = 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_GO';
const MAX_PERMIT_LIFETIME_MS = 24 * 60 * 60 * 1_000;
const MAX_CLOCK_SKEW_MS = 2 * 60 * 1_000;

// This is the only production trust root.  The matching private key is held
// outside the repository by the chief-engineer signing process.  Deliberately
// do not add an environment or function parameter that can replace this key.
const LAB_EXECUTION_TRUST_ROOT_PEM = `-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAZYmKbQ8Tw2CaBtqTJ9g0Be3iIN+QU/8V/fbl0/mrj3c=
-----END PUBLIC KEY-----`;
const LAB_EXECUTION_TRUST_ROOT = createPublicKey(LAB_EXECUTION_TRUST_ROOT_PEM);
const LAB_EXECUTION_TRUST_ROOT_DER_SHA256 = createHash('sha256')
  .update(LAB_EXECUTION_TRUST_ROOT.export({ type: 'spki', format: 'der' }))
  .digest('hex');
if (LAB_EXECUTION_TRUST_ROOT_DER_SHA256 !== '1a81ec472d635695026915952580a1f6c51cce8f76552f156b3e909f4bd70e23') {
  throw new Error('隔离实验生产信任根指纹不匹配');
}
const REQUIRED_LOCKED_DOMAINS = new Set([
  'tasks',
  'task_collaborators',
  'task_lists',
  'task_tags',
  'task_settings',
  'task_views',
  'plans',
  'calendar',
  'event_lines',
]);
const SHARED_RUNTIME_PORTS = new Set([4173, 4174, 47829, 47830, 47831, 47832, 8080]);

const PERMIT_KEYS = [
  'allowedChain',
  'allowedTier',
  'backendPort',
  'buildReceiptDigest',
  'candidateGoReceiptPath',
  'candidateGoReceiptSha256',
  'cloudBackendPort',
  'cloudDataDir',
  'evidenceDir',
  'experimentId',
  'externalModelsEnabled',
  'expiresAt',
  'issuedAt',
  'kind',
  'lockedDomains',
  'nonce',
  'programManifestPath',
  'programManifestSha256',
  'remoteWritesEnabled',
  'rendererPort',
  'riskPolicyPath',
  'riskPolicySha256',
  'runNamespace',
  'schemaVersion',
  'signatureAlgorithm',
  'signatureBase64',
  'signingKeyId',
  'syntheticFixtureManifestPath',
  'syntheticFixtureManifestSha256',
  'syntheticFixtureRoot',
  'userAuthorizationReceiptSha256',
  'userAuthorizationReceiptPath',
  'workbenchDataDir',
] as const;

const SIGNED_PERMIT_KEYS = PERMIT_KEYS.filter((key) => key !== 'signatureBase64');

export type LabExecutionPermit = {
  schemaVersion: 1;
  kind: 'yiyu.lifecycle-lab-execution-permit.v1';
  experimentId: string;
  runNamespace: string;
  workbenchDataDir: string;
  cloudDataDir: string;
  evidenceDir: string;
  rendererPort: number;
  backendPort: number;
  cloudBackendPort: number;
  allowedTier: 'T1';
  allowedChain: 'CHAIN-P0-DOC-QA-001';
  remoteWritesEnabled: false;
  externalModelsEnabled: false;
  syntheticFixtureRoot: string;
  syntheticFixtureManifestPath: string;
  syntheticFixtureManifestSha256: string;
  lockedDomains: string[];
  programManifestPath: string;
  programManifestSha256: string;
  candidateGoReceiptPath: string;
  candidateGoReceiptSha256: string;
  userAuthorizationReceiptPath: string;
  userAuthorizationReceiptSha256: string;
  riskPolicyPath: string;
  riskPolicySha256: string;
  buildReceiptDigest: string;
  issuedAt: string;
  expiresAt: string;
  nonce: string;
  signingKeyId: typeof SIGNATURE_KEY_ID;
  signatureAlgorithm: 'Ed25519';
  signatureBase64: string;
};

export type LoadedLabExecutionPermit = {
  permit: LabExecutionPermit;
  permitPath: string;
  permitSha256: string;
};

const DOCQA_LAB_IMPORT_STAGE_ROLE = new Map<string, 'v1' | 'v2'>([
  ['DOCQA-LC-S02-IMPORT-V1', 'v1'],
  ['DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2', 'v2'],
]);

function sha256(raw: Buffer | string) {
  return createHash('sha256').update(raw).digest('hex');
}

function canonicalJson(value: unknown): string {
  if (value === null || typeof value === 'boolean' || typeof value === 'string') return JSON.stringify(value);
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) throw new Error('签名内容包含非有限数值');
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (!value || typeof value !== 'object') throw new Error('签名内容包含不可序列化类型');
  const object = value as Record<string, unknown>;
  return `{${Object.keys(object).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(object[key])}`).join(',')}}`;
}

export function canonicalLabExecutionPermitSigningBytes(permit: Record<string, unknown>) {
  const unsigned = { ...permit };
  delete unsigned.signatureBase64;
  exactKeys(unsigned, SIGNED_PERMIT_KEYS, '隔离实验执行许可签名载荷');
  return Buffer.from(canonicalJson(unsigned), 'utf8');
}

function decodeCanonicalSignature(value: unknown) {
  if (typeof value !== 'string' || value.length < 80 || value.length > 100) {
    throw new Error('隔离实验执行许可签名编码无效');
  }
  const decoded = Buffer.from(value, 'base64');
  if (decoded.length !== 64 || decoded.toString('base64') !== value) {
    throw new Error('隔离实验执行许可签名编码无效');
  }
  return decoded;
}

function verifyPermitSignature(parsed: Record<string, unknown>, publicKey: KeyObject) {
  if (parsed.signingKeyId !== SIGNATURE_KEY_ID || parsed.signatureAlgorithm !== 'Ed25519') {
    throw new Error('隔离实验执行许可签发者或算法不属于生产信任根');
  }
  const signature = decodeCanonicalSignature(parsed.signatureBase64);
  if (!verifySignature(null, canonicalLabExecutionPermitSigningBytes(parsed), publicKey, signature)) {
    throw new Error('隔离实验执行许可 Ed25519 签名无效');
  }
}

function exactKeys(value: Record<string, unknown>, expected: readonly string[], label: string) {
  const actual = Object.keys(value).sort();
  if (JSON.stringify(actual) !== JSON.stringify([...expected].sort())) {
    throw new Error(`${label} 字段集合不属于固定合同`);
  }
}

function readReadOnlyJson(targetPath: string, expectedSha256: string, label: string) {
  if (!path.isAbsolute(targetPath)) throw new Error(`${label} 必须使用绝对路径`);
  const noFollow = typeof fs.constants.O_NOFOLLOW === 'number' ? fs.constants.O_NOFOLLOW : 0;
  let descriptor: number | undefined;
  let raw: Buffer;
  try {
    descriptor = fs.openSync(targetPath, fs.constants.O_RDONLY | noFollow);
    const stat = fs.fstatSync(descriptor);
    if (!stat.isFile()) throw new Error(`${label} 必须是普通文件且不得为软链接`);
    if ((stat.mode & 0o222) !== 0) throw new Error(`${label} 必须是只读不可变文件`);
    raw = fs.readFileSync(descriptor);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ELOOP') {
      throw new Error(`${label} 必须是普通文件且不得为软链接`);
    }
    throw error;
  } finally {
    if (descriptor !== undefined) fs.closeSync(descriptor);
  }
  const actualSha256 = sha256(raw);
  if (!HEX64.test(expectedSha256) || actualSha256 !== expectedSha256) {
    throw new Error(`${label} 与外部 SHA-256 指纹不一致`);
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw.toString('utf8'));
  } catch {
    throw new Error(`${label} 不是有效 JSON`);
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error(`${label} 根对象无效`);
  return { raw, parsed: parsed as Record<string, unknown>, actualSha256 };
}

function canonicalExistingDirectory(value: unknown, label: string) {
  if (typeof value !== 'string' || !path.isAbsolute(value)) throw new Error(`${label} 必须是绝对路径`);
  const stat = fs.lstatSync(value);
  if (!stat.isDirectory() || stat.isSymbolicLink()) throw new Error(`${label} 必须是非软链接目录`);
  return fs.realpathSync(value);
}

function assertDisjointDirectoryScopes(entries: Array<readonly [string, string]>) {
  for (let leftIndex = 0; leftIndex < entries.length; leftIndex += 1) {
    const [leftLabel, leftPath] = entries[leftIndex];
    for (let rightIndex = leftIndex + 1; rightIndex < entries.length; rightIndex += 1) {
      const [rightLabel, rightPath] = entries[rightIndex];
      const leftToRight = path.relative(leftPath, rightPath);
      const rightToLeft = path.relative(rightPath, leftPath);
      const rightInsideLeft = leftToRight === '' || (!leftToRight.startsWith('..') && !path.isAbsolute(leftToRight));
      const leftInsideRight = rightToLeft === '' || (!rightToLeft.startsWith('..') && !path.isAbsolute(rightToLeft));
      if (rightInsideLeft || leftInsideRight) {
        throw new Error(`隔离实验目录 ${leftLabel} 与 ${rightLabel} 不得相同或互相嵌套`);
      }
    }
  }
}

function requiredPort(value: unknown, label: string) {
  if (!Number.isInteger(value) || Number(value) < 1024 || Number(value) > 65535) {
    throw new Error(`${label} 必须是有效端口`);
  }
  return Number(value);
}

function requiredRecord(value: unknown, label: string): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error(`${label} 对象无效`);
  return value as Record<string, unknown>;
}

function requiredStringArray(value: unknown, label: string): string[] {
  if (!Array.isArray(value) || value.some((item) => typeof item !== 'string')) {
    throw new Error(`${label} 数组无效`);
  }
  return value as string[];
}

function requireIncludes(values: string[], expected: string, label: string) {
  if (!values.includes(expected)) throw new Error(`${label} 缺少 ${expected}`);
}

function readBoundArtifact(targetPath: string, digest: string, label: string) {
  return readReadOnlyJson(targetPath, digest, label).parsed;
}

function verifyBoundGovernanceArtifacts(permit: LabExecutionPermit) {
  const program = readBoundArtifact(permit.programManifestPath, permit.programManifestSha256, '架构程序清单');
  if (
    program.runtime_authority_contract_id !== RUNTIME_AUTHORITY_CONTRACT_ID
  ) throw new Error('架构程序清单运行时权威合同无效或缺失');
  if (
    program.program_id !== 'YIYU-DB-HIGHWAY-V2-20260721'
    || program.state !== 'CANDIDATE_AUTHORIZED'
  ) throw new Error('架构程序清单没有授权本次候选实验');
  if (!Array.isArray(program.change_receipts)) {
    throw new Error('架构程序清单 Candidate GO 回执绑定无效');
  }
  const matchingCandidateReceipts = program.change_receipts.filter((item) => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      throw new Error('架构程序清单 Candidate GO 回执绑定无效');
    }
    const receipt = item as Record<string, unknown>;
    return receipt.receipt_type === CANDIDATE_GO_RECEIPT_TYPE
      && receipt.sha256 === permit.candidateGoReceiptSha256;
  });
  if (matchingCandidateReceipts.length !== 1) {
    throw new Error('架构程序清单 Candidate GO 回执绑定无效');
  }
  const programBlocks = requiredStringArray(program.explicit_non_authorizations, '架构程序清单禁止项');
  requireIncludes(programBlocks, 'no shared DEV read or write', '架构程序清单禁止项');
  requireIncludes(programBlocks, 'no external model call', '架构程序清单禁止项');

  const candidate = readBoundArtifact(
    permit.candidateGoReceiptPath,
    permit.candidateGoReceiptSha256,
    'Candidate GO 回执',
  );
  if (
    candidate.verdict !== 'GO'
    || candidate.run_id !== permit.experimentId
    || candidate.go_scope !== 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_ONLY'
    || candidate.real_database_reads !== 0
    || candidate.real_database_writes !== 0
  ) throw new Error('Candidate GO 回执没有授权本次一次性 T1 合成实验');
  requireIncludes(requiredStringArray(candidate.locked_domains, 'Candidate GO 锁定域'), 'event_lines', 'Candidate GO 锁定域');
  const candidateBlocks = requiredStringArray(candidate.non_authorizations, 'Candidate GO 禁止项');
  for (const item of ['shared_DEV', 'real_user_data', 'real_database_migration', 'production_cutover']) {
    requireIncludes(candidateBlocks, item, 'Candidate GO 禁止项');
  }

  const user = readBoundArtifact(
    permit.userAuthorizationReceiptPath,
    permit.userAuthorizationReceiptSha256,
    '用户授权回执',
  );
  const userAuthorization = requiredRecord(user.bound_authorization, '用户授权回执 bound_authorization');
  if (
    user.status !== 'RECORDED_DIRECT_USER_INSTRUCTIONS'
    || user.approved_by !== '用户'
    || userAuthorization.run_id !== permit.experimentId
    || userAuthorization.scope !== 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_ONLY'
  ) throw new Error('用户授权回执没有授权本次一次性 T1 合成实验');
  const userBlocks = requiredStringArray(user.explicit_non_authorizations, '用户授权回执禁止项');
  requireIncludes(userBlocks, '共享 DEV 写入或破坏性测试', '用户授权回执禁止项');
  requireIncludes(userBlocks, '真实用户资料或真实客户资料', '用户授权回执禁止项');
  requireIncludes(userBlocks, '外部模型调用', '用户授权回执禁止项');
  const terminology = requiredRecord(user.canonical_terminology, '用户授权回执 canonical_terminology');
  if (
    terminology.event_line_zh !== '事件线'
    || terminology.status !== 'CANONICAL'
    || terminology.legacy_alias_policy !== 'HISTORICAL_EVIDENCE_ONLY'
  ) throw new Error('用户授权回执没有提供结构化的事件线规范术语合同');

  const authorizationSpecPath = userAuthorization.path;
  const authorizationSpecSha256 = userAuthorization.sha256;
  if (typeof authorizationSpecPath !== 'string' || typeof authorizationSpecSha256 !== 'string') {
    throw new Error('用户授权回执没有绑定授权规格原件');
  }
  const authorizationSpec = readBoundArtifact(
    authorizationSpecPath,
    authorizationSpecSha256,
    '一次性实验授权规格',
  );
  const freshRuntime = requiredRecord(authorizationSpec.fresh_runtime, '一次性实验授权规格 fresh_runtime');
  if (
    freshRuntime.run_id !== permit.experimentId
    || canonicalExistingDirectory(freshRuntime.workbench_data_dir, '授权规格 workbench_data_dir') !== permit.workbenchDataDir
    || canonicalExistingDirectory(freshRuntime.cloud_data_dir, '授权规格 cloud_data_dir') !== permit.cloudDataDir
    || canonicalExistingDirectory(freshRuntime.evidence_dir, '授权规格 evidence_dir') !== permit.evidenceDir
    || freshRuntime.renderer_port !== permit.rendererPort
    || freshRuntime.backend_port !== permit.backendPort
    || freshRuntime.cloud_backend_port !== permit.cloudBackendPort
    || authorizationSpec.first_chain !== permit.allowedChain
  ) throw new Error('一次性实验授权规格与执行许可的运行边界不一致');

  const risk = readBoundArtifact(permit.riskPolicyPath, permit.riskPolicySha256, '风险分级策略');
  const riskAuthorization = requiredRecord(risk.authorization, '风险分级策略 authorization');
  const expectedRiskScopeKey = `${permit.experimentId.replace(/-/g, '_')}_scope`;
  const riskScope = requiredRecord(risk[expectedRiskScopeKey], `风险分级策略 ${expectedRiskScopeKey}`);
  const randomness = requiredRecord(risk.ai_randomness_controls, '风险分级策略 ai_randomness_controls');
  if (
    risk.status !== 'ACTIVE'
    || riskAuthorization.run_id !== permit.experimentId
    || riskScope.tier !== 'T1_SYNTHETIC_DISPOSABLE_CANDIDATE'
    || riskScope.first_chain !== 'CHAIN-P0-DOC-QA-001'
    || randomness.external_models_enabled !== false
    || randomness.ai_generated_data_authority !== 'CANDIDATE_ONLY'
    || randomness.deterministic_first !== true
  ) throw new Error('风险分级策略没有锁定 T1 文档链、候选权威或 AI 随机性边界');
  requireIncludes(requiredStringArray(riskScope.locked_domains, '风险分级策略锁定域'), 'event_lines', '风险分级策略锁定域');

  if (
    candidate.authorization_spec_sha256 !== authorizationSpecSha256
    || candidate.direct_user_execution_receipt_sha256 !== permit.userAuthorizationReceiptSha256
    || candidate.risk_policy_sha256 !== permit.riskPolicySha256
    || candidate.build_identity_receipt_digest !== permit.buildReceiptDigest
    || riskAuthorization.source_sha256 !== authorizationSpecSha256
    || riskAuthorization.direct_user_execution_receipt_sha256 !== permit.userAuthorizationReceiptSha256
  ) throw new Error('Candidate GO、用户授权、风险策略与构建身份没有形成同一条闭合证据链');
}

function parsePermitTime(value: unknown, label: string) {
  if (typeof value !== 'string') throw new Error(`隔离实验执行许可 ${label} 无效`);
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) throw new Error(`隔离实验执行许可 ${label} 无效`);
  return parsed;
}

function verifyPermitTimeWindow(permit: LabExecutionPermit, nowMs: number) {
  const issuedAt = parsePermitTime(permit.issuedAt, 'issuedAt');
  const expiresAt = parsePermitTime(permit.expiresAt, 'expiresAt');
  if (
    issuedAt > nowMs + MAX_CLOCK_SKEW_MS
    || expiresAt <= nowMs
    || expiresAt <= issuedAt
    || expiresAt - issuedAt > MAX_PERMIT_LIFETIME_MS
  ) throw new Error('隔离实验执行许可尚未生效、已过期或有效期过长');
  if (typeof permit.nonce !== 'string' || !NONCE.test(permit.nonce)) {
    throw new Error('隔离实验执行许可一次性 nonce 无效');
  }
}

function claimPermitNonce(permit: LabExecutionPermit, permitSha256: string) {
  const nonceDigest = sha256(permit.nonce);
  const claimPath = path.join(permit.evidenceDir, `.yiyu-lab-permit-nonce-${nonceDigest}.claimed.json`);
  const claim = `${JSON.stringify({
    schemaVersion: 1,
    kind: 'yiyu.lifecycle-lab-permit-nonce-claim.v1',
    nonceSha256: nonceDigest,
    permitSha256,
    claimedAt: new Date().toISOString(),
    pid: process.pid,
  })}\n`;
  try {
    fs.writeFileSync(claimPath, claim, { encoding: 'utf8', flag: 'wx', mode: 0o444 });
    try { fs.chmodSync(claimPath, 0o444); } catch { /* exclusive immutable claim already exists */ }
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'EEXIST') {
      throw new Error('隔离实验执行许可 nonce 已经被使用，拒绝重放');
    }
    throw error;
  }
}

function processIsCurrentOrAncestor(candidatePid: number) {
  if (!Number.isInteger(candidatePid) || candidatePid <= 1) return false;
  let currentPid = process.pid;
  const visited = new Set<number>();
  for (let depth = 0; depth < 64 && currentPid > 1 && !visited.has(currentPid); depth += 1) {
    if (currentPid === candidatePid) return true;
    visited.add(currentPid);
    if (currentPid === process.pid) {
      currentPid = process.ppid;
      continue;
    }
    if (process.platform === 'win32') return false;
    try {
      const raw = execFileSync('/bin/ps', ['-o', 'ppid=', '-p', String(currentPid)], {
        encoding: 'utf8',
        stdio: ['ignore', 'pipe', 'ignore'],
      }).trim();
      currentPid = Number.parseInt(raw, 10);
    } catch {
      return false;
    }
  }
  return false;
}

function assertPermitNonceClaimedBySupervisor(
  permit: LabExecutionPermit,
  permitSha256: string,
  env: NodeJS.ProcessEnv,
) {
  const nonceDigest = sha256(permit.nonce);
  const claimPath = path.join(permit.evidenceDir, `.yiyu-lab-permit-nonce-${nonceDigest}.claimed.json`);
  const stat = fs.lstatSync(claimPath);
  if (!stat.isFile() || stat.isSymbolicLink() || (stat.mode & 0o222) !== 0) {
    throw new Error('隔离实验执行许可 nonce 认领回执类型无效');
  }
  const claim = JSON.parse(fs.readFileSync(claimPath, 'utf8')) as Record<string, unknown>;
  exactKeys(claim, ['schemaVersion', 'kind', 'nonceSha256', 'permitSha256', 'claimedAt', 'pid'], '隔离实验 nonce 认领回执');
  const lease = assertLabSupervisorLease(env);
  if (
    claim.schemaVersion !== 1
    || claim.kind !== 'yiyu.lifecycle-lab-permit-nonce-claim.v1'
    || claim.nonceSha256 !== nonceDigest
    || claim.permitSha256 !== permitSha256
    || typeof claim.claimedAt !== 'string'
    || !Number.isInteger(claim.pid)
    || claim.pid !== lease.supervisorPid
  ) throw new Error('隔离实验执行许可 nonce 认领回执与当前监督进程不一致');
}

function verifyFixtureManifest(permit: LabExecutionPermit) {
  const manifestRealPath = fs.realpathSync(permit.syntheticFixtureManifestPath);
  const manifestRelative = path.relative(permit.syntheticFixtureRoot, manifestRealPath);
  if (manifestRelative.startsWith('..') || path.isAbsolute(manifestRelative)) {
    throw new Error('合成资料清单必须位于合成资料根目录内');
  }
  const manifest = readReadOnlyJson(
    permit.syntheticFixtureManifestPath,
    permit.syntheticFixtureManifestSha256,
    '合成资料清单',
  ).parsed;
  exactKeys(manifest, ['schemaVersion', 'kind', 'files'], '合成资料清单');
  if (manifest.schemaVersion !== 1 || manifest.kind !== 'yiyu.synthetic-fixture-manifest.v1') {
    throw new Error('合成资料清单版本无效');
  }
  if (!Array.isArray(manifest.files)) throw new Error('合成资料清单 files 无效');
  const seen = new Set<string>();
  for (const item of manifest.files) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) throw new Error('合成资料清单条目无效');
    const entry = item as Record<string, unknown>;
    exactKeys(entry, ['relativePath', 'sha256', 'size'], '合成资料清单条目');
    if (
      typeof entry.relativePath !== 'string'
      || !entry.relativePath
      || path.isAbsolute(entry.relativePath)
      || entry.relativePath.split(/[\\/]/).includes('..')
      || typeof entry.sha256 !== 'string'
      || !HEX64.test(entry.sha256)
      || !Number.isInteger(entry.size)
      || Number(entry.size) < 0
      || seen.has(entry.relativePath)
    ) throw new Error('合成资料清单条目内容无效');
    seen.add(entry.relativePath);
    const filePath = path.resolve(permit.syntheticFixtureRoot, entry.relativePath);
    const relative = path.relative(permit.syntheticFixtureRoot, filePath);
    if (relative.startsWith('..') || path.isAbsolute(relative)) throw new Error('合成资料路径越界');
    const stat = fs.lstatSync(filePath);
    if (!stat.isFile() || stat.isSymbolicLink()) throw new Error('合成资料必须是普通文件且不得为软链接');
    const realFilePath = fs.realpathSync(filePath);
    const realRelative = path.relative(permit.syntheticFixtureRoot, realFilePath);
    if (realRelative.startsWith('..') || path.isAbsolute(realRelative) || realFilePath !== filePath) {
      throw new Error('合成资料路径包含软链接或越出合成资料根目录');
    }
    const raw = fs.readFileSync(realFilePath);
    if (raw.length !== entry.size || sha256(raw) !== entry.sha256) throw new Error('合成资料与签名清单不一致');
  }
}

/**
 * Resolve the only synthetic file that an approved document-QA import stage
 * may select.  This is deliberately narrower than a generic test file picker:
 * both versions must be present in the signed immutable manifest, must have the
 * same visible filename, and must contain different bytes.
 */
export function resolveAuthorizedDocqaLabImportFixture(
  loaded: LoadedLabExecutionPermit,
  stageId: string,
) {
  const role = DOCQA_LAB_IMPORT_STAGE_ROLE.get(stageId);
  if (!role) throw new Error('当前 LAB 阶段不允许自动选择导入资料');
  verifyFixtureManifest(loaded.permit);
  const manifest = readReadOnlyJson(
    loaded.permit.syntheticFixtureManifestPath,
    loaded.permit.syntheticFixtureManifestSha256,
    '合成资料清单',
  ).parsed;
  const files = manifest.files as Array<Record<string, unknown>>;
  const byRole = new Map<'v1' | 'v2', Record<string, unknown>>();
  for (const entry of files) {
    const relativePath = String(entry.relativePath || '');
    const segments = relativePath.split(/[\\/]/);
    const entryRole = segments.length === 2 && (segments[0] === 'v1' || segments[0] === 'v2')
      ? segments[0] as 'v1' | 'v2'
      : null;
    if (!entryRole || byRole.has(entryRole)) {
      throw new Error('文档问答 LAB 合成资料清单必须各含唯一 v1/v2 文件');
    }
    byRole.set(entryRole, entry);
  }
  if (files.length !== 2 || byRole.size !== 2) {
    throw new Error('文档问答 LAB 合成资料清单必须且只能包含 v1/v2 两份文件');
  }
  const v1 = byRole.get('v1')!;
  const v2 = byRole.get('v2')!;
  if (
    path.basename(String(v1.relativePath)) !== path.basename(String(v2.relativePath))
    || v1.sha256 === v2.sha256
  ) {
    throw new Error('文档问答 LAB 必须使用同名但内容不同的 v1/v2 合成资料');
  }
  return path.resolve(
    loaded.permit.syntheticFixtureRoot,
    String(byRole.get(role)!.relativePath),
  );
}

function loadLabExecutionPermitWithTrustRoot(
  env: NodeJS.ProcessEnv,
  expectedBuildReceiptDigest: string,
  publicKey: KeyObject,
  nowMs: number,
  claimNonce: boolean,
): LoadedLabExecutionPermit {
  const permitPath = String(env[LAB_EXECUTION_PERMIT_ENV] || '').trim();
  const permitSha256 = String(env[LAB_EXECUTION_PERMIT_SHA_ENV] || '').trim().toLowerCase();
  const loaded = readReadOnlyJson(permitPath, permitSha256, '隔离实验执行许可');
  exactKeys(loaded.parsed, PERMIT_KEYS, '隔离实验执行许可');
  verifyPermitSignature(loaded.parsed, publicKey);
  const permit = loaded.parsed as unknown as LabExecutionPermit;
  if (permit.schemaVersion !== 1 || permit.kind !== 'yiyu.lifecycle-lab-execution-permit.v1') {
    throw new Error('隔离实验执行许可版本无效');
  }
  if (!permit.experimentId || !NAMESPACE.test(permit.runNamespace)) throw new Error('实验编号或命名空间无效');
  const expectedNamespace = permit.experimentId.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '');
  if (permit.runNamespace !== expectedNamespace) throw new Error('实验命名空间没有由实验编号规范化派生');
  if (permit.allowedTier !== 'T1' || permit.allowedChain !== 'CHAIN-P0-DOC-QA-001') {
    throw new Error('隔离实验执行许可越出已批准 T1 文档链');
  }
  if (permit.remoteWritesEnabled !== false || permit.externalModelsEnabled !== false) {
    throw new Error('本隔离实验禁止远端写入和外部模型');
  }
  const hashFields = [
    permit.programManifestSha256,
    permit.candidateGoReceiptSha256,
    permit.userAuthorizationReceiptSha256,
    permit.riskPolicySha256,
    permit.buildReceiptDigest,
    permit.syntheticFixtureManifestSha256,
  ];
  if (hashFields.some((value) => typeof value !== 'string' || !HEX64.test(value))) {
    throw new Error('隔离实验执行许可包含无效 SHA-256');
  }
  if (permit.buildReceiptDigest !== expectedBuildReceiptDigest) {
    throw new Error('执行许可没有绑定当前已签名构建');
  }
  const directoryFields = [
    ['workbenchDataDir', 'YIYU_WORKBENCH_DATA_DIR'],
    ['cloudDataDir', 'YIYU_CLOUD_DATA_DIR'],
    ['evidenceDir', 'YIYU_LAB_EVIDENCE_DIR'],
  ] as const;
  for (const [field, envKey] of directoryFields) {
    const actual = canonicalExistingDirectory(permit[field], field);
    const expected = canonicalExistingDirectory(env[envKey], envKey);
    if (actual !== expected) throw new Error(`执行许可 ${field} 与启动目录不一致`);
    permit[field] = actual;
  }
  permit.syntheticFixtureRoot = canonicalExistingDirectory(permit.syntheticFixtureRoot, 'syntheticFixtureRoot');
  assertDisjointDirectoryScopes([
    ['workbenchDataDir', permit.workbenchDataDir],
    ['cloudDataDir', permit.cloudDataDir],
    ['evidenceDir', permit.evidenceDir],
    ['syntheticFixtureRoot', permit.syntheticFixtureRoot],
  ]);
  if (!path.isAbsolute(permit.syntheticFixtureManifestPath)) throw new Error('syntheticFixtureManifestPath 必须是绝对路径');
  const portFields = [
    ['rendererPort', 'YIYU_RENDERER_PORT'],
    ['backendPort', 'YIYU_BACKEND_PORT'],
    ['cloudBackendPort', 'YIYU_CLOUD_BACKEND_PORT'],
  ] as const;
  for (const [field, envKey] of portFields) {
    const actual = requiredPort(permit[field], field);
    if (actual !== Number(env[envKey])) throw new Error(`执行许可 ${field} 与启动端口不一致`);
  }
  const ports = [permit.rendererPort, permit.backendPort, permit.cloudBackendPort];
  if (new Set(ports).size !== ports.length) throw new Error('隔离实验端口必须互不相同');
  if (ports.some((value) => SHARED_RUNTIME_PORTS.has(value))) {
    throw new Error('隔离实验端口命中共享 DEV/可视化端口，拒绝启动');
  }
  if (!Array.isArray(permit.lockedDomains) || permit.lockedDomains.some((value) => typeof value !== 'string')) {
    throw new Error('执行许可 lockedDomains 无效');
  }
  const locked = new Set(permit.lockedDomains);
  if ([...REQUIRED_LOCKED_DOMAINS].some((domain) => !locked.has(domain))) {
    throw new Error('执行许可没有锁定全部禁止业务域');
  }
  verifyPermitTimeWindow(permit, nowMs);
  verifyBoundGovernanceArtifacts(permit);
  verifyFixtureManifest(permit);
  if (claimNonce) claimPermitNonce(permit, loaded.actualSha256);
  return { permit, permitPath: fs.realpathSync(permitPath), permitSha256: loaded.actualSha256 };
}

export function loadLabExecutionPermit(
  env: NodeJS.ProcessEnv,
  expectedBuildReceiptDigest: string,
): LoadedLabExecutionPermit {
  return loadLabExecutionPermitWithTrustRoot(
    env,
    expectedBuildReceiptDigest,
    LAB_EXECUTION_TRUST_ROOT,
    Date.now(),
    true,
  );
}

// Unit tests need a short-lived in-memory key so the repository never contains
// a production signing secret.  This test seam is intentionally not accepted
// by loadLabExecutionPermit, which always uses LAB_EXECUTION_TRUST_ROOT.
export function testOnlyLoadLabExecutionPermitWithPublicKey(
  env: NodeJS.ProcessEnv,
  expectedBuildReceiptDigest: string,
  publicKeyPem: string,
  nowMs: number,
): LoadedLabExecutionPermit {
  return loadLabExecutionPermitWithTrustRoot(
    env,
    expectedBuildReceiptDigest,
    createPublicKey(publicKeyPem),
    nowMs,
    true,
  );
}

export function startLabSupervisorLease(env: NodeJS.ProcessEnv, loaded: LoadedLabExecutionPermit) {
  const leasePath = path.join(loaded.permit.evidenceDir, 'supervisor-lease.json');
  if (fs.existsSync(leasePath)) throw new Error('证据目录已存在旧监督租约，拒绝复用');
  const token = randomBytes(32).toString('hex');
  // Stage on the same filesystem but outside the exact evidence inventory.
  // rename(2) then makes each refresh atomic for readers: they see either the
  // complete previous lease or the complete next lease, never a truncated
  // intermediate file and never an unauthorized *.tmp inside evidenceDir.
  const stagingPath = `${loaded.permit.evidenceDir}.supervisor-lease-staging-${process.pid}-${randomBytes(16).toString('hex')}`;
  const write = () => {
    const payload = {
      schemaVersion: 1,
      token,
      updatedAtMs: Date.now(),
      supervisorPid: process.pid,
    };
    const raw = `${JSON.stringify(payload)}\n`;
    fs.writeFileSync(stagingPath, raw, { encoding: 'utf8', flag: 'wx', mode: 0o600 });
    try {
      fs.renameSync(stagingPath, leasePath);
    } catch (error) {
      try { fs.unlinkSync(stagingPath); } catch { /* best-effort cleanup of this private staging file */ }
      throw error;
    }
  };
  write();
  env[LAB_SUPERVISOR_LEASE_ENV] = leasePath;
  env[LAB_SUPERVISOR_TOKEN_ENV] = token;
  const timer = setInterval(write, 1_000);
  timer.unref();
  return { leasePath, token, stop: () => clearInterval(timer) };
}

export function assertLabSupervisorLease(env: NodeJS.ProcessEnv, maxAgeMs = 5_000) {
  const leasePath = String(env[LAB_SUPERVISOR_LEASE_ENV] || '').trim();
  const token = String(env[LAB_SUPERVISOR_TOKEN_ENV] || '').trim();
  if (!path.isAbsolute(leasePath) || !token) throw new Error('实验室总监督租约环境缺失');
  const stat = fs.lstatSync(leasePath);
  if (!stat.isFile() || stat.isSymbolicLink() || (stat.mode & 0o077) !== 0) {
    throw new Error('实验室总监督租约类型或权限无效');
  }
  let parsed: Record<string, unknown> | undefined;
  let readError: unknown;
  for (let attempt = 0; attempt < 5 && !parsed; attempt += 1) {
    try {
      parsed = JSON.parse(fs.readFileSync(leasePath, 'utf8')) as Record<string, unknown>;
    } catch (error) {
      readError = error;
      if (attempt < 4) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 2);
    }
  }
  if (!parsed) throw readError instanceof Error ? readError : new Error('实验室总监督租约无法读取');
  exactKeys(parsed, ['schemaVersion', 'token', 'updatedAtMs', 'supervisorPid'], '实验室总监督租约');
  if (
    parsed.schemaVersion !== 1
    || parsed.token !== token
    || !Number.isInteger(parsed.updatedAtMs)
    || Number(parsed.updatedAtMs) <= 0
    || Date.now() - Number(parsed.updatedAtMs) > maxAgeMs
    || Number(parsed.updatedAtMs) > Date.now() + 2_000
    || !Number.isInteger(parsed.supervisorPid)
    || !processIsCurrentOrAncestor(Number(parsed.supervisorPid))
  ) throw new Error('实验室总监督租约无效或已过期');
  return parsed as {
    schemaVersion: 1;
    token: string;
    updatedAtMs: number;
    supervisorPid: number;
  };
}

/**
 * Verify the exact post-claim/pre-Electron startup state.  A phase flag alone
 * is insufficient: the signed permit, immutable nonce receipt, live ancestor
 * lease and exact two-file inventory must all agree.
 */
export function assertSupervisedLabStartupEvidence(
  env: NodeJS.ProcessEnv,
  loaded: LoadedLabExecutionPermit,
) {
  assertPermitNonceClaimedBySupervisor(loaded.permit, loaded.permitSha256, env);
  const lease = assertLabSupervisorLease(env);
  const leasePath = fs.realpathSync(String(env[LAB_SUPERVISOR_LEASE_ENV] || ''));
  if (path.dirname(leasePath) !== loaded.permit.evidenceDir) {
    throw new Error('实验室总监督租约不属于本次签名许可的证据目录');
  }
  if (Number(lease.supervisorPid) <= 1) throw new Error('实验室总监督进程编号无效');
  const expectedNames = [
    `.yiyu-lab-permit-nonce-${sha256(loaded.permit.nonce)}.claimed.json`,
    path.basename(leasePath),
  ].sort();
  const actualNames = fs.readdirSync(loaded.permit.evidenceDir).sort();
  if (JSON.stringify(actualNames) !== JSON.stringify(expectedNames)) {
    throw new Error('子进程启动前证据目录含有未授权文件或缺少监督凭证');
  }
  return loaded;
}

export function loadSupervisedLabExecutionPermit(
  env: NodeJS.ProcessEnv,
  expectedBuildReceiptDigest: string,
) {
  const loaded = loadLabExecutionPermitWithTrustRoot(
    env,
    expectedBuildReceiptDigest,
    LAB_EXECUTION_TRUST_ROOT,
    Date.now(),
    false,
  );
  return assertSupervisedLabStartupEvidence(env, loaded);
}

function writeOrVerifyReadOnlyPair(targets: string[], raw: string, expectedShaOnResume: string | undefined) {
  const digest = sha256(raw);
  if (expectedShaOnResume) {
    if (!HEX64.test(expectedShaOnResume) || digest !== expectedShaOnResume) {
      throw new Error('恢复时实验权威绑定与外部指纹不一致');
    }
    for (const target of targets) {
      const current = readReadOnlyJson(target, expectedShaOnResume, '实验权威绑定');
      if (current.raw.toString('utf8') !== raw) throw new Error('恢复时双目录实验权威绑定不一致');
    }
    return digest;
  }
  for (const target of targets) {
    fs.writeFileSync(target, raw, { encoding: 'utf8', flag: 'wx', mode: 0o444 });
    try { fs.chmodSync(target, 0o444); } catch { /* exclusive create remains authoritative */ }
  }
  return digest;
}

export function writeImmutableLabAuthorityBinding(
  config: LifecycleLabRuntimeConfig,
  metadata: { runtimeManifestPath: string; runtimeRunId: string },
  env: NodeJS.ProcessEnv,
) {
  // A resumed process needs a new session receipt chained to a proven clean
  // shutdown.  Reconstructing an old binding with a new runtime id/timestamp
  // would only look verified while being cryptographically impossible to
  // match.  Keep resume closed until that v2 contract is frozen.
  if (config.lifecycleLabStartupMode === 'resume') {
    throw new Error('隔离实验恢复合同尚未冻结；必须使用新的 fresh 运行和新授权回执');
  }
  const buildReceiptDigest = String(env.YIYU_LAB_BUILD_RECEIPT_DIGEST || '').trim().toLowerCase();
  // The supervisor exclusively claims the nonce before it spawns Electron.
  // The child must re-verify the same signed bytes and prove the immutable
  // claim belongs to its live ancestor; claiming again would reject every
  // legitimate launch as a replay, while omitting this proof would permit a
  // direct child bypass of the one-time authorization.
  const loaded = loadSupervisedLabExecutionPermit(env, buildReceiptDigest);
  const runtimeManifestRaw = fs.readFileSync(metadata.runtimeManifestPath);
  const leasePath = String(env[LAB_SUPERVISOR_LEASE_ENV] || '').trim();
  const leaseToken = String(env[LAB_SUPERVISOR_TOKEN_ENV] || '').trim();
  if (!path.isAbsolute(leasePath) || !leaseToken) throw new Error('缺少总监督租约，拒绝签发实验权威绑定');
  if (path.dirname(fs.realpathSync(leasePath)) !== loaded.permit.evidenceDir) {
    throw new Error('总监督租约不属于本次证据目录');
  }
  const payload = {
    schemaVersion: 1,
    kind: 'yiyu.lifecycle-lab-authority-binding.v1',
    experimentId: loaded.permit.experimentId,
    runNamespace: loaded.permit.runNamespace,
    runtimeRunId: metadata.runtimeRunId,
    runtimeManifestSha256: sha256(runtimeManifestRaw),
    authorizationPermitSha256: loaded.permitSha256,
    programManifestSha256: loaded.permit.programManifestSha256,
    candidateGoReceiptSha256: loaded.permit.candidateGoReceiptSha256,
    userAuthorizationReceiptSha256: loaded.permit.userAuthorizationReceiptSha256,
    riskPolicySha256: loaded.permit.riskPolicySha256,
    buildReceiptDigest,
    workbenchDataDir: config.workbenchDataDir,
    cloudDataDir: config.cloudDataDir,
    evidenceDir: config.evidenceDir,
    syntheticFixtureRoot: loaded.permit.syntheticFixtureRoot,
    syntheticFixtureManifestPath: loaded.permit.syntheticFixtureManifestPath,
    syntheticFixtureManifestSha256: loaded.permit.syntheticFixtureManifestSha256,
    supervisorLeasePath: fs.realpathSync(leasePath),
    supervisorLeaseTokenSha256: sha256(leaseToken),
    rendererPort: config.rendererPort,
    backendPort: config.backendPort,
    cloudBackendPort: config.cloudBackendPort,
    allowedTier: loaded.permit.allowedTier,
    allowedChain: loaded.permit.allowedChain,
    remoteWritesEnabled: false,
    externalModelsEnabled: false,
    lockedDomains: [...loaded.permit.lockedDomains].sort(),
    issuedAt: new Date().toISOString(),
  };
  const raw = `${JSON.stringify(payload, null, 2)}\n`;
  const targets = [
    path.join(config.workbenchDataDir, LAB_RUNTIME_BINDING_FILE),
    path.join(config.cloudDataDir, LAB_RUNTIME_BINDING_FILE),
  ];
  const digest = writeOrVerifyReadOnlyPair(targets, raw, undefined);
  env[LAB_RUNTIME_BINDING_ENV] = targets[0];
  env[LAB_RUNTIME_BINDING_SHA_ENV] = digest;
  return { bindingPath: targets[0], bindingSha256: digest };
}
