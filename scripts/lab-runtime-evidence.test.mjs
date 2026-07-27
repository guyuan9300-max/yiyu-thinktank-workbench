import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';
import test from 'node:test';

let policy;
let compileRoot;

test.before(async () => {
  compileRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-runtime-policy-source-'));
  const outputPath = path.join(compileRoot, 'runtimePortPolicy.mjs');
  const result = spawnSync(
    path.resolve('node_modules/.bin/esbuild'),
    [
      path.resolve('src/main/runtimePortPolicy.ts'),
      '--bundle',
      '--platform=node',
      '--format=esm',
      '--target=node22',
      `--outfile=${outputPath}`,
    ],
    { cwd: path.resolve('.'), encoding: 'utf8' },
  );
  assert.equal(result.status, 0, result.stderr || result.stdout);
  policy = await import(`${pathToFileURL(outputPath).href}?source=${Date.now()}`);
});

test.after(() => {
  if (compileRoot) fs.rmSync(compileRoot, { recursive: true, force: true });
});

function isolatedFixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-lab-evidence-'));
  const workbenchDataDir = path.join(root, 'workbench');
  const cloudDataDir = path.join(root, 'cloud');
  const evidenceDir = path.join(root, 'external-evidence');
  fs.mkdirSync(workbenchDataDir);
  fs.mkdirSync(cloudDataDir);
  fs.mkdirSync(evidenceDir);
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return {
    root,
    workbenchDataDir,
    cloudDataDir,
    evidenceDir,
    env: {
      YIYU_LAB_MODE: '1',
      YIYU_BACKEND_NO_RELOAD: '1',
      YIYU_RENDERER_PORT: '4176',
      YIYU_BACKEND_PORT: '47833',
      YIYU_CLOUD_BACKEND_PORT: '47834',
      YIYU_WORKBENCH_DATA_DIR: workbenchDataDir,
      YIYU_CLOUD_DATA_DIR: cloudDataDir,
      YIYU_LAB_EVIDENCE_DIR: evidenceDir,
      YIYU_SECRET_STORE_NAMESPACE: policy.expectedLifecycleLabSecretNamespace(
        workbenchDataDir,
        cloudDataDir,
      ),
      VITE_DEV_SERVER_URL: 'http://127.0.0.1:4176',
    },
  };
}

test('fresh startup writes one immutable external manifest fingerprint by exclusive create', (t) => {
  const fixture = isolatedFixture(t);
  const config = policy.validateLifecycleLabRuntime({ env: fixture.env });
  const manifestPath = policy.writeImmutableLifecycleLabManifest(config, {
    runId: 'external-authority-contract',
    createdAt: '2026-07-21T00:00:00.000Z',
    pid: 123,
  });
  const receipt = policy.writeExternalLifecycleLabManifestFingerprint(config, manifestPath);

  assert.equal(path.dirname(receipt.fingerprintPath), fs.realpathSync(fixture.evidenceDir));
  assert.equal(path.basename(receipt.fingerprintPath), policy.LAB_RUNTIME_MANIFEST_FINGERPRINT_FILE);
  assert.match(receipt.manifestSha256, /^[a-f0-9]{64}$/);
  assert.equal(fs.readFileSync(receipt.fingerprintPath, 'utf8'), `${receipt.manifestSha256}\n`);
  assert.equal(fs.lstatSync(receipt.fingerprintPath).isSymbolicLink(), false);
  assert.equal(fs.statSync(receipt.fingerprintPath).mode & 0o222, 0);
  assert.throws(
    () => policy.writeExternalLifecycleLabManifestFingerprint(config, manifestPath),
    /EEXIST|已经存在|拒绝覆盖/,
  );
});

test('evidence directory is explicit, absolute, isolated, empty for fresh runs, and not a symlink', (t) => {
  const missing = isolatedFixture(t);
  delete missing.env.YIYU_LAB_EVIDENCE_DIR;
  assert.throws(
    () => policy.validateLifecycleLabRuntime({ env: missing.env }),
    /YIYU_LAB_EVIDENCE_DIR.*绝对路径/,
  );

  const nested = isolatedFixture(t);
  nested.env.YIYU_LAB_EVIDENCE_DIR = path.join(nested.workbenchDataDir, 'evidence');
  fs.mkdirSync(nested.env.YIYU_LAB_EVIDENCE_DIR);
  assert.throws(
    () => policy.validateLifecycleLabRuntime({ env: nested.env }),
    /证据目录.*数据目录|数据目录.*证据目录/,
  );

  const reused = isolatedFixture(t);
  fs.writeFileSync(path.join(reused.evidenceDir, 'old.txt'), 'old authority');
  assert.throws(
    () => policy.validateLifecycleLabRuntime({ env: reused.env }),
    /YIYU_LAB_EVIDENCE_DIR.*全新空目录|不是全新空目录/,
  );

  const symlinked = isolatedFixture(t);
  const realEvidence = path.join(symlinked.root, 'real-evidence');
  const evidenceLink = path.join(symlinked.root, 'evidence-link');
  fs.mkdirSync(realEvidence);
  fs.symlinkSync(realEvidence, evidenceLink);
  symlinked.env.YIYU_LAB_EVIDENCE_DIR = evidenceLink;
  assert.throws(
    () => policy.validateLifecycleLabRuntime({ env: symlinked.env }),
    /YIYU_LAB_EVIDENCE_DIR 不得使用软链接目录/,
  );
});

test('evidence directory cannot overlap any forbidden real or shared root', (t) => {
  const fixture = isolatedFixture(t);
  assert.throws(
    () => policy.validateLifecycleLabRuntime({
      env: fixture.env,
      forbiddenDataRoots: [fixture.evidenceDir],
    }),
    /证据目录误指真实或共享目录/,
  );
});

test('fresh parent rejects template env, while supervised child accepts only exact app.db bytes', (t) => {
  const injected = isolatedFixture(t);
  injected.env.YIYU_LAB_DATABASE_TEMPLATE_SHA256 = 'a'.repeat(64);
  assert.throws(
    () => policy.validateLifecycleLabRuntime({ env: injected.env }),
    /只能由总监督进程在许可验证后注入/,
  );

  const child = isolatedFixture(t);
  const databasePath = path.join(child.workbenchDataDir, 'app.db');
  const identityPath = path.join(child.root, 'template-identity.json');
  fs.writeFileSync(databasePath, 'signed-template-bytes');
  fs.writeFileSync(identityPath, 'frozen-identity');
  fs.chmodSync(identityPath, 0o444);
  const databaseRaw = fs.readFileSync(databasePath);
  const identityRaw = fs.readFileSync(identityPath);
  child.env.YIYU_LAB_DATABASE_TEMPLATE_SHA256 = createHash('sha256').update(databaseRaw).digest('hex');
  child.env.YIYU_LAB_DATABASE_TEMPLATE_SIZE = String(databaseRaw.length);
  child.env.YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_PATH = identityPath;
  child.env.YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_SHA256 = createHash('sha256').update(identityRaw).digest('hex');
  const config = policy.validateLifecycleLabRuntime({
    env: child.env,
    workbenchDirectoryPhase: 'template-installed',
  });
  assert.equal(config.workbenchDataDir, fs.realpathSync(child.workbenchDataDir));

  fs.writeFileSync(path.join(child.workbenchDataDir, 'unexpected.txt'), 'bad');
  assert.throws(
    () => policy.validateLifecycleLabRuntime({
      env: child.env,
      workbenchDirectoryPhase: 'template-installed',
    }),
    /只能包含唯一获签 app\.db 模板/,
  );
});

test('caller cannot inject a second debugger or user-data boundary', () => {
  for (const argument of [
    '--remote-debugging-port=9999',
    '--remote-debugging-address=0.0.0.0',
    '--inspect=9229',
    '--user-data-dir=/tmp/foreign',
  ]) {
    assert.throws(
      () => policy.parseLifecycleLabRunnerArguments(['.', argument], undefined),
      /禁止调用方注入 Chromium\/Node 调试参数/,
    );
  }
});

test('an external fingerprint file never self-authorizes resume without an operator digest', (t) => {
  const fixture = isolatedFixture(t);
  const freshConfig = policy.validateLifecycleLabRuntime({ env: fixture.env });
  const manifestPath = policy.writeImmutableLifecycleLabManifest(freshConfig, {
    runId: 'resume-needs-operator-input',
    createdAt: '2026-07-21T00:00:00.000Z',
    pid: 123,
  });
  policy.writeExternalLifecycleLabManifestFingerprint(freshConfig, manifestPath);
  fs.writeFileSync(path.join(fixture.workbenchDataDir, 'app.db'), 'isolated');
  fs.writeFileSync(path.join(fixture.cloudDataDir, 'yiyu_cloud.db'), 'isolated');

  const resumeEnv = { ...fixture.env, YIYU_LAB_RESUME: '1' };
  assert.throws(
    () => policy.validateLifecycleLabRuntime({ env: resumeEnv }),
    /YIYU_LAB_MANIFEST_SHA256.*64 位 SHA-256/,
  );
});

test('main process emits the operator-visible external path and digest from the signed receipt', () => {
  const mainSource = fs.readFileSync(path.resolve('src/main/main.ts'), 'utf8');
  assert.match(mainSource, /writeExternalLifecycleLabManifestFingerprint/);
  assert.match(mainSource, /fingerprintPath/);
  assert.match(mainSource, /manifestSha256/);
  assert.match(mainSource, /console\.log/);
});
