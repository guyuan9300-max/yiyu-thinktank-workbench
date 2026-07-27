import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  LAB_RUNTIME_MANIFEST_FILE,
  expectedLifecycleLabSecretNamespace,
  parseLifecycleLabRunnerArguments,
  parseRuntimePortOverride,
  validateLifecycleLabRuntime,
  writeImmutableLifecycleLabManifest,
} from '../../build/main/runtimePortPolicy.js';

function isolatedFixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-isolation-policy-'));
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
      YIYU_SECRET_STORE_NAMESPACE: expectedLifecycleLabSecretNamespace(workbenchDataDir, cloudDataDir),
      VITE_DEV_SERVER_URL: 'http://127.0.0.1:4176',
    },
  };
}

function provisionResumableFixture(t) {
  const fixture = isolatedFixture(t);
  const freshConfig = validateLifecycleLabRuntime({ env: fixture.env });
  writeImmutableLifecycleLabManifest(freshConfig, {
    runId: 'run-resume-contract',
    createdAt: '2026-07-21T00:00:00.000Z',
    pid: 123,
  });
  fs.writeFileSync(path.join(fixture.workbenchDataDir, 'app.db'), 'isolated-workbench-data');
  fs.writeFileSync(path.join(fixture.cloudDataDir, 'yiyu_cloud.db'), 'isolated-cloud-data');
  const manifestRaw = fs.readFileSync(manifestPaths(fixture)[0]);
  fixture.env.YIYU_LAB_MANIFEST_SHA256 = createHash('sha256').update(manifestRaw).digest('hex');
  fixture.env.YIYU_LAB_RESUME = '1';
  return fixture;
}

function manifestPaths(fixture) {
  return [
    path.join(fixture.workbenchDataDir, LAB_RUNTIME_MANIFEST_FILE),
    path.join(fixture.cloudDataDir, LAB_RUNTIME_MANIFEST_FILE),
  ];
}

function rewriteManifest(manifestPath, mutate) {
  const current = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  const next = mutate({ ...current });
  fs.chmodSync(manifestPath, 0o644);
  fs.writeFileSync(manifestPath, `${JSON.stringify(next, null, 2)}\n`);
  fs.chmodSync(manifestPath, 0o444);
}

test('accepts an explicit isolated runtime port', () => {
  assert.equal(parseRuntimePortOverride('47833', 'YIYU_BACKEND_PORT'), 47833);
  assert.equal(parseRuntimePortOverride(' 4176 ', 'YIYU_RENDERER_PORT'), 4176);
});

test('keeps the default path when no override is provided', () => {
  assert.equal(parseRuntimePortOverride(undefined, 'YIYU_BACKEND_PORT'), undefined);
  assert.equal(parseRuntimePortOverride(' ', 'YIYU_BACKEND_PORT'), undefined);
});

test('rejects invalid or privileged ports instead of silently falling back', () => {
  for (const raw of ['abc', '47833.5', '0', '1023', '65536']) {
    assert.throws(
      () => parseRuntimePortOverride(raw, 'YIYU_BACKEND_PORT'),
      /1024 到 65535/,
    );
  }
});

test('accepts only a fully isolated and fresh lifecycle lab', (t) => {
  const fixture = isolatedFixture(t);
  const config = validateLifecycleLabRuntime({ env: fixture.env });
  assert.equal(config.workbenchDataDir, fs.realpathSync(fixture.workbenchDataDir));
  assert.equal(config.cloudDataDir, fs.realpathSync(fixture.cloudDataDir));
  assert.equal(config.rendererUrl, 'http://127.0.0.1:4176');
});

test('supervised child phase accepts only the exact nonce claim and private lease', (t) => {
  const fixture = isolatedFixture(t);
  const claimPath = path.join(
    fixture.evidenceDir,
    `.yiyu-lab-permit-nonce-${'a'.repeat(64)}.claimed.json`,
  );
  const leasePath = path.join(fixture.evidenceDir, 'supervisor-lease.json');
  fs.writeFileSync(claimPath, '{}\n', { mode: 0o444 });
  fs.chmodSync(claimPath, 0o444);
  fs.writeFileSync(leasePath, '{}\n', { mode: 0o600 });
  fs.chmodSync(leasePath, 0o600);

  const config = validateLifecycleLabRuntime({
    env: fixture.env,
    evidenceDirectoryPhase: 'supervised-child',
  });
  assert.equal(config.evidenceDir, fs.realpathSync(fixture.evidenceDir));

  fs.writeFileSync(path.join(fixture.evidenceDir, '.unexpected'), 'blocked');
  assert.throws(
    () => validateLifecycleLabRuntime({
      env: fixture.env,
      evidenceDirectoryPhase: 'supervised-child',
    }),
    /只能包含唯一许可认领回执和监督租约/,
  );
});

test('supervised child phase rejects writable claims and non-private leases', (t) => {
  const fixture = isolatedFixture(t);
  const claimPath = path.join(
    fixture.evidenceDir,
    `.yiyu-lab-permit-nonce-${'b'.repeat(64)}.claimed.json`,
  );
  const leasePath = path.join(fixture.evidenceDir, 'supervisor-lease.json');
  fs.writeFileSync(claimPath, '{}\n', { mode: 0o644 });
  fs.chmodSync(claimPath, 0o644);
  fs.writeFileSync(leasePath, '{}\n', { mode: 0o600 });
  fs.chmodSync(leasePath, 0o600);
  assert.throws(
    () => validateLifecycleLabRuntime({
      env: fixture.env,
      evidenceDirectoryPhase: 'supervised-child',
    }),
    /许可认领回执必须只读/,
  );

  fs.chmodSync(claimPath, 0o444);
  fs.chmodSync(leasePath, 0o644);
  assert.throws(
    () => validateLifecycleLabRuntime({
      env: fixture.env,
      evidenceDirectoryPhase: 'supervised-child',
    }),
    /监督租约不得向组或其他用户开放/,
  );
});

test('rejects every shared DEV port and implicit port fallback', (t) => {
  for (const forbiddenPort of [4173, 4174, 47829, 47830, 47831, 47832]) {
    const fixture = isolatedFixture(t);
    assert.throws(
      () => validateLifecycleLabRuntime({
        env: { ...fixture.env, YIYU_BACKEND_PORT: String(forbiddenPort) },
      }),
      /共享 DEV 禁用端口/,
    );
  }
  const fixture = isolatedFixture(t);
  const env = { ...fixture.env };
  delete env.YIYU_RENDERER_PORT;
  assert.throws(() => validateLifecycleLabRuntime({ env }), /必须显式设置 YIYU_RENDERER_PORT/);
});

test('rejects reused, nested, or known-real data directories', (t) => {
  const reused = isolatedFixture(t);
  fs.writeFileSync(path.join(reused.workbenchDataDir, 'app.db'), 'not-a-real-db');
  assert.throws(
    () => validateLifecycleLabRuntime({ env: reused.env }),
    /不是全新空目录/,
  );

  const nested = isolatedFixture(t);
  const nestedCloud = path.join(nested.workbenchDataDir, 'cloud');
  fs.rmSync(nested.cloudDataDir, { recursive: true });
  fs.mkdirSync(nestedCloud);
  assert.throws(
    () => validateLifecycleLabRuntime({
      env: { ...nested.env, YIYU_CLOUD_DATA_DIR: nestedCloud },
    }),
    /必须是两个独立目录/,
  );

  const real = isolatedFixture(t);
  assert.throws(
    () => validateLifecycleLabRuntime({
      env: real.env,
      forbiddenDataRoots: [real.workbenchDataDir],
    }),
    /误指真实或共享目录/,
  );
});

test('rejects inherited remote write targets, shared secrets, and reload', (t) => {
  const remote = isolatedFixture(t);
  assert.throws(
    () => validateLifecycleLabRuntime({
      env: { ...remote.env, YIYU_REMOTE_CLOUD_API_URL: 'https://example.com' },
    }),
    /禁止配置远端写目标/,
  );
  const secret = isolatedFixture(t);
  assert.throws(
    () => validateLifecycleLabRuntime({
      env: { ...secret.env, YIYU_CLOUD_SECRET_KEY: 'shared-secret' },
    }),
    /禁止复用 YIYU_CLOUD_SECRET_KEY/,
  );
  const reload = isolatedFixture(t);
  assert.throws(
    () => validateLifecycleLabRuntime({
      env: { ...reload.env, YIYU_BACKEND_NO_RELOAD: '0' },
    }),
    /YIYU_BACKEND_NO_RELOAD=1/,
  );
});

test('writes one read-only immutable run manifest and refuses reuse', (t) => {
  const fixture = isolatedFixture(t);
  const config = validateLifecycleLabRuntime({ env: fixture.env });
  const manifestPath = writeImmutableLifecycleLabManifest(config, {
    runId: 'run-contract-1',
    createdAt: '2026-07-21T00:00:00.000Z',
    pid: 123,
  });
  assert.equal(path.basename(manifestPath), LAB_RUNTIME_MANIFEST_FILE);
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  assert.equal(manifest.schemaVersion, 2);
  assert.equal(manifest.kind, 'yiyu.lifecycle-lab-runtime.v2');
  assert.equal(manifest.remoteWritesEnabled, false);
  assert.equal(manifest.cloudBackendMode, 'disabled_by_contract');
  assert.equal(manifest.cloudBackendUrl, null);
  assert.equal(fs.statSync(manifestPath).mode & 0o777, 0o444);
  assert.equal(
    fs.statSync(path.join(config.cloudDataDir, LAB_RUNTIME_MANIFEST_FILE)).mode & 0o777,
    0o444,
  );
  assert.throws(
    () => writeImmutableLifecycleLabManifest(config, {
      runId: 'run-contract-2',
      createdAt: '2026-07-21T00:01:00.000Z',
      pid: 456,
    }),
    /EEXIST/,
  );
});

test('default mode still refuses any non-empty or previously used lab directory', (t) => {
  const fixture = provisionResumableFixture(t);
  delete fixture.env.YIYU_LAB_RESUME;
  delete fixture.env.YIYU_LAB_MANIFEST_SHA256;
  assert.throws(
    () => validateLifecycleLabRuntime({ env: fixture.env }),
    /不是全新空目录/,
  );
});

test('explicit resume accepts only the exact immutable receipt pair and never rewrites it', (t) => {
  const fixture = provisionResumableFixture(t);
  const [workbenchManifestPath, cloudManifestPath] = manifestPaths(fixture);
  const before = fs.readFileSync(workbenchManifestPath, 'utf8');

  const config = validateLifecycleLabRuntime({ env: fixture.env });
  assert.equal(config.lifecycleLabStartupMode, 'resume');
  const returnedPath = writeImmutableLifecycleLabManifest(config, {
    runId: 'must-not-replace-original-run',
    createdAt: '2099-01-01T00:00:00.000Z',
    pid: 999,
  });

  assert.equal(returnedPath, path.join(config.workbenchDataDir, LAB_RUNTIME_MANIFEST_FILE));
  assert.equal(fs.readFileSync(workbenchManifestPath, 'utf8'), before);
  assert.equal(fs.readFileSync(cloudManifestPath, 'utf8'), before);
  assert.equal(JSON.parse(before).runId, 'run-resume-contract');
});

test('resume rejects a missing half, divergent copies, writable receipts, and receipt symlinks', (t) => {
  const missing = provisionResumableFixture(t);
  fs.unlinkSync(manifestPaths(missing)[1]);
  assert.throws(
    () => validateLifecycleLabRuntime({ env: missing.env }),
    /两边都存在|成对存在/,
  );

  const divergent = provisionResumableFixture(t);
  rewriteManifest(manifestPaths(divergent)[1], (manifest) => ({ ...manifest, pid: 456 }));
  assert.throws(
    () => validateLifecycleLabRuntime({ env: divergent.env }),
    /内容不完全一致/,
  );

  const writable = provisionResumableFixture(t);
  fs.chmodSync(manifestPaths(writable)[0], 0o644);
  assert.throws(
    () => validateLifecycleLabRuntime({ env: writable.env }),
    /只读|不可变/,
  );

  const linked = provisionResumableFixture(t);
  const [linkedWorkbenchManifest, linkedCloudManifest] = manifestPaths(linked);
  fs.chmodSync(linkedCloudManifest, 0o644);
  fs.unlinkSync(linkedCloudManifest);
  fs.symlinkSync(linkedWorkbenchManifest, linkedCloudManifest);
  assert.throws(
    () => validateLifecycleLabRuntime({ env: linked.env }),
    /软链接/,
  );
});

test('resume rejects even matching receipts when any current authority field was tampered', (t) => {
  const cases = [
    ['schemaVersion', (manifest) => ({ ...manifest, schemaVersion: 1 })],
    ['kind', (manifest) => ({ ...manifest, kind: 'yiyu.lifecycle-lab-runtime.tampered' })],
    ['workbenchDataDir', (manifest) => ({ ...manifest, workbenchDataDir: `${manifest.workbenchDataDir}-other` })],
    ['cloudDataDir', (manifest) => ({ ...manifest, cloudDataDir: `${manifest.cloudDataDir}-other` })],
    ['rendererPort', (manifest) => ({ ...manifest, rendererPort: 4188 })],
    ['backendPort', (manifest) => ({ ...manifest, backendPort: 47988 })],
    ['cloudBackendPort', (manifest) => ({ ...manifest, cloudBackendPort: 47989 })],
    ['cloudBackendMode', (manifest) => ({ ...manifest, cloudBackendMode: 'running' })],
    ['cloudBackendUrl', (manifest) => ({ ...manifest, cloudBackendUrl: 'http://127.0.0.1:47944' })],
    ['rendererUrl', (manifest) => ({ ...manifest, rendererUrl: 'http://127.0.0.1:4188' })],
    ['secretNamespace', (manifest) => ({ ...manifest, secretNamespace: 'shared-secret-namespace' })],
    ['remoteWritesEnabled', (manifest) => ({ ...manifest, remoteWritesEnabled: true })],
  ];

  for (const [label, mutate] of cases) {
    const fixture = provisionResumableFixture(t);
    for (const manifestPath of manifestPaths(fixture)) {
      rewriteManifest(manifestPath, mutate);
    }
    assert.throws(
      () => validateLifecycleLabRuntime({ env: fixture.env }),
      /外部权威指纹|与当前隔离启动参数不一致|版本无效|类型无效/,
      label,
    );
  }
});

test('resume rejects paired metadata tampering against the external manifest authority', (t) => {
  const fixture = provisionResumableFixture(t);
  for (const manifestPath of manifestPaths(fixture)) {
    rewriteManifest(manifestPath, (manifest) => ({
      ...manifest,
      runId: 'tampered-paired-run',
      createdAt: '2099-01-01T00:00:00.000Z',
      pid: 999999,
    }));
  }
  assert.throws(
    () => validateLifecycleLabRuntime({ env: fixture.env }),
    /外部权威指纹|SHA-256|篡改/,
  );
});

test('resume requires a valid externally pinned manifest digest', (t) => {
  const missing = provisionResumableFixture(t);
  delete missing.env.YIYU_LAB_MANIFEST_SHA256;
  assert.throws(
    () => validateLifecycleLabRuntime({ env: missing.env }),
    /YIYU_LAB_MANIFEST_SHA256/,
  );

  const malformed = provisionResumableFixture(t);
  malformed.env.YIYU_LAB_MANIFEST_SHA256 = 'not-a-sha256';
  assert.throws(
    () => validateLifecycleLabRuntime({ env: malformed.env }),
    /YIYU_LAB_MANIFEST_SHA256/,
  );
});

test('resume rechecks the external authority immediately before using the existing manifests', (t) => {
  const fixture = provisionResumableFixture(t);
  const config = validateLifecycleLabRuntime({ env: fixture.env });
  for (const manifestPath of manifestPaths(fixture)) {
    rewriteManifest(manifestPath, (manifest) => ({ ...manifest, runId: 'swapped-after-validation' }));
  }
  assert.throws(
    () => writeImmutableLifecycleLabManifest(config, {
      runId: 'must-not-be-used',
      createdAt: '2099-01-01T00:00:00.000Z',
      pid: 999999,
    }),
    /外部权威指纹|篡改/,
  );
});

test('resume still rejects linked directories, known-real roots, shared ports, and remote writes', (t) => {
  const linked = provisionResumableFixture(t);
  const linkedWorkbenchDir = path.join(linked.root, 'workbench-link');
  fs.symlinkSync(linked.workbenchDataDir, linkedWorkbenchDir, 'dir');
  linked.env.YIYU_WORKBENCH_DATA_DIR = linkedWorkbenchDir;
  linked.env.YIYU_SECRET_STORE_NAMESPACE = expectedLifecycleLabSecretNamespace(
    linkedWorkbenchDir,
    linked.cloudDataDir,
  );
  assert.throws(
    () => validateLifecycleLabRuntime({ env: linked.env }),
    /软链接/,
  );

  const real = provisionResumableFixture(t);
  assert.throws(
    () => validateLifecycleLabRuntime({
      env: real.env,
      forbiddenDataRoots: [real.workbenchDataDir],
    }),
    /误指真实或共享目录/,
  );

  const realParent = provisionResumableFixture(t);
  const nestedRealDataRoot = path.join(realParent.workbenchDataDir, 'nested-real-data');
  fs.mkdirSync(nestedRealDataRoot);
  assert.throws(
    () => validateLifecycleLabRuntime({
      env: realParent.env,
      forbiddenDataRoots: [nestedRealDataRoot],
    }),
    /误指真实或共享目录/,
  );

  const sharedPort = provisionResumableFixture(t);
  sharedPort.env.YIYU_BACKEND_PORT = '47831';
  assert.throws(
    () => validateLifecycleLabRuntime({ env: sharedPort.env }),
    /共享 DEV 禁用端口/,
  );

  const remote = provisionResumableFixture(t);
  remote.env.YIYU_REMOTE_CLOUD_API_URL = 'https://example.com';
  assert.throws(
    () => validateLifecycleLabRuntime({ env: remote.env }),
    /禁止配置远端写目标/,
  );

  const inheritedCloud = provisionResumableFixture(t);
  inheritedCloud.env.YIYU_CLOUD_API_URL = 'https://example.com';
  assert.throws(
    () => validateLifecycleLabRuntime({ env: inheritedCloud.env }),
    /禁止继承 YIYU_CLOUD_API_URL/,
  );
});

test('resume flag must be explicit and valid', (t) => {
  const fixture = isolatedFixture(t);
  fixture.env.YIYU_LAB_RESUME = 'yes';
  assert.throws(
    () => validateLifecycleLabRuntime({ env: fixture.env }),
    /YIYU_LAB_RESUME 只能是 1 或 0/,
  );
});

test('runner consumes exactly one explicit resume flag instead of forwarding it to Electron', () => {
  assert.deepEqual(
    parseLifecycleLabRunnerArguments(['.', '--resume'], undefined),
    { appArgs: ['.'], resumeEnvValue: '1' },
  );
  assert.deepEqual(
    parseLifecycleLabRunnerArguments(['.'], undefined),
    { appArgs: ['.'], resumeEnvValue: undefined },
  );
  assert.throws(
    () => parseLifecycleLabRunnerArguments(['--resume', '--resume'], undefined),
    /只能显式提供一次/,
  );
  assert.throws(
    () => parseLifecycleLabRunnerArguments(['--resume'], '0'),
    /现有 YIYU_LAB_RESUME 配置冲突/,
  );
});
