import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import test from 'node:test';

import {
  LAB_DATABASE_TEMPLATE_IDENTITY_PATH_ENV,
  LAB_DATABASE_TEMPLATE_IDENTITY_SHA_ENV,
  LAB_DATABASE_TEMPLATE_SHA_ENV,
  LAB_DATABASE_TEMPLATE_SIZE_ENV,
  createRun004DatabaseFixtureBundle,
  installSignedLabDatabaseTemplate,
  validateRun004DatabaseFixtureBundle,
} from './lab-database-template.mjs';

const projectRoot = path.resolve('.');
const python = path.join(projectRoot, 'backend', '.venv', 'bin', 'python');
const documentFixtureRoot = path.join(projectRoot, 'evidence', 'fixtures', 'cycle004-run004-docqa-001');

function makeFixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'run004-db-template-node-'));
  const templateRoot = path.join(root, 'template');
  const bundleRoot = path.join(root, 'bundle');
  const workbenchDataDir = path.join(root, 'cycle004-run004-workbench');
  fs.mkdirSync(workbenchDataDir);
  const built = spawnSync(
    python,
    ['-m', 'app.services.lab_database_template', 'build', templateRoot],
    { cwd: path.join(projectRoot, 'backend'), encoding: 'utf8' },
  );
  assert.equal(built.status, 0, built.stderr || built.stdout);
  const bundle = createRun004DatabaseFixtureBundle({
    documentFixtureRoot,
    databaseTemplateRoot: templateRoot,
    targetRoot: bundleRoot,
  });
  const loadedPermit = {
    permit: {
      experimentId: 'cycle004-run004',
      runNamespace: 'cycle004_run004',
      workbenchDataDir,
      syntheticFixtureRoot: bundle.root,
      syntheticFixtureManifestPath: bundle.manifestPath,
      syntheticFixtureManifestSha256: bundle.manifestSha256,
    },
  };
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return { root, templateRoot, bundleRoot, workbenchDataDir, bundle, loadedPermit };
}

test('builds a four-file signed fixture bundle and installs exact app.db bytes', (t) => {
  const fixture = makeFixture(t);
  const env = {};
  const installed = installSignedLabDatabaseTemplate(fixture.loadedPermit, env);

  assert.equal(installed.status, 'INSTALLED_SIGNED_SCHEMA_ONLY_TEMPLATE');
  assert.equal(fs.readdirSync(fixture.workbenchDataDir).join(','), 'app.db');
  assert.equal(env[LAB_DATABASE_TEMPLATE_SHA_ENV], installed.databaseSha256);
  assert.equal(env[LAB_DATABASE_TEMPLATE_SIZE_ENV], String(installed.databaseSize));
  assert.equal(env[LAB_DATABASE_TEMPLATE_IDENTITY_PATH_ENV], installed.identityPath);
  assert.equal(env[LAB_DATABASE_TEMPLATE_IDENTITY_SHA_ENV], installed.identitySha256);
});

test('rejects database, identity, manifest and nonempty-target tampering', (t) => {
  const fixture = makeFixture(t);
  const databasePath = path.join(fixture.bundleRoot, 'database', 'app.db');
  fs.chmodSync(databasePath, 0o644);
  assert.throws(
    () => validateRun004DatabaseFixtureBundle(fixture.bundleRoot),
    /必须冻结为只读/,
  );
  fs.chmodSync(databasePath, 0o444);

  fs.writeFileSync(path.join(fixture.workbenchDataDir, 'old.txt'), 'old');
  assert.throws(
    () => installSignedLabDatabaseTemplate(fixture.loadedPermit, {}),
    /模板安装前工作台目录必须为空/,
  );
});

test('refuses a permit whose fixture digest does not bind the database bundle', (t) => {
  const fixture = makeFixture(t);
  fixture.loadedPermit.permit.syntheticFixtureManifestSha256 = '0'.repeat(64);
  assert.throws(
    () => installSignedLabDatabaseTemplate(fixture.loadedPermit, {}),
    /许可没有绑定当前数据库运行夹具清单/,
  );
});
