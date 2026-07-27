#!/usr/bin/env node

import { createHash, randomBytes } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { canonicalLabExecutionPermitSigningBytes } from '../build/main/labExecutionAuthority.js';
import { verifyLabBuildIdentity } from './lab-build-identity.mjs';

// This module deliberately stops one boundary before authority: it creates a
// canonical request for an external signer, never a signature or executable
// permit.  The signer and the runtime must independently repeat these checks.

const HEX64 = /^[a-f0-9]{64}$/;
const NONCE = /^[A-Za-z0-9_-]{32,128}$/;
const CONTRACT_ID = 'YIYU-LAB-RUNTIME-AUTHORITY-CONTRACT-v2.0.0';
const PROGRAM_ID = 'YIYU-DB-HIGHWAY-V2-20260721';
const SIGNING_KEY_ID = 'yiyu-lab-execution-ed25519-20260722-01';
const REQUEST_KIND = 'yiyu.lifecycle-lab-execution-signing-request.v1';
const INPUT_KIND = 'yiyu.lifecycle-lab-execution-signing-request-input.v1';
const PERMIT_KIND = 'yiyu.lifecycle-lab-execution-permit.v1';
const CANDIDATE_KIND = 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_GO';
const SHARED_PORTS = new Set([4173, 4174, 47829, 47830, 47831, 47832, 8080]);
const LOCKED_DOMAINS = ['tasks','task_collaborators','task_lists','task_tags','task_settings','task_views','plans','calendar','event_lines'];
const INPUT_KEYS = [
  'backendPort','buildIdentityReceiptPath','buildIdentityReceiptSha256','candidateGoReceiptPath','candidateGoReceiptSha256',
  'cloudBackendPort','cloudDataDir','evidenceDir','experimentId','kind','lockedDomains','programManifestPath','programManifestSha256',
  'projectRoot','rendererPort','riskPolicyPath','riskPolicySha256','runNamespace','schemaVersion','syntheticFixtureManifestPath',
  'syntheticFixtureManifestSha256','syntheticFixtureRoot','userAuthorizationReceiptPath','userAuthorizationReceiptSha256','workbenchDataDir',
];
const REQUEST_KEYS = ['buildIdentityReceiptPath','buildIdentityReceiptSha256','buildReceiptDigest','canonicalUnsignedPermitSha256','generatedAt','kind','runtimeAuthorityContractId','schemaVersion','signingBoundary','status','unsignedPermit'];
const UNSIGNED_PERMIT_KEYS = [
  'allowedChain','allowedTier','backendPort','buildReceiptDigest','candidateGoReceiptPath','candidateGoReceiptSha256','cloudBackendPort',
  'cloudDataDir','evidenceDir','experimentId','expiresAt','externalModelsEnabled','issuedAt','kind','lockedDomains','nonce','programManifestPath',
  'programManifestSha256','remoteWritesEnabled','rendererPort','riskPolicyPath','riskPolicySha256','runNamespace','schemaVersion','signatureAlgorithm',
  'signingKeyId','syntheticFixtureManifestPath','syntheticFixtureManifestSha256','syntheticFixtureRoot','userAuthorizationReceiptPath',
  'userAuthorizationReceiptSha256','workbenchDataDir',
];

export class LabExecutionSigningRequestError extends Error {
  constructor(code, message, details = {}) {
    super(message);
    this.name = 'LabExecutionSigningRequestError';
    this.code = code;
    this.details = details;
  }
}

const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');

export function canonicalJson(value) {
  if (value === null || typeof value === 'boolean' || typeof value === 'string') return JSON.stringify(value);
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) throw new LabExecutionSigningRequestError('non_canonical_number', '规范 JSON 不能包含非有限数值');
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (!value || typeof value !== 'object') throw new LabExecutionSigningRequestError('non_canonical_value', '规范 JSON 包含不可序列化值');
  return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(',')}}`;
}

function record(value, label) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) fail('invalid_object', `${label} 必须是对象`);
  return value;
}

function exact(value, keys, label) {
  const object = record(value, label);
  const actual = Object.keys(object).sort();
  const expected = [...keys].sort();
  if (JSON.stringify(actual) !== JSON.stringify(expected)) fail('unknown_or_missing_field', `${label} 字段集合不属于固定合同`, { actual, expected });
  return object;
}

function fail(code, message, details = {}) {
  throw new LabExecutionSigningRequestError(code, message, details);
}

function digest(value, label) {
  if (typeof value !== 'string' || !HEX64.test(value)) fail('invalid_sha256', `${label} 不是有效 SHA-256`);
  return value;
}

function string(value, label) {
  if (typeof value !== 'string' || value.length === 0) fail('invalid_string', `${label} 无效`);
  return value;
}

function strings(value, label) {
  if (!Array.isArray(value) || value.some((item) => typeof item !== 'string')) fail('invalid_array', `${label} 必须是字符串数组`);
  return value;
}

function sameArray(actual, expected, label) {
  if (JSON.stringify(actual) !== JSON.stringify(expected)) fail('boundary_mismatch', `${label} 与固定边界不一致`);
}

function regularReadonlyFile(target, label) {
  if (typeof target !== 'string' || !path.isAbsolute(target)) fail('invalid_path', `${label} 必须是绝对路径`);
  let stat;
  try { stat = fs.lstatSync(target); } catch { fail('missing_file', `${label} 不存在`); }
  if (!stat.isFile() || stat.isSymbolicLink()) fail('unsafe_file', `${label} 必须是普通文件且不得为软链接`);
  if ((stat.mode & 0o222) !== 0) fail('mutable_file', `${label} 必须冻结为只读文件`);
  return fs.realpathSync(target);
}

function existingDirectory(target, label) {
  if (typeof target !== 'string' || !path.isAbsolute(target)) fail('invalid_path', `${label} 必须是绝对路径`);
  let stat;
  try { stat = fs.lstatSync(target); } catch { fail('missing_directory', `${label} 不存在`); }
  if (!stat.isDirectory() || stat.isSymbolicLink()) fail('unsafe_directory', `${label} 必须是非软链接目录`);
  return fs.realpathSync(target);
}

function assertDisjointDirectoryScopes(entries) {
  for (let leftIndex = 0; leftIndex < entries.length; leftIndex += 1) {
    const [leftLabel, leftPath] = entries[leftIndex];
    for (let rightIndex = leftIndex + 1; rightIndex < entries.length; rightIndex += 1) {
      const [rightLabel, rightPath] = entries[rightIndex];
      const leftToRight = path.relative(leftPath, rightPath);
      const rightToLeft = path.relative(rightPath, leftPath);
      const rightInsideLeft = leftToRight === '' || (!leftToRight.startsWith('..') && !path.isAbsolute(leftToRight));
      const leftInsideRight = rightToLeft === '' || (!rightToLeft.startsWith('..') && !path.isAbsolute(rightToLeft));
      if (rightInsideLeft || leftInsideRight) {
        fail('directory_scope_overlap', `${leftLabel} 与 ${rightLabel} 不得相同或互相嵌套`);
      }
    }
  }
}

function readJson(target, expectedDigest, label) {
  const real = regularReadonlyFile(target, label);
  const raw = fs.readFileSync(real);
  if (sha256(raw) !== digest(expectedDigest, `${label} 指纹`)) fail('artifact_drift', `${label} 内容与外部指纹不一致`);
  try { return { path: real, value: record(JSON.parse(raw.toString('utf8')), label), raw }; }
  catch (error) {
    if (error instanceof LabExecutionSigningRequestError) throw error;
    fail('invalid_json', `${label} 不是有效 JSON`);
  }
}

function port(value, label) {
  if (!Number.isInteger(value) || value < 1024 || value > 65535 || SHARED_PORTS.has(value)) fail('unsafe_port', `${label} 无效或属于共享 DEV/可视化端口`);
  return value;
}

function assertPortFree(value, label) {
  const result = spawnSync('/usr/sbin/lsof', ['-nP', `-iTCP:${value}`, '-sTCP:LISTEN'], { encoding: 'utf8' });
  if (result.error || (result.status !== 0 && result.status !== 1)) fail('port_probe_failed', `${label} 无法完成本机监听状态复核`);
  if (result.status === 0) fail('port_in_use', `${label} 当前已被进程监听，拒绝生成签发请求`);
}

function assertNoSharedPath(value, label, forbidden = []) {
  const lower = value.toLowerCase();
  const fixed = ['application support/yiyuthinktankworkbench2','candidate-runtime-20260720','cycle004-run002','cycle004-run003','client_e82601d965','sbx_local_default','shared dev'];
  for (const fragment of [...fixed, ...forbidden].filter((item) => typeof item === 'string')) {
    if (fragment && lower.includes(fragment.toLowerCase())) fail('shared_dev_path', `${label} 命中禁止的共享 DEV/旧实验路径片段`, { fragment });
  }
}

function sameRealPath(left, right) {
  return typeof left === 'string' && typeof right === 'string' && fs.realpathSync(left) === fs.realpathSync(right);
}

function exactCategory(value, label) {
  const category = exact(value, ['digest','fileCount','files'], label);
  digest(category.digest, `${label}.digest`);
  if (!Number.isInteger(category.fileCount) || category.fileCount < 1 || !Array.isArray(category.files) || category.files.length !== category.fileCount) fail('invalid_build_identity', `${label} 文件计数无效`);
  const seen = new Set();
  const hash = createHash('sha256');
  for (const item of category.files) {
    const entry = exact(item, ['path','sha256','size'], `${label} 条目`);
    if (typeof entry.path !== 'string' || !entry.path || path.isAbsolute(entry.path) || entry.path.split(/[\\/]/).includes('..') || seen.has(entry.path)) fail('invalid_build_identity', `${label} 条目路径无效`);
    if (!Number.isInteger(entry.size) || entry.size < 0) fail('invalid_build_identity', `${label} 条目大小无效`);
    digest(entry.sha256, `${label} 条目指纹`);
    seen.add(entry.path);
    hash.update(`${entry.path}\0${entry.size}\0${entry.sha256}\n`);
  }
  if (hash.digest('hex') !== category.digest) fail('invalid_build_identity', `${label} 分类摘要无效`);
  return category;
}

function inspectBuildIdentity(input, verifyIdentity) {
  const expectedPath = path.join(path.resolve(input.projectRoot), 'build', 'lab-build-identity.json');
  const actualPath = fs.realpathSync(input.buildIdentityReceiptPath);
  if (actualPath !== expectedPath) fail('wrong_build_identity_path', '构建身份回执不在当前项目固定位置', { actual: actualPath, expected: expectedPath });
  const loaded = readJson(input.buildIdentityReceiptPath, input.buildIdentityReceiptSha256, '构建身份回执');
  const receipt = exact(loaded.value, ['compiled','dependencies','kind','receiptDigest','schemaVersion','source'], '构建身份回执');
  if (receipt.schemaVersion !== 1 || receipt.kind !== 'yiyu-lifecycle-lab-build-identity') fail('invalid_build_identity', '构建身份回执版本无效');
  const source = exactCategory(receipt.source, '构建身份 source');
  const dependencies = exactCategory(receipt.dependencies, '构建身份 dependencies');
  const compiled = exactCategory(receipt.compiled, '构建身份 compiled');
  digest(receipt.receiptDigest, '构建身份 receiptDigest');
  const core = { schemaVersion: receipt.schemaVersion, kind: receipt.kind, source, dependencies, compiled };
  if (sha256(JSON.stringify(core)) !== receipt.receiptDigest) fail('invalid_build_identity', '构建身份内部摘要无效');
  const verified = verifyIdentity(input.projectRoot, { expectedReceiptDigest: receipt.receiptDigest });
  if (verified.receiptDigest !== receipt.receiptDigest || verified.sourceDigest !== source.digest || verified.dependencyDigest !== dependencies.digest || verified.compiledDigest !== compiled.digest) fail('build_identity_drift', '当前源码、依赖或编译产物与冻结身份不一致');
  return { receipt, source, dependencies, compiled, path: loaded.path };
}

function assertSourceSnapshot(value, sourceCategory, label) {
  const snapshot = record(value, label);
  if (Object.keys(snapshot).length === 0) fail('empty_snapshot', `${label} 不能为空`);
  const source = new Map(sourceCategory.files.map((entry) => [entry.path, entry.sha256]));
  for (const [relative, hash] of Object.entries(snapshot)) {
    if (!source.has(relative) || source.get(relative) !== hash) fail('source_snapshot_drift', `${label} 与当前构建源码不一致`, { relative });
  }
  return snapshot;
}

function verifyFixture(rootValue, manifestPath, manifestSha) {
  const root = existingDirectory(rootValue, '合成资料根目录');
  const loaded = readJson(manifestPath, manifestSha, '合成资料清单');
  const relativeManifest = path.relative(root, loaded.path);
  if (relativeManifest.startsWith('..') || path.isAbsolute(relativeManifest)) fail('fixture_escape', '合成资料清单不在合成资料根目录内');
  const manifest = exact(loaded.value, ['files','kind','schemaVersion'], '合成资料清单');
  if (manifest.schemaVersion !== 1 || manifest.kind !== 'yiyu.synthetic-fixture-manifest.v1' || !Array.isArray(manifest.files) || manifest.files.length === 0) fail('invalid_fixture_manifest', '合成资料清单版本或条目无效');
  const seen = new Set();
  for (const item of manifest.files) {
    const entry = exact(item, ['relativePath','sha256','size'], '合成资料条目');
    if (typeof entry.relativePath !== 'string' || !entry.relativePath || path.isAbsolute(entry.relativePath) || entry.relativePath.split(/[\\/]/).includes('..') || seen.has(entry.relativePath)) fail('invalid_fixture_entry', '合成资料相对路径无效');
    digest(entry.sha256, '合成资料指纹');
    if (!Number.isInteger(entry.size) || entry.size < 0) fail('invalid_fixture_entry', '合成资料大小无效');
    seen.add(entry.relativePath);
    const target = path.resolve(root, entry.relativePath);
    const relative = path.relative(root, target);
    if (relative.startsWith('..') || path.isAbsolute(relative)) fail('fixture_escape', '合成资料路径越界');
    const stat = fs.lstatSync(target);
    if (!stat.isFile() || stat.isSymbolicLink()) fail('unsafe_fixture', '合成资料必须是普通文件且不得为软链接');
    const realTarget = fs.realpathSync(target);
    const realRelative = path.relative(root, realTarget);
    if (realRelative.startsWith('..') || path.isAbsolute(realRelative) || realTarget !== target) {
      fail('fixture_escape', '合成资料路径包含软链接或越出合成资料根目录');
    }
    const raw = fs.readFileSync(realTarget);
    if (raw.length !== entry.size || sha256(raw) !== entry.sha256) fail('fixture_drift', '合成资料与清单不一致');
  }
  return { root, path: loaded.path };
}

function closeGovernance(input, build) {
  const programLoaded = readJson(input.programManifestPath, input.programManifestSha256, '架构程序清单');
  const program = exact(programLoaded.value, ['change_receipts','created_at','evidence','explicit_non_authorizations','governance_capability_matrix','governance_state_machine','governance_trust_root','inputs','open_blockers','parent','program_id','runtime_authority_contract_id','state','version'], '架构程序清单');
  if (program.program_id !== PROGRAM_ID || program.version !== '0.3.0' || program.state !== 'CANDIDATE_AUTHORIZED' || program.runtime_authority_contract_id !== CONTRACT_ID) fail('program_not_authorized', '架构程序清单不是 0.3.0 运行时授权候选');
  exact(program.parent, ['path','sha256'], '架构程序 parent');
  for (const key of ['governance_state_machine','governance_capability_matrix','governance_trust_root']) exact(program[key], ['path','sha256'], `架构程序 ${key}`);
  if (!Array.isArray(program.change_receipts) || !Array.isArray(program.inputs) || !Array.isArray(program.evidence)) fail('invalid_program_manifest', '架构程序数组结构无效');
  for (const item of program.change_receipts) exact(item, ['path','receipt_id','receipt_type','sha256'], '架构程序 change_receipt');
  for (const item of program.inputs) exact(item, ['disposition','input_id','path','sha256'], '架构程序 input');
  for (const item of program.evidence) exact(item, ['claim','evidence_id','kind'], '架构程序 evidence');
  const nonAuth = strings(program.explicit_non_authorizations, '架构程序禁止项');
  for (const value of ['no shared DEV read or write','no external model call']) if (!nonAuth.includes(value)) fail('program_boundary_missing', `架构程序禁止项缺少 ${value}`);

  const candidateLoaded = readJson(input.candidateGoReceiptPath, input.candidateGoReceiptSha256, 'Candidate GO 回执');
  const candidate = exact(candidateLoaded.value, ['authorization_spec_sha256','build_identity_receipt_digest','direct_user_execution_receipt_sha256','go_scope','locked_domains','mechanical_evidence','non_authorizations','real_database_reads','real_database_writes','risk_policy_sha256','run_id','source_snapshot','stable_id','task_domain_baseline_sha256','verdict'], 'Candidate GO 回执');
  const mechanical = exact(candidate.mechanical_evidence, ['build_identity_verified','external_models_enabled','fresh_targets_absent','isolated_runtime_and_build_tests','ports_free','remote_writes_enabled','source_snapshot_verified','task_domain_safety_baseline'], 'Candidate GO 机械证据');
  const taskSafety = exact(mechanical.task_domain_safety_baseline, ['failed','passed_rules','unresolved_cards_locked'], '任务域安全证据');
  const isolatedTests = exact(mechanical.isolated_runtime_and_build_tests, ['failed','node_passed'], '隔离构建测试证据');
  if (candidate.verdict !== 'GO' || candidate.run_id !== input.experimentId || candidate.go_scope !== 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_ONLY' || candidate.real_database_reads !== 0 || candidate.real_database_writes !== 0 || candidate.build_identity_receipt_digest !== build.receipt.receiptDigest || mechanical.build_identity_verified !== true || mechanical.source_snapshot_verified !== true || mechanical.external_models_enabled !== false || mechanical.remote_writes_enabled !== false || mechanical.fresh_targets_absent !== 3 || taskSafety.failed !== 0 || taskSafety.unresolved_cards_locked !== true || !Number.isInteger(taskSafety.passed_rules) || taskSafety.passed_rules < 1 || isolatedTests.failed !== 0 || !Number.isInteger(isolatedTests.node_passed) || isolatedTests.node_passed < 1) fail('candidate_go_invalid', 'Candidate GO 没有闭合一次性 T1 合成实验');
  sameArray(candidate.locked_domains, LOCKED_DOMAINS, 'Candidate GO 锁定域');
  sameArray(mechanical.ports_free, [input.rendererPort,input.backendPort,input.cloudBackendPort], 'Candidate GO 空闲端口证据');
  const candidateSnapshot = assertSourceSnapshot(candidate.source_snapshot, build.source, 'Candidate GO 源码快照');
  for (const value of ['shared_DEV','real_user_data','real_database_migration','production_cutover']) if (!candidate.non_authorizations.includes(value)) fail('candidate_boundary_missing', `Candidate GO 禁止项缺少 ${value}`);
  const candidateBindings = program.change_receipts.filter((item) => item.receipt_type === CANDIDATE_KIND && sameRealPath(item.path, candidateLoaded.path) && item.sha256 === input.candidateGoReceiptSha256);
  if (candidateBindings.length !== 1) fail('candidate_not_bound', '架构程序没有且仅有一条 Candidate GO 绑定');

  const userLoaded = readJson(input.userAuthorizationReceiptPath, input.userAuthorizationReceiptSha256, '用户授权回执');
  const user = exact(userLoaded.value, ['approved_by','bound_authorization','canonical_terminology','direct_user_instructions','explicit_non_authorizations','program_id','program_target_version','stable_id','status'], '用户授权回执');
  const bound = exact(user.bound_authorization, ['path','run_id','scope','sha256'], '用户授权 bound_authorization');
  const terminology = exact(user.canonical_terminology, ['event_line_zh','legacy_alias_policy','status'], '用户授权术语');
  if (user.status !== 'RECORDED_DIRECT_USER_INSTRUCTIONS' || user.approved_by !== '用户' || user.program_id !== PROGRAM_ID || user.program_target_version !== '0.3.0' || bound.run_id !== input.experimentId || bound.scope !== candidate.go_scope || terminology.event_line_zh !== '事件线' || terminology.status !== 'CANONICAL' || terminology.legacy_alias_policy !== 'HISTORICAL_EVIDENCE_ONLY') fail('user_authorization_invalid', '用户授权回执没有闭合 run004/事件线规范');
  for (const value of ['共享 DEV 写入或破坏性测试','真实用户资料或真实客户资料','外部模型调用']) if (!user.explicit_non_authorizations.includes(value)) fail('user_boundary_missing', `用户授权禁止项缺少 ${value}`);

  const authLoaded = readJson(bound.path, bound.sha256, '一次性实验授权规格');
  const auth = exact(authLoaded.value, ['authorization_boundary','first_chain','fresh_runtime','frozen_build_identity','hard_rejections','locked_domains','one_time_fixture_policy','reason_for_new_run_zh','source_snapshot','stable_id','status','success_definition_zh','title_zh'], '一次性实验授权规格');
  const authorizationBoundary = exact(auth.authorization_boundary, ['allowed','approved_by','candidate_go','candidate_go_kind','direct_instruction_zh','forbidden','scope'], '授权规格 authorization_boundary');
  const fresh = exact(auth.fresh_runtime, ['backend_port','cloud_backend_port','cloud_data_dir','evidence_dir','renderer_port','reuse_or_resume','run_id','workbench_data_dir'], '授权规格 fresh_runtime');
  const frozen = exact(auth.frozen_build_identity, ['compiled_digest','dependencies_digest','receipt_digest','source_digest'], '授权规格 frozen_build_identity');
  const hard = exact(auth.hard_rejections, ['forbidden_path_fragments','forbidden_ports','real_user_data_forbidden','shared_dev_forbidden'], '授权规格 hard_rejections');
  const fixturePolicy = exact(auth.one_time_fixture_policy, ['ai_generated_data_authority','data_class','external_models_enabled','prohibit_real_names_and_real_content','run_namespace'], '授权规格 fixture_policy');
  if (auth.status !== 'ACTIVE' || auth.first_chain !== 'CHAIN-P0-DOC-QA-001' || authorizationBoundary.candidate_go !== true || authorizationBoundary.candidate_go_kind !== CANDIDATE_KIND || authorizationBoundary.scope !== candidate.go_scope || fresh.reuse_or_resume !== false || fresh.run_id !== input.experimentId || fixturePolicy.data_class !== 'SYNTHETIC_ONLY' || fixturePolicy.external_models_enabled !== false || fixturePolicy.prohibit_real_names_and_real_content !== true || fixturePolicy.ai_generated_data_authority !== 'CANDIDATE_ONLY' || fixturePolicy.run_namespace !== input.runNamespace || hard.shared_dev_forbidden !== true || hard.real_user_data_forbidden !== true) fail('authorization_spec_invalid', '一次性实验授权规格没有闭合合成/隔离边界');
  sameArray(auth.locked_domains, LOCKED_DOMAINS, '授权规格锁定域');
  if ([input.rendererPort,input.backendPort,input.cloudBackendPort].some((value) => hard.forbidden_ports.includes(value))) fail('forbidden_port', '授权端口命中授权规格禁止端口');
  if (existingDirectory(fresh.workbench_data_dir, '授权 workbench_data_dir') !== input.workbenchDataDir || existingDirectory(fresh.cloud_data_dir, '授权 cloud_data_dir') !== input.cloudDataDir || existingDirectory(fresh.evidence_dir, '授权 evidence_dir') !== input.evidenceDir || fresh.renderer_port !== input.rendererPort || fresh.backend_port !== input.backendPort || fresh.cloud_backend_port !== input.cloudBackendPort) fail('runtime_boundary_mismatch', '请求运行边界与授权规格不一致');
  if (frozen.receipt_digest !== build.receipt.receiptDigest || frozen.source_digest !== build.source.digest || frozen.dependencies_digest !== build.dependencies.digest || frozen.compiled_digest !== build.compiled.digest) fail('frozen_build_mismatch', '授权规格构建身份与当前构建不一致');
  if (canonicalJson(auth.source_snapshot) !== canonicalJson(candidateSnapshot)) fail('source_snapshot_mismatch', '授权规格与 Candidate GO 源码快照不一致');
  for (const value of [input.workbenchDataDir,input.cloudDataDir,input.evidenceDir,input.syntheticFixtureRoot]) assertNoSharedPath(value, '实验目录', hard.forbidden_path_fragments);

  const riskLoaded = readJson(input.riskPolicyPath, input.riskPolicySha256, '风险策略');
  const risk = exact(riskLoaded.value, ['ai_randomness_controls','authorization','cycle004_run004_scope','evidence_rules','known_failure_isolation','north_star','promotion_rule','risk_tiers','stable_id','status','title_zh'], '风险策略');
  const riskAuthorization = exact(risk.authorization, ['direct_user_execution_receipt_path','direct_user_execution_receipt_sha256','kind','run_id','source_path','source_sha256'], '风险策略 authorization');
  const scope = exact(risk.cycle004_run004_scope, ['allowed_domains','first_chain','locked_domains','reason_for_locked_domains_zh','tier'], '风险策略 scope');
  const randomness = exact(risk.ai_randomness_controls, ['ai_generated_data_authority','deterministic_first','external_models_enabled','repeat_count_when_ai_is_later_enabled','required_bindings','single_variable_experiment'], '风险策略 AI 随机性控制');
  exact(risk.evidence_rules, ['button_reacted_is_success','model_text_is_authority','processed_or_completed_is_success','require_frontend_server_database_cross_check','require_negative_and_replay_tests'], '风险策略 evidence_rules');
  exact(risk.known_failure_isolation, ['fixed_before_run004','run003_reuse_forbidden','run003_status'], '风险策略 known_failure_isolation');
  if (risk.status !== 'ACTIVE' || riskAuthorization.run_id !== input.experimentId || riskAuthorization.kind !== CANDIDATE_KIND || !sameRealPath(riskAuthorization.source_path, authLoaded.path) || riskAuthorization.source_sha256 !== bound.sha256 || !sameRealPath(riskAuthorization.direct_user_execution_receipt_path, userLoaded.path) || riskAuthorization.direct_user_execution_receipt_sha256 !== input.userAuthorizationReceiptSha256 || scope.tier !== 'T1_SYNTHETIC_DISPOSABLE_CANDIDATE' || scope.first_chain !== 'CHAIN-P0-DOC-QA-001' || randomness.external_models_enabled !== false || randomness.ai_generated_data_authority !== 'CANDIDATE_ONLY' || randomness.deterministic_first !== true || randomness.single_variable_experiment !== true) fail('risk_policy_invalid', '风险策略没有闭合 T1/确定性/零外部模型边界');
  sameArray(scope.locked_domains, LOCKED_DOMAINS, '风险策略锁定域');
  if (candidate.authorization_spec_sha256 !== bound.sha256 || candidate.direct_user_execution_receipt_sha256 !== input.userAuthorizationReceiptSha256 || candidate.risk_policy_sha256 !== input.riskPolicySha256) fail('governance_hash_chain_broken', 'Candidate GO 没有绑定授权、用户回执和风险策略原件');
  return { programLoaded, candidateLoaded, userLoaded, riskLoaded, authLoaded };
}

function normalizeInput(raw) {
  const input = exact(raw, INPUT_KEYS, '签发请求输入');
  if (input.schemaVersion !== 1 || input.kind !== INPUT_KIND || input.experimentId !== 'cycle004-run004' || input.runNamespace !== 'cycle004_run004') fail('wrong_run', '只允许 cycle004-run004 一次性实验');
  if (!path.isAbsolute(input.projectRoot)) fail('invalid_project_root', 'projectRoot 必须是绝对路径');
  input.projectRoot = fs.realpathSync(input.projectRoot);
  input.workbenchDataDir = existingDirectory(input.workbenchDataDir, 'workbenchDataDir');
  input.cloudDataDir = existingDirectory(input.cloudDataDir, 'cloudDataDir');
  input.evidenceDir = existingDirectory(input.evidenceDir, 'evidenceDir');
  input.syntheticFixtureRoot = existingDirectory(input.syntheticFixtureRoot, 'syntheticFixtureRoot');
  assertDisjointDirectoryScopes([
    ['workbenchDataDir', input.workbenchDataDir],
    ['cloudDataDir', input.cloudDataDir],
    ['evidenceDir', input.evidenceDir],
    ['syntheticFixtureRoot', input.syntheticFixtureRoot],
  ]);
  input.rendererPort = port(input.rendererPort, 'rendererPort');
  input.backendPort = port(input.backendPort, 'backendPort');
  input.cloudBackendPort = port(input.cloudBackendPort, 'cloudBackendPort');
  if (new Set([input.rendererPort,input.backendPort,input.cloudBackendPort]).size !== 3) fail('port_collision', '隔离端口必须互不相同');
  assertPortFree(input.rendererPort, 'rendererPort');
  assertPortFree(input.backendPort, 'backendPort');
  assertPortFree(input.cloudBackendPort, 'cloudBackendPort');
  sameArray(strings(input.lockedDomains, 'lockedDomains'), LOCKED_DOMAINS, '请求锁定域');
  return input;
}

function nonceClaimPath(evidenceDir, nonce) {
  return path.join(evidenceDir, `.yiyu-lab-permit-nonce-${sha256(nonce)}.claimed.json`);
}

function testAwareVerifier(options) {
  if (!options?.verifyBuildIdentity) return verifyLabBuildIdentity;
  if (!/\.test\.mjs$/.test(String(process.argv[1] || ''))) fail('test_override_forbidden', '构建身份校验器只能在 Node 测试进程中替换');
  return options.verifyBuildIdentity;
}

function inspectAll(rawInput, options = {}) {
  const input = normalizeInput(structuredClone(rawInput));
  const build = inspectBuildIdentity(input, testAwareVerifier(options));
  const governance = closeGovernance(input, build);
  const fixture = verifyFixture(input.syntheticFixtureRoot, input.syntheticFixtureManifestPath, input.syntheticFixtureManifestSha256);
  return { input, build, governance, fixture };
}

export function createUnsignedLabExecutionSigningRequest(rawInput, options = {}) {
  const { input, build } = inspectAll(rawInput, options);
  const nowMs = options.nowMs ?? Date.now();
  if (!Number.isFinite(nowMs)) fail('invalid_time', '签发请求生成时间无效');
  const nonce = (options.nonceFactory ?? (() => randomBytes(32).toString('base64url')))();
  if (typeof nonce !== 'string' || !NONCE.test(nonce)) fail('invalid_nonce', 'nonce 格式无效');
  if (fs.existsSync(nonceClaimPath(input.evidenceDir, nonce))) fail('nonce_already_claimed', 'nonce 已被执行许可消费，拒绝复用');
  const issuedAt = new Date(nowMs).toISOString();
  const unsignedPermit = {
    schemaVersion: 1, kind: PERMIT_KIND, experimentId: input.experimentId, runNamespace: input.runNamespace,
    workbenchDataDir: input.workbenchDataDir, cloudDataDir: input.cloudDataDir, evidenceDir: input.evidenceDir,
    rendererPort: input.rendererPort, backendPort: input.backendPort, cloudBackendPort: input.cloudBackendPort,
    allowedTier: 'T1', allowedChain: 'CHAIN-P0-DOC-QA-001', remoteWritesEnabled: false, externalModelsEnabled: false,
    syntheticFixtureRoot: input.syntheticFixtureRoot, syntheticFixtureManifestPath: fs.realpathSync(input.syntheticFixtureManifestPath), syntheticFixtureManifestSha256: input.syntheticFixtureManifestSha256,
    lockedDomains: [...LOCKED_DOMAINS], programManifestPath: fs.realpathSync(input.programManifestPath), programManifestSha256: input.programManifestSha256,
    candidateGoReceiptPath: fs.realpathSync(input.candidateGoReceiptPath), candidateGoReceiptSha256: input.candidateGoReceiptSha256,
    userAuthorizationReceiptPath: fs.realpathSync(input.userAuthorizationReceiptPath), userAuthorizationReceiptSha256: input.userAuthorizationReceiptSha256,
    riskPolicyPath: fs.realpathSync(input.riskPolicyPath), riskPolicySha256: input.riskPolicySha256,
    buildReceiptDigest: build.receipt.receiptDigest, issuedAt, expiresAt: new Date(nowMs + 60 * 60 * 1000).toISOString(), nonce,
    signingKeyId: SIGNING_KEY_ID, signatureAlgorithm: 'Ed25519',
  };
  exact(unsignedPermit, UNSIGNED_PERMIT_KEYS, '未签名执行许可载荷');
  const canonicalUnsignedPermitSha256 = sha256(canonicalLabExecutionPermitSigningBytes(unsignedPermit));
  return {
    schemaVersion: 1, kind: REQUEST_KIND, status: 'UNSIGNED_NOT_AN_EXECUTION_PERMIT', runtimeAuthorityContractId: CONTRACT_ID,
    generatedAt: issuedAt, buildIdentityReceiptPath: build.path, buildIdentityReceiptSha256: input.buildIdentityReceiptSha256,
    buildReceiptDigest: build.receipt.receiptDigest, canonicalUnsignedPermitSha256, unsignedPermit,
    signingBoundary: { externalSignerRequired: true, repositoryPrivateKeyAllowed: false, selfSigningAllowed: false, signatureAlgorithm: 'Ed25519', signingKeyId: SIGNING_KEY_ID },
  };
}

export function verifyUnsignedLabExecutionSigningRequest(rawRequest, options = {}) {
  const request = exact(structuredClone(rawRequest), REQUEST_KEYS, '外部签发请求包');
  const boundary = exact(request.signingBoundary, ['externalSignerRequired','repositoryPrivateKeyAllowed','selfSigningAllowed','signatureAlgorithm','signingKeyId'], '签发边界');
  const permit = exact(request.unsignedPermit, UNSIGNED_PERMIT_KEYS, '未签名执行许可载荷');
  if (request.schemaVersion !== 1 || request.kind !== REQUEST_KIND || request.status !== 'UNSIGNED_NOT_AN_EXECUTION_PERMIT' || request.runtimeAuthorityContractId !== CONTRACT_ID || boundary.externalSignerRequired !== true || boundary.repositoryPrivateKeyAllowed !== false || boundary.selfSigningAllowed !== false || boundary.signatureAlgorithm !== 'Ed25519' || boundary.signingKeyId !== SIGNING_KEY_ID) fail('invalid_signing_request', '签发请求包身份或外部签发边界无效');
  if ('signatureBase64' in permit) fail('request_contains_signature', '未签名请求包不得包含签名');
  if (permit.schemaVersion !== 1 || permit.kind !== PERMIT_KIND || permit.experimentId !== 'cycle004-run004' || permit.runNamespace !== 'cycle004_run004' || permit.allowedTier !== 'T1' || permit.allowedChain !== 'CHAIN-P0-DOC-QA-001' || permit.remoteWritesEnabled !== false || permit.externalModelsEnabled !== false || permit.signingKeyId !== SIGNING_KEY_ID || permit.signatureAlgorithm !== 'Ed25519') fail('permit_boundary_tampered', '未签名许可越出固定 T1/文档链/零远端写入/零外部模型边界');
  sameArray(permit.lockedDomains, LOCKED_DOMAINS, '未签名许可锁定域');
  const canonicalDigest = sha256(canonicalLabExecutionPermitSigningBytes(permit));
  if (request.canonicalUnsignedPermitSha256 !== canonicalDigest) fail('request_tampered', '未签名许可规范摘要不一致');
  if (request.generatedAt !== permit.issuedAt || request.buildReceiptDigest !== permit.buildReceiptDigest) fail('request_binding_mismatch', '请求包与未签名许可绑定不一致');
  const issued = Date.parse(permit.issuedAt); const expires = Date.parse(permit.expiresAt); const now = options.nowMs ?? Date.now();
  if (!Number.isFinite(issued) || !Number.isFinite(expires) || expires - issued !== 60 * 60 * 1000 || now < issued - 2 * 60 * 1000 || now >= expires) fail('request_expired', '签发请求时间窗无效或已过期');
  if (typeof permit.nonce !== 'string' || !NONCE.test(permit.nonce)) fail('invalid_nonce', 'nonce 格式无效');
  const input = {
    schemaVersion: 1, kind: INPUT_KIND, projectRoot: path.dirname(path.dirname(request.buildIdentityReceiptPath)),
    experimentId: permit.experimentId, runNamespace: permit.runNamespace, workbenchDataDir: permit.workbenchDataDir, cloudDataDir: permit.cloudDataDir, evidenceDir: permit.evidenceDir,
    rendererPort: permit.rendererPort, backendPort: permit.backendPort, cloudBackendPort: permit.cloudBackendPort,
    syntheticFixtureRoot: permit.syntheticFixtureRoot, syntheticFixtureManifestPath: permit.syntheticFixtureManifestPath, syntheticFixtureManifestSha256: permit.syntheticFixtureManifestSha256,
    lockedDomains: permit.lockedDomains, programManifestPath: permit.programManifestPath, programManifestSha256: permit.programManifestSha256,
    candidateGoReceiptPath: permit.candidateGoReceiptPath, candidateGoReceiptSha256: permit.candidateGoReceiptSha256,
    userAuthorizationReceiptPath: permit.userAuthorizationReceiptPath, userAuthorizationReceiptSha256: permit.userAuthorizationReceiptSha256,
    riskPolicyPath: permit.riskPolicyPath, riskPolicySha256: permit.riskPolicySha256,
    buildIdentityReceiptPath: request.buildIdentityReceiptPath, buildIdentityReceiptSha256: request.buildIdentityReceiptSha256,
  };
  const inspected = inspectAll(input, options);
  if (inspected.build.receipt.receiptDigest !== request.buildReceiptDigest) fail('build_identity_drift', '请求包构建身份已漂移');
  if (fs.existsSync(nonceClaimPath(permit.evidenceDir, permit.nonce))) fail('nonce_already_claimed', '请求包 nonce 已被执行许可消费');
  return request;
}

function readInputFile(targetPath, expectedSha) {
  return readJson(path.resolve(targetPath), expectedSha, '签发请求输入文件').value;
}

async function cli() {
  const [command, targetPath, expectedSha] = process.argv.slice(2);
  if (command === 'generate' && targetPath && expectedSha) {
    const request = createUnsignedLabExecutionSigningRequest(readInputFile(targetPath, expectedSha));
    process.stdout.write(`${canonicalJson(request)}\n`);
    return;
  }
  if (command === 'verify' && targetPath && expectedSha) {
    const request = readJson(path.resolve(targetPath), expectedSha, '外部签发请求包文件').value;
    verifyUnsignedLabExecutionSigningRequest(request);
    process.stdout.write(`${canonicalJson({ status: 'PASS_UNSIGNED_REQUEST_ONLY', canonicalUnsignedPermitSha256: request.canonicalUnsignedPermitSha256 })}\n`);
    return;
  }
  fail('usage', '用法：lab-execution-signing-request.mjs generate|verify <绝对路径> <sha256>');
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  cli().catch((error) => {
    const normalized = error instanceof LabExecutionSigningRequestError ? error : new LabExecutionSigningRequestError('unexpected_failure', error?.message || String(error));
    process.stderr.write(`${canonicalJson({ status: 'FAIL_CLOSED', code: normalized.code, message: normalized.message })}\n`);
    process.exitCode = 1;
  });
}
