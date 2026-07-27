import assert from 'node:assert/strict';
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  LAB_EXECUTION_PERMIT_ENV,
  LAB_EXECUTION_PERMIT_SHA_ENV,
  assertLabSupervisorLease,
  assertSupervisedLabStartupEvidence,
  canonicalLabExecutionPermitSigningBytes,
  loadLabExecutionPermit,
  resolveAuthorizedDocqaLabImportFixture,
  startLabSupervisorLease,
  testOnlyLoadLabExecutionPermitWithPublicKey,
  writeImmutableLabAuthorityBinding,
} from '../../build/main/labExecutionAuthority.js';

const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');

test('文档问答 LAB 只能按 S02/S20 选择签名清单中的同名不同内容 v1/v2', (t) => {
  // macOS 的 os.tmpdir() 可能经过 /var -> /private/var 软链接；合同使用真实路径，
  // 测试也必须采用真实根目录，避免把系统路径别名误判成资料越界。
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-lab-docqa-import-')));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  fs.mkdirSync(path.join(root, 'v1'));
  fs.mkdirSync(path.join(root, 'v2'));
  const v1Raw = Buffer.from('纯合成第一版\n');
  const v2Raw = Buffer.from('纯合成第二版，内容变化\n');
  const fileName = '同名验证资料.txt';
  fs.writeFileSync(path.join(root, 'v1', fileName), v1Raw);
  fs.writeFileSync(path.join(root, 'v2', fileName), v2Raw);
  const manifestPath = path.join(root, 'manifest.json');
  const manifestSha256 = writeReadonlyJson(manifestPath, {
    schemaVersion: 1,
    kind: 'yiyu.synthetic-fixture-manifest.v1',
    files: [
      { relativePath: `v1/${fileName}`, sha256: sha256(v1Raw), size: v1Raw.length },
      { relativePath: `v2/${fileName}`, sha256: sha256(v2Raw), size: v2Raw.length },
    ],
  });
  const loaded = {
    permit: {
      syntheticFixtureRoot: root,
      syntheticFixtureManifestPath: manifestPath,
      syntheticFixtureManifestSha256: manifestSha256,
    },
    permitPath: '/unused',
    permitSha256: 'a'.repeat(64),
  };
  assert.equal(
    resolveAuthorizedDocqaLabImportFixture(loaded, 'DOCQA-LC-S02-IMPORT-V1'),
    path.join(root, 'v1', fileName),
  );
  assert.equal(
    resolveAuthorizedDocqaLabImportFixture(loaded, 'DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2'),
    path.join(root, 'v2', fileName),
  );
  assert.throws(
    () => resolveAuthorizedDocqaLabImportFixture(loaded, 'DOCQA-LC-S03-WAIT-V1-ACTIVE'),
    /不允许自动选择/,
  );
});

function writeReadonlyJson(target, payload) {
  if (fs.existsSync(target)) fs.chmodSync(target, 0o644);
  const raw = Buffer.from(`${JSON.stringify(payload, null, 2)}\n`);
  fs.writeFileSync(target, raw, { mode: 0o444 });
  fs.chmodSync(target, 0o444);
  return sha256(raw);
}

function signPermit(permit, privateKey) {
  permit.signatureBase64 = sign(null, canonicalLabExecutionPermitSigningBytes(permit), privateKey).toString('base64');
}

function makePermitFixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-lab-authority-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const workbenchDataDir = path.join(root, 'workbench');
  const cloudDataDir = path.join(root, 'cloud');
  const evidenceDir = path.join(root, 'evidence');
  const syntheticFixtureRoot = path.join(root, 'fixtures');
  const governanceDir = path.join(root, 'governance');
  for (const dir of [workbenchDataDir, cloudDataDir, evidenceDir, syntheticFixtureRoot, governanceDir]) fs.mkdirSync(dir);

  const fixturePath = path.join(syntheticFixtureRoot, 'synthetic-client-brief.txt');
  const fixtureRaw = Buffer.from('纯合成资料；不得替换为真实用户文件。\n');
  fs.writeFileSync(fixturePath, fixtureRaw);
  const syntheticFixtureManifestPath = path.join(syntheticFixtureRoot, 'manifest.json');
  const syntheticFixtureManifestSha256 = writeReadonlyJson(syntheticFixtureManifestPath, {
    schemaVersion: 1,
    kind: 'yiyu.synthetic-fixture-manifest.v1',
    files: [{ relativePath: path.basename(fixturePath), sha256: sha256(fixtureRaw), size: fixtureRaw.length }],
  });

  const authorizationSpecPath = path.join(governanceDir, 'authorization-spec.json');
  const authorizationSpecSha256 = writeReadonlyJson(authorizationSpecPath, {
    first_chain: 'CHAIN-P0-DOC-QA-001',
    fresh_runtime: {
      run_id: 'cycle004-run002',
      workbench_data_dir: workbenchDataDir,
      cloud_data_dir: cloudDataDir,
      evidence_dir: evidenceDir,
      renderer_port: 4188,
      backend_port: 47943,
      cloud_backend_port: 47944,
    },
  });
  const userAuthorizationReceiptPath = path.join(governanceDir, 'user-authorization.json');
  const userAuthorizationReceiptSha256 = writeReadonlyJson(userAuthorizationReceiptPath, {
    status: 'RECORDED_DIRECT_USER_INSTRUCTIONS',
    approved_by: '用户',
    bound_authorization: {
      path: authorizationSpecPath,
      sha256: authorizationSpecSha256,
      run_id: 'cycle004-run002',
      scope: 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_ONLY',
    },
    explicit_non_authorizations: ['共享 DEV 写入或破坏性测试', '真实用户资料或真实客户资料', '外部模型调用'],
    direct_user_instructions: [{ text: '批准一次性隔离实验室 candidate_go，并统一采用规范业务术语。' }],
    canonical_terminology: {
      event_line_zh: '事件线',
      status: 'CANONICAL',
      legacy_alias_policy: 'HISTORICAL_EVIDENCE_ONLY',
    },
  });
  const riskPolicyPath = path.join(governanceDir, 'risk-policy.json');
  const riskPolicySha256 = writeReadonlyJson(riskPolicyPath, {
    status: 'ACTIVE',
    authorization: {
      run_id: 'cycle004-run002',
      source_sha256: authorizationSpecSha256,
      direct_user_execution_receipt_sha256: userAuthorizationReceiptSha256,
    },
    cycle004_run002_scope: {
      tier: 'T1_SYNTHETIC_DISPOSABLE_CANDIDATE',
      first_chain: 'CHAIN-P0-DOC-QA-001',
      locked_domains: ['event_lines'],
    },
    ai_randomness_controls: {
      external_models_enabled: false,
      ai_generated_data_authority: 'CANDIDATE_ONLY',
      deterministic_first: true,
    },
  });

  const buildReceiptDigest = 'b'.repeat(64);
  const candidateGoReceiptPath = path.join(governanceDir, 'candidate-go.json');
  const candidateGoReceiptSha256 = writeReadonlyJson(candidateGoReceiptPath, {
    verdict: 'GO',
    run_id: 'cycle004-run002',
    go_scope: 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_ONLY',
    real_database_reads: 0,
    real_database_writes: 0,
    authorization_spec_sha256: authorizationSpecSha256,
    direct_user_execution_receipt_sha256: userAuthorizationReceiptSha256,
    risk_policy_sha256: riskPolicySha256,
    build_identity_receipt_digest: buildReceiptDigest,
    locked_domains: ['event_lines'],
    non_authorizations: ['shared_DEV', 'real_user_data', 'real_database_migration', 'production_cutover'],
  });
  const programManifestPath = path.join(governanceDir, 'program-manifest.json');
  const programManifestSha256 = writeReadonlyJson(programManifestPath, {
    runtime_authority_contract_id: 'YIYU-LAB-RUNTIME-AUTHORITY-CONTRACT-v2.0.0',
    program_id: 'YIYU-DB-HIGHWAY-V2-20260721',
    version: '0.3.5-run004',
    state: 'CANDIDATE_AUTHORIZED',
    change_receipts: [{
      receipt_id: 'CYCLE004-RUN002-CANDIDATE-GO',
      receipt_type: 'ONE_TIME_T1_SYNTHETIC_DISPOSABLE_CANDIDATE_GO',
      path: candidateGoReceiptPath,
      sha256: candidateGoReceiptSha256,
    }],
    explicit_non_authorizations: ['no shared DEV read or write', 'no external model call'],
  });
  const nowMs = Date.now();
  const permit = {
    schemaVersion: 1,
    kind: 'yiyu.lifecycle-lab-execution-permit.v1',
    experimentId: 'cycle004-run002',
    runNamespace: 'cycle004_run002',
    workbenchDataDir,
    cloudDataDir,
    evidenceDir,
    rendererPort: 4188,
    backendPort: 47943,
    cloudBackendPort: 47944,
    allowedTier: 'T1',
    allowedChain: 'CHAIN-P0-DOC-QA-001',
    remoteWritesEnabled: false,
    externalModelsEnabled: false,
    syntheticFixtureRoot,
    syntheticFixtureManifestPath,
    syntheticFixtureManifestSha256,
    lockedDomains: [
      'tasks', 'task_collaborators', 'task_lists', 'task_tags', 'task_settings',
      'task_views', 'plans', 'calendar', 'event_lines',
    ],
    programManifestPath,
    programManifestSha256,
    candidateGoReceiptPath,
    candidateGoReceiptSha256,
    userAuthorizationReceiptPath,
    userAuthorizationReceiptSha256,
    riskPolicyPath,
    riskPolicySha256,
    buildReceiptDigest,
    issuedAt: new Date(nowMs - 1_000).toISOString(),
    expiresAt: new Date(nowMs + 60_000).toISOString(),
    nonce: 'cycle004_run002_0123456789abcdef_nonce',
    signingKeyId: 'yiyu-lab-execution-ed25519-20260722-01',
    signatureAlgorithm: 'Ed25519',
    signatureBase64: '',
  };
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  signPermit(permit, privateKey);
  const permitPath = path.join(root, 'execution-permit.json');
  const permitSha = writeReadonlyJson(permitPath, permit);
  const env = {
    [LAB_EXECUTION_PERMIT_ENV]: permitPath,
    [LAB_EXECUTION_PERMIT_SHA_ENV]: permitSha,
    YIYU_WORKBENCH_DATA_DIR: workbenchDataDir,
    YIYU_CLOUD_DATA_DIR: cloudDataDir,
    YIYU_LAB_EVIDENCE_DIR: evidenceDir,
    YIYU_RENDERER_PORT: String(permit.rendererPort),
    YIYU_BACKEND_PORT: String(permit.backendPort),
    YIYU_CLOUD_BACKEND_PORT: String(permit.cloudBackendPort),
  };
  return {
    root, permit, permitPath, env, buildReceiptDigest, fixturePath, syntheticFixtureRoot,
    publicKey, privateKey, nowMs,
  };
}

function rewritePermit(fixture, mutate, resign = true) {
  mutate(fixture.permit);
  if (resign) signPermit(fixture.permit, fixture.privateKey);
  fixture.env[LAB_EXECUTION_PERMIT_SHA_ENV] = writeReadonlyJson(fixture.permitPath, fixture.permit);
}

function loadWithTestTrust(fixture) {
  return testOnlyLoadLabExecutionPermitWithPublicKey(
    fixture.env,
    fixture.buildReceiptDigest,
    fixture.publicKey.export({ type: 'spki', format: 'pem' }).toString(),
    fixture.nowMs,
  );
}

function rewriteProgramManifest(fixture, mutate) {
  const program = JSON.parse(fs.readFileSync(fixture.permit.programManifestPath, 'utf8'));
  mutate(program);
  const programSha = writeReadonlyJson(fixture.permit.programManifestPath, program);
  rewritePermit(fixture, (permit) => { permit.programManifestSha256 = programSha; });
}

test('accepts a fully signed and bound synthetic fixture permit with an in-memory test key', (t) => {
  const fixture = makePermitFixture(t);
  const loaded = loadWithTestTrust(fixture);
  assert.equal(loaded.permit.experimentId, 'cycle004-run002');
});

test('rejects the legacy 0.2.0 manifest because it lacks the runtime authority contract', (t) => {
  const fixture = makePermitFixture(t);
  rewriteProgramManifest(fixture, (program) => {
    delete program.runtime_authority_contract_id;
    program.version = '0.2.0';
    delete program.change_receipts;
  });
  assert.throws(() => loadWithTestTrust(fixture), /运行时权威合同/);
});

test('rejects an unknown runtime authority contract even when the manifest is rehashed and the permit re-signed', (t) => {
  const fixture = makePermitFixture(t);
  rewriteProgramManifest(fixture, (program) => {
    program.runtime_authority_contract_id = 'YIYU-LAB-RUNTIME-AUTHORITY-CONTRACT-v999';
  });
  assert.throws(() => loadWithTestTrust(fixture), /运行时权威合同/);
});

test('rejects a program manifest bound to a different Candidate GO SHA', (t) => {
  const fixture = makePermitFixture(t);
  rewriteProgramManifest(fixture, (program) => {
    program.change_receipts[0].sha256 = 'f'.repeat(64);
  });
  assert.throws(() => loadWithTestTrust(fixture), /Candidate GO 回执绑定/);
});

test('rejects duplicate Candidate GO change receipts', (t) => {
  const fixture = makePermitFixture(t);
  rewriteProgramManifest(fixture, (program) => {
    program.change_receipts.push({ ...program.change_receipts[0], receipt_id: 'DUPLICATE-CANDIDATE-GO' });
  });
  assert.throws(() => loadWithTestTrust(fixture), /Candidate GO 回执绑定/);
});

test('rejects a Candidate GO change receipt with the wrong receipt type', (t) => {
  const fixture = makePermitFixture(t);
  rewriteProgramManifest(fixture, (program) => {
    program.change_receipts[0].receipt_type = 'UNRELATED_CHANGE_RECEIPT';
  });
  assert.throws(() => loadWithTestTrust(fixture), /Candidate GO 回执绑定/);
});

test('production loader rejects a self-signed key even when every SHA is recomputed', (t) => {
  const fixture = makePermitFixture(t);
  assert.throws(() => loadLabExecutionPermit(fixture.env, fixture.buildReceiptDigest), /Ed25519 签名无效/);
});

test('tampering the permit and recomputing the outer SHA still fails signature verification', (t) => {
  const fixture = makePermitFixture(t);
  rewritePermit(fixture, (permit) => { permit.externalModelsEnabled = true; }, false);
  assert.throws(() => loadWithTestTrust(fixture), /Ed25519 签名无效/);
});

test('rejects an expired permit even with a valid signature', (t) => {
  const fixture = makePermitFixture(t);
  rewritePermit(fixture, (permit) => { permit.expiresAt = new Date(fixture.nowMs - 1).toISOString(); });
  assert.throws(() => loadWithTestTrust(fixture), /已过期/);
});

test('rejects incorrect T1 risk semantics even with a valid signature and artifact SHA', (t) => {
  const fixture = makePermitFixture(t);
  const risk = JSON.parse(fs.readFileSync(fixture.permit.riskPolicyPath, 'utf8'));
  risk.ai_randomness_controls.external_models_enabled = true;
  const riskSha = writeReadonlyJson(fixture.permit.riskPolicyPath, risk);
  rewritePermit(fixture, (permit) => { permit.riskPolicySha256 = riskSha; });
  assert.throws(() => loadWithTestTrust(fixture), /AI 随机性边界/);
});

test('rejects an internally inconsistent governance chain even when every changed artifact is rehashed and re-signed', (t) => {
  const fixture = makePermitFixture(t);
  const candidate = JSON.parse(fs.readFileSync(fixture.permit.candidateGoReceiptPath, 'utf8'));
  candidate.authorization_spec_sha256 = 'f'.repeat(64);
  const candidateSha = writeReadonlyJson(fixture.permit.candidateGoReceiptPath, candidate);
  const program = JSON.parse(fs.readFileSync(fixture.permit.programManifestPath, 'utf8'));
  program.change_receipts[0].sha256 = candidateSha;
  const programSha = writeReadonlyJson(fixture.permit.programManifestPath, program);
  rewritePermit(fixture, (permit) => {
    permit.candidateGoReceiptSha256 = candidateSha;
    permit.programManifestSha256 = programSha;
  });
  assert.throws(() => loadWithTestTrust(fixture), /同一条闭合证据链/);
});

test('artifact path substitution fails after attacker re-signs with an untrusted key', (t) => {
  const fixture = makePermitFixture(t);
  const replacement = path.join(fixture.root, 'replacement-program.json');
  fs.copyFileSync(fixture.permit.programManifestPath, replacement);
  fs.chmodSync(replacement, 0o444);
  rewritePermit(fixture, (permit) => { permit.programManifestPath = replacement; });
  assert.throws(() => loadLabExecutionPermit(fixture.env, fixture.buildReceiptDigest), /Ed25519 签名无效/);
});

test('rejects undeclared permit fields before accepting a valid-tree signature', (t) => {
  const fixture = makePermitFixture(t);
  fs.chmodSync(fixture.permitPath, 0o644);
  const payload = { ...fixture.permit, unexpected: { nested: true } };
  fixture.env[LAB_EXECUTION_PERMIT_SHA_ENV] = writeReadonlyJson(fixture.permitPath, payload);
  assert.throws(() => loadWithTestTrust(fixture), /字段集合不属于固定合同/);
});

test('rejects replay of the same one-time nonce in the same evidence directory', (t) => {
  const fixture = makePermitFixture(t);
  loadWithTestTrust(fixture);
  assert.throws(() => loadWithTestTrust(fixture), /nonce 已经被使用/);
});

test('accepts only the exact signed claim and live supervisor lease before Electron starts', async (t) => {
  const fixture = makePermitFixture(t);
  const loaded = loadWithTestTrust(fixture);
  const lease = startLabSupervisorLease(fixture.env, loaded);
  t.after(() => lease.stop());
  assert.equal(assertSupervisedLabStartupEvidence(fixture.env, loaded), loaded);
  await new Promise((resolve) => setTimeout(resolve, 1_050));
  assert.deepEqual(
    fs.readdirSync(fixture.permit.evidenceDir).sort(),
    [
      `.yiyu-lab-permit-nonce-${createHash('sha256').update(fixture.permit.nonce).digest('hex')}.claimed.json`,
      'supervisor-lease.json',
    ].sort(),
  );
  assert.equal(assertSupervisedLabStartupEvidence(fixture.env, loaded), loaded);

  fs.writeFileSync(path.join(fixture.permit.evidenceDir, '.unexpected-hidden-file'), 'blocked');
  assert.throws(
    () => assertSupervisedLabStartupEvidence(fixture.env, loaded),
    /未授权文件/,
  );
});

test('lease refresh remains complete and the evidence inventory stays exact under repeated reads', async (t) => {
  const fixture = makePermitFixture(t);
  const loaded = loadWithTestTrust(fixture);
  const lease = startLabSupervisorLease(fixture.env, loaded);
  t.after(() => lease.stop());
  const expectedInventory = [
    `.yiyu-lab-permit-nonce-${createHash('sha256').update(fixture.permit.nonce).digest('hex')}.claimed.json`,
    'supervisor-lease.json',
  ].sort();
  const deadline = Date.now() + 1_250;
  let reads = 0;
  while (Date.now() < deadline) {
    assertLabSupervisorLease(fixture.env);
    assert.deepEqual(fs.readdirSync(fixture.permit.evidenceDir).sort(), expectedInventory);
    reads += 1;
    await new Promise((resolve) => setTimeout(resolve, 1));
  }
  assert.ok(reads >= 500, `expected at least 500 complete reads, got ${reads}`);
});

test('lease creation fails closed and removes its private staging file when atomic rename fails', (t) => {
  const fixture = makePermitFixture(t);
  const loaded = loadWithTestTrust(fixture);
  const originalRenameSync = fs.renameSync;
  fs.renameSync = () => { throw new Error('injected rename failure'); };
  t.after(() => { fs.renameSync = originalRenameSync; });
  assert.throws(() => startLabSupervisorLease(fixture.env, loaded), /injected rename failure/);
  assert.deepEqual(
    fs.readdirSync(fixture.permit.evidenceDir),
    [`.yiyu-lab-permit-nonce-${createHash('sha256').update(fixture.permit.nonce).digest('hex')}.claimed.json`],
  );
  assert.equal(
    fs.readdirSync(fixture.root).some((name) => name.startsWith('evidence.supervisor-lease-staging-')),
    false,
  );
});

test('lease creation fails closed without a partial lease when staging write fails', (t) => {
  const fixture = makePermitFixture(t);
  const loaded = loadWithTestTrust(fixture);
  const originalWriteFileSync = fs.writeFileSync;
  fs.writeFileSync = (target, ...args) => {
    if (String(target).includes('.supervisor-lease-staging-')) throw new Error('injected staging write failure');
    return originalWriteFileSync(target, ...args);
  };
  t.after(() => { fs.writeFileSync = originalWriteFileSync; });
  assert.throws(() => startLabSupervisorLease(fixture.env, loaded), /injected staging write failure/);
  assert.equal(fs.existsSync(path.join(fixture.permit.evidenceDir, 'supervisor-lease.json')), false);
});

test('expired supervision and an unrelated stale staging residue both fail safely', async (t) => {
  const fixture = makePermitFixture(t);
  const loaded = loadWithTestTrust(fixture);
  const staleResidue = `${fixture.permit.evidenceDir}.supervisor-lease-staging-stale-prior-run`;
  fs.writeFileSync(staleResidue, '{"stale":true}\n', { mode: 0o600 });
  const lease = startLabSupervisorLease(fixture.env, loaded);
  lease.stop();
  assert.equal(fs.readFileSync(staleResidue, 'utf8'), '{"stale":true}\n');
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.throws(() => assertLabSupervisorLease(fixture.env, 1), /无效或已过期/);
  assert.equal(fs.existsSync(staleResidue), true);
});

test('rejects duplicate runtime ports', (t) => {
  const fixture = makePermitFixture(t);
  rewritePermit(fixture, (permit) => {
    permit.cloudBackendPort = permit.backendPort;
    fixture.env.YIYU_CLOUD_BACKEND_PORT = String(permit.cloudBackendPort);
  });
  assert.throws(() => loadWithTestTrust(fixture), /端口必须互不相同/);
});

test('rejects a known shared DEV or visualization port even when the permit is re-signed', (t) => {
  const fixture = makePermitFixture(t);
  rewritePermit(fixture, (permit) => {
    permit.rendererPort = 4174;
    fixture.env.YIYU_RENDERER_PORT = String(permit.rendererPort);
  });
  assert.throws(() => loadWithTestTrust(fixture), /共享 DEV\/可视化端口/);
});

test('rejects nested runtime directory scopes even when the permit is re-signed', (t) => {
  const fixture = makePermitFixture(t);
  const nestedCloudDataDir = path.join(fixture.permit.workbenchDataDir, 'nested-cloud');
  fs.mkdirSync(nestedCloudDataDir);
  rewritePermit(fixture, (permit) => {
    permit.cloudDataDir = nestedCloudDataDir;
    fixture.env.YIYU_CLOUD_DATA_DIR = nestedCloudDataDir;
  });
  assert.throws(() => loadWithTestTrust(fixture), /不得相同或互相嵌套/);
});

test('rejects a fixture manifest outside the synthetic root', (t) => {
  const fixture = makePermitFixture(t);
  const outsideManifest = path.join(fixture.root, 'outside-manifest.json');
  fs.copyFileSync(fixture.permit.syntheticFixtureManifestPath, outsideManifest);
  fs.chmodSync(outsideManifest, 0o444);
  rewritePermit(fixture, (permit) => { permit.syntheticFixtureManifestPath = outsideManifest; });
  assert.throws(() => loadWithTestTrust(fixture), /清单必须位于合成资料根目录内/);
});

test('rejects a symlink even when its target bytes match the fixture manifest', (t) => {
  const fixture = makePermitFixture(t);
  const outsideTarget = path.join(fixture.root, 'outside-target.txt');
  fs.copyFileSync(fixture.fixturePath, outsideTarget);
  fs.unlinkSync(fixture.fixturePath);
  fs.symlinkSync(outsideTarget, fixture.fixturePath);
  assert.throws(() => loadWithTestTrust(fixture), /不得为软链接/);
});

test('rejects an intermediate-directory symlink escaping the synthetic root', (t) => {
  const fixture = makePermitFixture(t);
  const outsideRoot = path.join(fixture.root, 'outside-fixture-root');
  fs.mkdirSync(outsideRoot);
  const outsideTarget = path.join(outsideRoot, 'synthetic-client-brief.txt');
  const fixtureRaw = fs.readFileSync(fixture.fixturePath);
  fs.writeFileSync(outsideTarget, fixtureRaw, { mode: 0o444 });
  fs.symlinkSync(outsideRoot, path.join(fixture.syntheticFixtureRoot, 'linked-directory'));
  const manifestSha = writeReadonlyJson(fixture.permit.syntheticFixtureManifestPath, {
    schemaVersion: 1,
    kind: 'yiyu.synthetic-fixture-manifest.v1',
    files: [{
      relativePath: 'linked-directory/synthetic-client-brief.txt',
      sha256: sha256(fixtureRaw),
      size: fixtureRaw.length,
    }],
  });
  rewritePermit(fixture, (permit) => { permit.syntheticFixtureManifestSha256 = manifestSha; });
  assert.throws(() => loadWithTestTrust(fixture), /软链接|越出/);
});

test('resume fails closed until a chained clean-shutdown contract exists', () => {
  assert.throws(
    () => writeImmutableLabAuthorityBinding(
      { lifecycleLabStartupMode: 'resume' },
      { runtimeManifestPath: '/not-used', runtimeRunId: 'not-used' },
      {},
    ),
    /恢复合同尚未冻结/,
  );
});
