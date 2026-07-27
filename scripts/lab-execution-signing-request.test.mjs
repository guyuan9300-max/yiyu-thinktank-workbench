import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  LabExecutionSigningRequestError,
  canonicalJson,
  createUnsignedLabExecutionSigningRequest,
  verifyUnsignedLabExecutionSigningRequest,
} from './lab-execution-signing-request.mjs';

const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');
const entriesDigest = (entries) => {
  const hash = createHash('sha256');
  for (const entry of entries) hash.update(`${entry.path}\0${entry.size}\0${entry.sha256}\n`);
  return hash.digest('hex');
};

function write(root, relativePath, value, mode = 0o444) {
  const target = path.join(root, relativePath);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  const raw = Buffer.isBuffer(value)
    ? value
    : Buffer.from(typeof value === 'string' ? value : `${JSON.stringify(value, null, 2)}\n`, 'utf8');
  fs.writeFileSync(target, raw, { mode });
  fs.chmodSync(target, mode);
  return { path: target, sha256: sha256(raw) };
}

function fixture() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-signing-request-'));
  const projectRoot = path.join(root, 'project');
  const runtimeRoot = path.join(root, 'cycle004-run004');
  const dirs = {
    workbench: path.join(runtimeRoot, 'workbench-data'),
    cloud: path.join(runtimeRoot, 'cloud-data'),
    evidence: path.join(runtimeRoot, 'evidence'),
    fixtures: path.join(runtimeRoot, 'fixtures'),
  };
  for (const directory of [projectRoot, ...Object.values(dirs)]) fs.mkdirSync(directory, { recursive: true });

  const sourceSnapshot = { 'src/main/main.ts': 'a'.repeat(64) };
  const sourceFiles = [{ path: 'src/main/main.ts', size: 1, sha256: sourceSnapshot['src/main/main.ts'] }];
  const dependencyFiles = [{ path: 'package-lock.json', size: 1, sha256: 'b'.repeat(64) }];
  const compiledFiles = [{ path: 'build/main/main.js', size: 1, sha256: 'c'.repeat(64) }];
  const buildReceipt = {
    schemaVersion: 1,
    kind: 'yiyu-lifecycle-lab-build-identity',
    source: { digest: entriesDigest(sourceFiles), fileCount: 1, files: sourceFiles },
    dependencies: { digest: entriesDigest(dependencyFiles), fileCount: 1, files: dependencyFiles },
    compiled: { digest: entriesDigest(compiledFiles), fileCount: 1, files: compiledFiles },
    receiptDigest: '',
  };
  buildReceipt.receiptDigest = sha256(JSON.stringify({ schemaVersion: buildReceipt.schemaVersion, kind: buildReceipt.kind, source: buildReceipt.source, dependencies: buildReceipt.dependencies, compiled: buildReceipt.compiled }));
  const build = write(projectRoot, 'build/lab-build-identity.json', buildReceipt);

  const authSpec = {
    stable_id: 'CYCLE004-RUN004-AUTHORIZATION-SPEC-v1', title_zh: '授权规格', status: 'ACTIVE',
    authorization_boundary: { allowed: ['T1'], approved_by: '用户', candidate_go: true, candidate_go_kind: 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_GO', direct_instruction_zh: '批准', forbidden: ['共享 DEV'], scope: 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_ONLY' },
    first_chain: 'CHAIN-P0-DOC-QA-001',
    fresh_runtime: { backend_port: 47955, cloud_backend_port: 47956, cloud_data_dir: dirs.cloud, evidence_dir: dirs.evidence, renderer_port: 4190, reuse_or_resume: false, run_id: 'cycle004-run004', workbench_data_dir: dirs.workbench },
    frozen_build_identity: { compiled_digest: buildReceipt.compiled.digest, dependencies_digest: buildReceipt.dependencies.digest, receipt_digest: buildReceipt.receiptDigest, source_digest: buildReceipt.source.digest },
    hard_rejections: { forbidden_path_fragments: ['Application Support/YiyuThinkTankWorkbench2', 'candidate-runtime-20260720', 'cycle004-run003'], forbidden_ports: [4173, 4174, 47829, 47830, 47831, 47832, 8080], real_user_data_forbidden: true, shared_dev_forbidden: true },
    locked_domains: ['tasks','task_collaborators','task_lists','task_tags','task_settings','task_views','plans','calendar','event_lines'],
    one_time_fixture_policy: { ai_generated_data_authority: 'CANDIDATE_ONLY', data_class: 'SYNTHETIC_ONLY', external_models_enabled: false, prohibit_real_names_and_real_content: true, run_namespace: 'cycle004_run004' },
    reason_for_new_run_zh: '一次性隔离实验', source_snapshot: sourceSnapshot, success_definition_zh: ['真实闭环'],
  };
  const auth = write(root, 'governance/authorization.json', authSpec);
  const userReceipt = {
    approved_by: '用户', bound_authorization: { path: auth.path, run_id: 'cycle004-run004', scope: 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_ONLY', sha256: auth.sha256 },
    canonical_terminology: { event_line_zh: '事件线', legacy_alias_policy: 'HISTORICAL_EVIDENCE_ONLY', status: 'CANONICAL' },
    direct_user_instructions: ['批准一次性隔离实验'], explicit_non_authorizations: ['共享 DEV 写入或破坏性测试','真实用户资料或真实客户资料','外部模型调用'],
    program_id: 'YIYU-DB-HIGHWAY-V2-20260721', program_target_version: '0.3.0', stable_id: 'RUN004-USER-AUTH-v1', status: 'RECORDED_DIRECT_USER_INSTRUCTIONS',
  };
  const user = write(root, 'governance/user.json', userReceipt);
  const riskPolicy = {
    stable_id: 'RUN004-RISK-v1', status: 'ACTIVE', title_zh: '风险策略', north_star: ['真实可用'],
    authorization: { direct_user_execution_receipt_path: user.path, direct_user_execution_receipt_sha256: user.sha256, kind: 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_GO', run_id: 'cycle004-run004', source_path: auth.path, source_sha256: auth.sha256 },
    cycle004_run004_scope: { allowed_domains: ['document_ingest','retrieval','workspace_qa','citation','source_revoke','source_restore','same_name_new_version_reimport','projection_rebuild'], first_chain: 'CHAIN-P0-DOC-QA-001', locked_domains: authSpec.locked_domains, reason_for_locked_domains_zh: '锁定业务域', tier: 'T1_SYNTHETIC_DISPOSABLE_CANDIDATE' },
    ai_randomness_controls: { ai_generated_data_authority: 'CANDIDATE_ONLY', deterministic_first: true, external_models_enabled: false, repeat_count_when_ai_is_later_enabled: 3, required_bindings: ['证据'], single_variable_experiment: true },
    evidence_rules: { button_reacted_is_success: false, model_text_is_authority: false, processed_or_completed_is_success: false, require_frontend_server_database_cross_check: true, require_negative_and_replay_tests: true },
    known_failure_isolation: { fixed_before_run004: [], run003_reuse_forbidden: true, run003_status: 'NO_GO' }, promotion_rule: ['不得自动晋级'], risk_tiers: ['T1'],
  };
  const risk = write(root, 'governance/risk.json', riskPolicy);
  const candidateReceipt = {
    stable_id: 'RUN004-CANDIDATE-GO-v1', run_id: 'cycle004-run004', verdict: 'GO', go_scope: 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_ONLY',
    authorization_spec_sha256: auth.sha256, build_identity_receipt_digest: buildReceipt.receiptDigest, direct_user_execution_receipt_sha256: user.sha256, risk_policy_sha256: risk.sha256,
    locked_domains: authSpec.locked_domains, real_database_reads: 0, real_database_writes: 0,
    non_authorizations: ['shared_DEV','real_user_data','real_database_migration','production_cutover'],
    mechanical_evidence: { task_domain_safety_baseline: { passed_rules: 1, failed: 0, unresolved_cards_locked: true }, isolated_runtime_and_build_tests: { node_passed: 1, failed: 0 }, build_identity_verified: true, source_snapshot_verified: true, ports_free: [4190,47955,47956], fresh_targets_absent: 3, external_models_enabled: false, remote_writes_enabled: false },
    source_snapshot: sourceSnapshot, task_domain_baseline_sha256: 'd'.repeat(64),
  };
  const candidate = write(root, 'governance/candidate.json', candidateReceipt);
  const programManifest = {
    program_id: 'YIYU-DB-HIGHWAY-V2-20260721', version: '0.3.0', state: 'CANDIDATE_AUTHORIZED', created_at: '2026-07-23T00:00:00.000Z', runtime_authority_contract_id: 'YIYU-LAB-RUNTIME-AUTHORITY-CONTRACT-v2.0.0',
    parent: { path: '/readonly/parent.json', sha256: 'e'.repeat(64) },
    change_receipts: [{ receipt_id: 'RUN004-CANDIDATE-GO-v1', receipt_type: 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_GO', path: candidate.path, sha256: candidate.sha256 }],
    governance_state_machine: { path: '/readonly/state.json', sha256: 'f'.repeat(64) }, governance_capability_matrix: { path: '/readonly/capability.json', sha256: '0'.repeat(64) }, governance_trust_root: { path: '/readonly/trust.json', sha256: '1'.repeat(64) },
    inputs: [{ input_id: 'RUN004', path: candidate.path, sha256: candidate.sha256, disposition: 'BOUND' }], evidence: [{ evidence_id: 'E1', claim: '候选已批准', kind: 'MECHANICAL' }], open_blockers: ['外部签发未完成'], explicit_non_authorizations: ['no shared DEV read or write','no external model call'],
  };
  const program = write(root, 'governance/program.json', programManifest);
  const synthetic = write(dirs.fixtures, 'document.txt', 'synthetic only\n');
  const fixtureManifest = write(dirs.fixtures, 'fixture-manifest.json', { schemaVersion: 1, kind: 'yiyu.synthetic-fixture-manifest.v1', files: [{ relativePath: 'document.txt', sha256: synthetic.sha256, size: 15 }] });

  const input = {
    schemaVersion: 1, kind: 'yiyu.lifecycle-lab-execution-signing-request-input.v1', projectRoot,
    experimentId: 'cycle004-run004', runNamespace: 'cycle004_run004', workbenchDataDir: dirs.workbench, cloudDataDir: dirs.cloud, evidenceDir: dirs.evidence,
    rendererPort: 4190, backendPort: 47955, cloudBackendPort: 47956, syntheticFixtureRoot: dirs.fixtures, syntheticFixtureManifestPath: fixtureManifest.path, syntheticFixtureManifestSha256: fixtureManifest.sha256,
    lockedDomains: authSpec.locked_domains, programManifestPath: program.path, programManifestSha256: program.sha256, candidateGoReceiptPath: candidate.path, candidateGoReceiptSha256: candidate.sha256,
    userAuthorizationReceiptPath: user.path, userAuthorizationReceiptSha256: user.sha256, riskPolicyPath: risk.path, riskPolicySha256: risk.sha256,
    buildIdentityReceiptPath: build.path, buildIdentityReceiptSha256: build.sha256,
  };
  return { root, input, buildReceipt, artifacts: { auth, user, risk, candidate, program, fixtureManifest }, dirs };
}

function identityVerifier(f) {
  return () => ({ receiptDigest: f.buildReceipt.receiptDigest, sourceDigest: f.buildReceipt.source.digest, dependencyDigest: f.buildReceipt.dependencies.digest, compiledDigest: f.buildReceipt.compiled.digest });
}

test('creates canonical unsigned requests without signing or consuming the nonce', () => {
  const f = fixture();
  try {
    assert.equal(f.input.buildIdentityReceiptPath, path.join(f.input.projectRoot, 'build', 'lab-build-identity.json'));
    const before = fs.readdirSync(f.dirs.evidence);
    const first = createUnsignedLabExecutionSigningRequest(f.input, { nowMs: Date.parse('2026-07-23T01:00:00Z'), nonceFactory: () => 'A'.repeat(43), verifyBuildIdentity: identityVerifier(f) });
    const second = createUnsignedLabExecutionSigningRequest(f.input, { nowMs: Date.parse('2026-07-23T01:00:01Z'), nonceFactory: () => 'B'.repeat(43), verifyBuildIdentity: identityVerifier(f) });
    assert.equal(first.status, 'UNSIGNED_NOT_AN_EXECUTION_PERMIT');
    assert.equal(first.unsignedPermit.allowedChain, 'CHAIN-P0-DOC-QA-001');
    assert.equal(first.unsignedPermit.remoteWritesEnabled, false);
    assert.equal(first.unsignedPermit.externalModelsEnabled, false);
    assert.notEqual(first.unsignedPermit.nonce, second.unsignedPermit.nonce);
    assert.equal('signatureBase64' in first.unsignedPermit, false);
    assert.doesNotMatch(canonicalJson(first), /BEGIN PRIVATE KEY|privateKeyPem|privateKeyBase64/i);
    assert.deepEqual(fs.readdirSync(f.dirs.evidence), before);
    const verified = verifyUnsignedLabExecutionSigningRequest(first, { nowMs: Date.parse('2026-07-23T01:01:00Z'), verifyBuildIdentity: identityVerifier(f) });
    assert.equal(verified.canonicalUnsignedPermitSha256, first.canonicalUnsignedPermitSha256);
    assert.deepEqual(fs.readdirSync(f.dirs.evidence), before);
  } finally { fs.rmSync(f.root, { recursive: true, force: true }); }
});

test('fails closed on unknown fields, drift, old manifests, shared paths and shared ports', async (t) => {
  const cases = [
    ['unknown input field', (f) => { f.input.extra = true; }],
    ['unknown nested candidate field', (f) => {
      const candidate = JSON.parse(fs.readFileSync(f.artifacts.candidate.path));
      candidate.mechanical_evidence.untrusted = true;
      const nextCandidate = write(f.root, 'governance/candidate-unknown.json', candidate);
      f.input.candidateGoReceiptPath = nextCandidate.path;
      f.input.candidateGoReceiptSha256 = nextCandidate.sha256;
      const program = JSON.parse(fs.readFileSync(f.artifacts.program.path));
      program.change_receipts[0].path = nextCandidate.path;
      program.change_receipts[0].sha256 = nextCandidate.sha256;
      program.inputs[0].path = nextCandidate.path;
      program.inputs[0].sha256 = nextCandidate.sha256;
      const nextProgram = write(f.root, 'governance/program-unknown.json', program);
      f.input.programManifestPath = nextProgram.path;
      f.input.programManifestSha256 = nextProgram.sha256;
    }],
    ['artifact digest drift', (f) => { f.input.riskPolicySha256 = '9'.repeat(64); }],
    ['old manifest', (f) => { const p = JSON.parse(fs.readFileSync(f.artifacts.program.path)); p.version = '0.2.0'; delete p.runtime_authority_contract_id; const next = write(f.root, 'governance/program-old.json', p); f.input.programManifestPath = next.path; f.input.programManifestSha256 = next.sha256; }],
    ['shared path', (f) => { f.input.workbenchDataDir = path.join(f.root, 'Application Support/YiyuThinkTankWorkbench2'); fs.mkdirSync(f.input.workbenchDataDir, { recursive: true }); }],
    ['shared port', (f) => { f.input.rendererPort = 8080; }],
  ];
  for (const [name, mutate] of cases) await t.test(name, () => {
    const f = fixture();
    try { mutate(f); assert.throws(() => createUnsignedLabExecutionSigningRequest(f.input, { verifyBuildIdentity: identityVerifier(f) }), LabExecutionSigningRequestError); }
    finally { fs.rmSync(f.root, { recursive: true, force: true }); }
  });
});

test('rejects source drift, reused nonce, malformed fixture and request tampering', async (t) => {
  await t.test('source drift', () => {
    const f = fixture();
    try { assert.throws(() => createUnsignedLabExecutionSigningRequest(f.input, { verifyBuildIdentity: () => { throw new Error('source_drift'); } }), /source_drift/); }
    finally { fs.rmSync(f.root, { recursive: true, force: true }); }
  });
  await t.test('nonce already claimed', () => {
    const f = fixture();
    try { const nonce = 'N'.repeat(43); write(f.dirs.evidence, `.yiyu-lab-permit-nonce-${sha256(nonce)}.claimed.json`, '{}'); assert.throws(() => createUnsignedLabExecutionSigningRequest(f.input, { nonceFactory: () => nonce, verifyBuildIdentity: identityVerifier(f) }), /nonce/); }
    finally { fs.rmSync(f.root, { recursive: true, force: true }); }
  });
  await t.test('fixture traversal', () => {
    const f = fixture();
    try { const bad = write(f.dirs.fixtures, 'bad-manifest.json', { schemaVersion: 1, kind: 'yiyu.synthetic-fixture-manifest.v1', files: [{ relativePath: '../escape.txt', sha256: 'a'.repeat(64), size: 1 }] }); f.input.syntheticFixtureManifestPath = bad.path; f.input.syntheticFixtureManifestSha256 = bad.sha256; assert.throws(() => createUnsignedLabExecutionSigningRequest(f.input, { verifyBuildIdentity: identityVerifier(f) }), LabExecutionSigningRequestError); }
    finally { fs.rmSync(f.root, { recursive: true, force: true }); }
  });
  await t.test('nested isolation scopes', () => {
    const f = fixture();
    try {
      const nestedFixtureRoot = path.join(f.dirs.workbench, 'fixtures');
      fs.renameSync(f.dirs.fixtures, nestedFixtureRoot);
      f.input.syntheticFixtureRoot = nestedFixtureRoot;
      f.input.syntheticFixtureManifestPath = path.join(nestedFixtureRoot, 'fixture-manifest.json');
      assert.throws(
        () => createUnsignedLabExecutionSigningRequest(f.input, { verifyBuildIdentity: identityVerifier(f) }),
        /不得相同或互相嵌套/,
      );
    } finally { fs.rmSync(f.root, { recursive: true, force: true }); }
  });
  await t.test('fixture intermediate-directory symlink escape', () => {
    const f = fixture();
    try {
      const outsideRoot = path.join(f.root, 'outside-fixture-root');
      fs.mkdirSync(outsideRoot);
      const outside = write(outsideRoot, 'document.txt', 'synthetic only\n', 0o444);
      fs.symlinkSync(outsideRoot, path.join(f.dirs.fixtures, 'linked-directory'));
      const manifest = write(f.dirs.fixtures, 'linked-manifest.json', {
        schemaVersion: 1,
        kind: 'yiyu.synthetic-fixture-manifest.v1',
        files: [{ relativePath: 'linked-directory/document.txt', sha256: outside.sha256, size: 15 }],
      });
      f.input.syntheticFixtureManifestPath = manifest.path;
      f.input.syntheticFixtureManifestSha256 = manifest.sha256;
      assert.throws(
        () => createUnsignedLabExecutionSigningRequest(f.input, { verifyBuildIdentity: identityVerifier(f) }),
        /软链接|越出/,
      );
    } finally { fs.rmSync(f.root, { recursive: true, force: true }); }
  });
  await t.test('request unknown field and canonical digest tamper', () => {
    const f = fixture();
    try { const request = createUnsignedLabExecutionSigningRequest(f.input, { nonceFactory: () => 'Z'.repeat(43), verifyBuildIdentity: identityVerifier(f) }); assert.throws(() => verifyUnsignedLabExecutionSigningRequest({ ...request, extra: true }, { verifyBuildIdentity: identityVerifier(f) }), LabExecutionSigningRequestError); const changed = structuredClone(request); changed.unsignedPermit.backendPort += 1; assert.throws(() => verifyUnsignedLabExecutionSigningRequest(changed, { verifyBuildIdentity: identityVerifier(f) }), LabExecutionSigningRequestError); }
    finally { fs.rmSync(f.root, { recursive: true, force: true }); }
  });
  await t.test('recomputed digest cannot enable remote writes', () => {
    const f = fixture();
    try {
      const request = createUnsignedLabExecutionSigningRequest(f.input, { nonceFactory: () => 'R'.repeat(43), verifyBuildIdentity: identityVerifier(f) });
      request.unsignedPermit.remoteWritesEnabled = true;
      request.canonicalUnsignedPermitSha256 = sha256(canonicalJson(request.unsignedPermit));
      assert.throws(() => verifyUnsignedLabExecutionSigningRequest(request, { verifyBuildIdentity: identityVerifier(f) }), /零远端写入/);
    } finally { fs.rmSync(f.root, { recursive: true, force: true }); }
  });
});
