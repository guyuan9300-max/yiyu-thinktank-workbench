import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import test from 'node:test';

import {
  writeRun004RuntimeEvidence,
} from './run004-runtime-evidence.mjs';
import {
  createRun004DatabaseFixtureBundle,
} from './lab-database-template.mjs';

const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');
const projectRoot = path.resolve('.');
const python = path.join(projectRoot, 'backend', '.venv', 'bin', 'python');

function writeJson(target, payload, mode = 0o444) {
  const raw = Buffer.from(`${JSON.stringify(payload, null, 2)}\n`);
  fs.writeFileSync(target, raw);
  fs.chmodSync(target, mode);
  return sha256(raw);
}

function buildCategory(files) {
  const hash = createHash('sha256');
  for (const entry of files) {
    hash.update(entry.path);
    hash.update('\0');
    hash.update(String(entry.size));
    hash.update('\0');
    hash.update(entry.sha256);
    hash.update('\n');
  }
  return { digest: hash.digest('hex'), fileCount: files.length, files };
}

function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'cycle004-run004-runtime-evidence-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const templateRoot = path.join(root, 'schema-template');
  const built = spawnSync(
    python,
    ['-m', 'app.services.lab_database_template', 'build', templateRoot],
    { cwd: path.join(projectRoot, 'backend'), encoding: 'utf8' },
  );
  assert.equal(built.status, 0, built.stderr || built.stdout);
  const bundle = createRun004DatabaseFixtureBundle({
    documentFixtureRoot: path.join(projectRoot, 'evidence', 'fixtures', 'cycle004-run004-docqa-001'),
    databaseTemplateRoot: templateRoot,
    targetRoot: path.join(root, 'cycle004-run004-fixtures'),
  });
  const workbenchDataDir = path.join(root, 'cycle004-run004-workbench');
  const cloudDataDir = path.join(root, 'cycle004-run004-cloud');
  const evidenceDir = path.join(root, 'cycle004-run004-evidence');
  fs.mkdirSync(workbenchDataDir);
  fs.mkdirSync(cloudDataDir);
  fs.mkdirSync(evidenceDir);
  fs.copyFileSync(bundle.template.databasePath, path.join(workbenchDataDir, 'app.db'));
  const programManifestPath = path.join(root, 'cycle004-run004-program.json');
  const programManifestSha256 = writeJson(programManifestPath, { program_id: 'test' });
  const buildCore = {
    schemaVersion: 1,
    kind: 'yiyu-lifecycle-lab-build-identity',
    source: buildCategory([{ path: 'src/a.ts', size: 1, sha256: 'a'.repeat(64) }]),
    dependencies: buildCategory([{ path: 'package-lock.json', size: 2, sha256: 'b'.repeat(64) }]),
    compiled: buildCategory([{ path: 'dist/a.js', size: 3, sha256: 'c'.repeat(64) }]),
  };
  const buildReceiptDigest = sha256(Buffer.from(JSON.stringify(buildCore)));
  const buildIdentityPath = path.join(root, 'cycle004-run004-build-identity.json');
  writeJson(buildIdentityPath, { ...buildCore, receiptDigest: buildReceiptDigest });
  const permitPath = path.join(root, 'cycle004-run004-permit.json');
  const permit = {
    experimentId: 'cycle004-run004',
    runNamespace: 'cycle004_run004',
    allowedChain: 'CHAIN-P0-DOC-QA-001',
    remoteWritesEnabled: false,
    externalModelsEnabled: false,
    nonce: 'cycle004_run004_runtime_evidence_nonce_1234',
    rendererPort: 4190,
    backendPort: 47955,
    cloudBackendPort: 9240,
    workbenchDataDir,
    cloudDataDir,
    evidenceDir,
    syntheticFixtureRoot: bundle.root,
    syntheticFixtureManifestPath: bundle.manifestPath,
    syntheticFixtureManifestSha256: bundle.manifestSha256,
    programManifestPath,
    programManifestSha256,
    buildReceiptDigest,
  };
  const permitSha256 = writeJson(permitPath, permit);
  const bindingPayload = {
    schemaVersion: 1,
    kind: 'yiyu.lifecycle-lab-authority-binding.v1',
    experimentId: 'cycle004-run004',
    runNamespace: 'cycle004_run004',
    runtimeRunId: '12345678-1234-1234-1234-123456789abc',
    authorizationPermitSha256: permitSha256,
    programManifestSha256,
    buildReceiptDigest,
    workbenchDataDir,
    evidenceDir,
    rendererPort: 4190,
    backendPort: 47955,
    remoteWritesEnabled: false,
    externalModelsEnabled: false,
  };
  const bindingPath = path.join(workbenchDataDir, '.yiyu-lab-authority-binding.json');
  const bindingSha256 = writeJson(bindingPath, bindingPayload);
  const startupReceipt = {
    schemaVersion: 1,
    kind: 'yiyu.run004-database-startup-schema-receipt.v1',
    experimentId: 'cycle004-run004',
    runNamespace: 'cycle004_run004',
    runtimeRunId: bindingPayload.runtimeRunId,
    runtimeBindingSha256: bindingSha256,
    databasePath: path.join(workbenchDataDir, 'app.db'),
    templateSchemaDigest: bundle.template.identity.schemaDigest,
    runtimeSchemaDigest: bundle.template.identity.schemaDigest,
    runtimeOpenedVerifyOnly: true,
    migrationBackupCreated: false,
    quickCheck: ['ok'],
    schemaAuthorizer: {
      schemaSealed: true,
      schemaMutationActionsSeen: 0,
      schemaMutationActionsAllowed: 0,
      schemaMutationActionsDenied: 0,
    },
  };
  return {
    loadedPermit: { permit, permitPath, permitSha256 },
    buildIdentityPath,
    runtimeFacts: {
      electronPid: 31001,
      backendPid: 31002,
      cdpTargetId: 'page-cycle004-run004',
      startupReceipt,
    },
  };
}

test('writes scope, runtime and database identities bound to one real permit/build/binding', (t) => {
  const item = fixture(t);
  const result = writeRun004RuntimeEvidence({
    ...item,
    pythonPath: python,
  });
  assert.equal(result.scope.path.endsWith('run004-frontend-scope.json'), true);
  assert.equal(result.driverEnv.YIYU_CDP_BASE, 'http://127.0.0.1:9240');
  const scope = JSON.parse(fs.readFileSync(result.scope.path, 'utf8'));
  assert.equal(scope.fixture.clientId, 'client_cycle004_run004_12345678_fixture');
  assert.equal(scope.fixture.sandboxId, 'sbx_cycle004_run004_12345678_workbench');
  assert.equal(scope.approval.livePreflightPassed, true);
  for (const target of [
    result.scope.path,
    result.runtimeIdentity.path,
    result.databaseIdentity.path,
  ]) {
    assert.equal(fs.statSync(target).mode & 0o222, 0);
  }
});

test('fails closed when startup Schema counters or binding identity drift', (t) => {
  const item = fixture(t);
  item.runtimeFacts.startupReceipt.schemaAuthorizer.schemaMutationActionsSeen = 1;
  assert.throws(
    () => writeRun004RuntimeEvidence({ ...item, pythonPath: python }),
    /零 Schema 写入回执没有闭合/,
  );
});
