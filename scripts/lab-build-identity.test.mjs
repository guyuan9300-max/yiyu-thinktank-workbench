import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import * as identityModule from './lab-build-identity.mjs';
import {
  LAB_BUILD_IDENTITY_FILENAME,
  LabBuildIdentityError,
  buildAndRecordLabBuildIdentity,
  verifyLabBuildIdentity,
} from './lab-build-identity.mjs';

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));

function write(root, relativePath, content) {
  const target = path.join(root, relativePath);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, content, 'utf8');
}

function makeFixture() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-lab-build-identity-'));
  write(root, 'src/main/main.ts', 'export const main = "v1";\n');
  write(root, 'src/main/main.test.mjs', 'throw new Error("tests are not build inputs");\n');
  write(root, 'src/shared/value.ts', 'export const value = 1;\n');
  write(root, 'src/renderer/App.tsx', 'export const App = () => null;\n');
  write(root, 'src/renderer/App.test.mjs', 'throw new Error("renderer test only");\n');
  write(root, 'backend/app/main.py', 'APP_VERSION = "v1"\n');
  write(root, 'backend/app/services/knowledge_v2.py', 'AUTHORITY = "v1"\n');
  write(root, 'cloud_backend/app/main.py', 'CLOUD_VERSION = "v1"\n');
  write(root, 'scripts/run-isolated-lab-electron.mjs', 'export const launcher = true;\n');
  write(root, 'scripts/run-isolated-lab-electron.test.mjs', 'export const launcherTest = true;\n');
  write(root, 'scripts/lab-process-tree.mjs', 'export const processTree = true;\n');
  write(root, 'scripts/lab-termination-evidence.mjs', 'export const termination = true;\n');
  write(root, 'scripts/serve-isolated-lab-renderer.mjs', 'export const rendererServer = true;\n');
  write(root, 'scripts/run-local-electron.mjs', 'export const local = true;\n');
  write(root, 'scripts/lab-build-identity.mjs', 'export const identity = true;\n');
  write(root, 'scripts/lab-database-template.mjs', 'export const databaseTemplate = true;\n');
  write(root, 'scripts/lab-execution-signing-request.mjs', 'export const request = true;\n');
  write(root, 'scripts/run004-runtime-evidence.mjs', 'export const runtimeEvidence = true;\n');
  write(root, 'scripts/run004-restart-evidence.mjs', 'export const restartEvidence = true;\n');
  write(root, 'scripts/run004-readonly-opposition-evidence.mjs', 'export const readonlyOpposition = true;\n');
  write(root, 'scripts/run004-readonly-opposition-evidence.test.mjs', 'export const readonlyOppositionTest = true;\n');
  write(root, 'scripts/run004-mutation-opposition-evidence.mjs', 'export const mutationOpposition = true;\n');
  write(root, 'scripts/run004-mutation-opposition-evidence.test.mjs', 'export const mutationOppositionTest = true;\n');
  write(root, 'scripts/init_v21_lab_schema.py', 'SCHEMA = 1\n');
  write(root, 'backend/scripts/extract_platform_dna_text.py', 'def extract(): return None\n');
  write(root, 'index.html', '<main id="root"></main>\n');
  write(root, 'vite.config.ts', 'export default {};\n');
  write(root, 'tsconfig.json', '{"include":["src/renderer"]}\n');
  write(root, 'tsconfig.node.json', '{"include":["src/main","src/shared"]}\n');
  for (const relativePath of [
    'evidence/tools/cycle004_run004_browser_observer.mjs',
    'evidence/tools/cycle004_run004_browser_observer.test.mjs',
    'evidence/tools/cycle004_run004_browser_observer_contract.zh-CN.md',
    'evidence/tools/cycle004_run004_database_snapshot.py',
    'evidence/tools/cycle004_run004_docqa_fixture.mjs',
    'evidence/tools/cycle004_run004_docqa_fixture.test.mjs',
    'evidence/tools/cycle004_run004_docqa_fixture_contract.json',
    'evidence/tools/cycle004_run004_docqa_stage_adapter.mjs',
    'evidence/tools/cycle004_run004_docqa_stage_adapter.test.mjs',
    'evidence/tools/cycle004_run004_frontend_chain_manifest.json',
    'evidence/tools/cycle004_run004_frontend_driver.mjs',
    'evidence/tools/cycle004_run004_frontend_driver.test.mjs',
    'evidence/tools/cycle004_run004_live_stage_adapter.mjs',
    'evidence/tools/cycle004_run004_live_stage_adapter.test.mjs',
    'evidence/tools/run_cycle004_run004_frontend_driver.mjs',
  ]) {
    write(root, relativePath, `${relativePath}\n`);
  }
  write(root, 'package.json', '{"name":"fixture"}\n');
  write(root, 'package-lock.json', '{"lockfileVersion":3}\n');
  write(root, 'backend/pyproject.toml', '[project]\nname="fixture"\n');
  write(root, 'backend/uv.lock', 'version = 1\n');
  write(root, 'cloud_backend/pyproject.toml', '[project]\nname="cloud-fixture"\n');
  write(root, 'cloud_backend/uv.lock', 'version = 1\n');
  write(root, 'build/main/main.js', 'export const main = "v1";\n');
  write(root, 'build/shared/value.js', 'export const value = 1;\n');
  write(
    root,
    'node_modules/typescript/package.json',
    '{"name":"typescript","version":"0.0.0","type":"module"}\n',
  );
  write(
    root,
    'node_modules/typescript/bin/tsc.js',
    [
      "import fs from 'node:fs';",
      "fs.writeFileSync('build/main/main.js', 'export const main = \\\"compiled\\\";\\n');",
      '',
    ].join('\n'),
  );
  write(
    root,
    'node_modules/vite/package.json',
    '{"name":"vite","version":"0.0.0","type":"module","exports":{"./bin/vite.js":"./bin/vite.js"}}\n',
  );
  write(
    root,
    'node_modules/vite/bin/vite.js',
    [
      "import fs from 'node:fs';",
      "fs.mkdirSync('dist/renderer/assets', { recursive: true });",
      "fs.writeFileSync('dist/renderer/index.html', '<script src=\"./assets/index.js\"></script>\\n');",
      "fs.writeFileSync('dist/renderer/assets/index.js', 'export const renderer = \\\"compiled\\\";\\n');",
      '',
    ].join('\n'),
  );
  return root;
}

function expectIdentityFailure(root, expectedCode) {
  assert.throws(
    () => verifyLabBuildIdentity(root),
    (error) => {
      assert.ok(error instanceof LabBuildIdentityError);
      assert.equal(error.code, expectedCode);
      return true;
    },
  );
}

test('does not expose an unchecked receipt signer', () => {
  assert.equal('recordLabBuildIdentity' in identityModule, false);
});

test('accepts an unchanged source, dependency and compiled build identity', () => {
  const root = makeFixture();
  try {
    const receipt = buildAndRecordLabBuildIdentity(root);
    const receiptMode = fs.statSync(
      path.join(root, 'build', LAB_BUILD_IDENTITY_FILENAME),
    ).mode & 0o777;
    assert.equal(receiptMode, 0o444);
    const verified = verifyLabBuildIdentity(root);
    assert.equal(verified.receiptDigest, receipt.receiptDigest);
    assert.equal(verified.sourceDigest, receipt.source.digest);
    assert.equal(verified.dependencyDigest, receipt.dependencies.digest);
    assert.equal(verified.compiledDigest, receipt.compiled.digest);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('rejects a tampered compiled artifact', () => {
  const root = makeFixture();
  try {
    buildAndRecordLabBuildIdentity(root);
    write(root, 'build/main/main.js', 'export const main = "tampered";\n');
    expectIdentityFailure(root, 'compiled_artifact_drift');
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('rejects a tampered signed renderer artifact', () => {
  const root = makeFixture();
  try {
    buildAndRecordLabBuildIdentity(root);
    write(root, 'dist/renderer/assets/index.js', 'export const renderer = "tampered";\n');
    expectIdentityFailure(root, 'compiled_artifact_drift');
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('rejects an old build after an existing source file changes', () => {
  const root = makeFixture();
  try {
    buildAndRecordLabBuildIdentity(root);
    write(root, 'src/main/main.ts', 'export const main = "v2";\n');
    expectIdentityFailure(root, 'source_drift');
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('rejects run004 evidence-tool drift', () => {
  const root = makeFixture();
  try {
    buildAndRecordLabBuildIdentity(root);
    write(
      root,
      'evidence/tools/cycle004_run004_browser_observer.mjs',
      'export const observer = "tampered";\n',
    );
    expectIdentityFailure(root, 'source_drift');
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('rejects a newly added dirty source file that was not in the frozen build', () => {
  const root = makeFixture();
  try {
    buildAndRecordLabBuildIdentity(root);
    write(root, 'src/main/uncommitted-runtime.ts', 'export const dirty = true;\n');
    expectIdentityFailure(root, 'source_drift');
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('rejects backend, cloud backend and renderer source drift', async (t) => {
  for (const [label, relativePath, nextContent] of [
    ['backend authority', 'backend/app/services/knowledge_v2.py', 'AUTHORITY = "tampered"\n'],
    ['cloud entrypoint', 'cloud_backend/app/main.py', 'CLOUD_VERSION = "tampered"\n'],
    ['renderer runtime', 'src/renderer/App.tsx', 'export const App = () => "tampered";\n'],
  ]) {
    await t.test(label, () => {
      const root = makeFixture();
      try {
        buildAndRecordLabBuildIdentity(root);
        write(root, relativePath, nextContent);
        expectIdentityFailure(root, 'source_drift');
      } finally {
        fs.rmSync(root, { recursive: true, force: true });
      }
    });
  }
});

test('rejects Node or Python dependency input drift', async (t) => {
  await t.test('package-lock drift', () => {
    const root = makeFixture();
    try {
      buildAndRecordLabBuildIdentity(root);
      write(root, 'package-lock.json', '{"lockfileVersion":3,"packages":{"changed":{}}}\n');
      expectIdentityFailure(root, 'dependency_drift');
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  await t.test('uv lock drift', () => {
    const root = makeFixture();
    try {
      buildAndRecordLabBuildIdentity(root);
      write(root, 'backend/uv.lock', 'version = 2\n');
      expectIdentityFailure(root, 'dependency_drift');
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  await t.test('cloud uv lock drift', () => {
    const root = makeFixture();
    try {
      buildAndRecordLabBuildIdentity(root);
      write(root, 'cloud_backend/uv.lock', 'version = 2\n');
      expectIdentityFailure(root, 'dependency_drift');
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });
});

test('rejects missing, internally altered and symlinked identity inputs', async (t) => {
  await t.test('missing receipt', () => {
    const root = makeFixture();
    try {
      expectIdentityFailure(root, 'identity_receipt_missing');
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  await t.test('altered receipt', () => {
    const root = makeFixture();
    try {
      buildAndRecordLabBuildIdentity(root);
      const receiptPath = path.join(root, 'build', LAB_BUILD_IDENTITY_FILENAME);
      const receipt = JSON.parse(fs.readFileSync(receiptPath, 'utf8'));
      receipt.source.digest = '0'.repeat(64);
      fs.chmodSync(receiptPath, 0o600);
      fs.writeFileSync(receiptPath, `${JSON.stringify(receipt)}\n`, 'utf8');
      expectIdentityFailure(root, 'identity_receipt_invalid');
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  await t.test('symlinked receipt', () => {
    const root = makeFixture();
    try {
      buildAndRecordLabBuildIdentity(root);
      const receiptPath = path.join(root, 'build', LAB_BUILD_IDENTITY_FILENAME);
      const externalReceiptPath = path.join(root, 'external-receipt.json');
      fs.renameSync(receiptPath, externalReceiptPath);
      fs.symlinkSync(externalReceiptPath, receiptPath);
      expectIdentityFailure(root, 'identity_receipt_symlink');
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  await t.test('symlinked source', () => {
    const root = makeFixture();
    try {
      fs.symlinkSync(path.join(root, 'src', 'main', 'main.ts'), path.join(root, 'src', 'main', 'linked.ts'));
      assert.throws(
        () => buildAndRecordLabBuildIdentity(root),
        (error) => error instanceof LabBuildIdentityError && error.code === 'identity_input_symlink',
      );
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });
});

test('rejects an identity receipt swapped during startup', () => {
  const root = makeFixture();
  try {
    const first = buildAndRecordLabBuildIdentity(root);
    write(
      root,
      'node_modules/typescript/bin/tsc.js',
      [
        "import fs from 'node:fs';",
        "fs.writeFileSync('build/main/main.js', 'export const main = \\\"rebuilt\\\";\\n');",
        '',
      ].join('\n'),
    );
    buildAndRecordLabBuildIdentity(root);
    assert.throws(
      () => verifyLabBuildIdentity(root, { expectedReceiptDigest: first.receiptDigest }),
      (error) => error instanceof LabBuildIdentityError && error.code === 'identity_changed_during_startup',
    );
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('the isolated runner verifies identity before importing policy and again before spawn', () => {
  const runner = fs.readFileSync(
    path.join(SCRIPT_DIR, 'run-isolated-lab-electron.mjs'),
    'utf8',
  );
  const firstVerification = runner.indexOf('frozenBuildIdentity = verifyLabBuildIdentity(projectRoot)');
  const policyImport = runner.indexOf('const policy = await import');
  const secondVerification = runner.indexOf('expectedReceiptDigest: frozenBuildIdentity.receiptDigest');
  const spawnCall = runner.indexOf('rendererChild = spawnLabProcessTree');
  assert.ok(firstVerification > 0 && firstVerification < policyImport);
  assert.ok(secondVerification > policyImport && secondVerification < spawnCall);
});

test('the isolated runner keeps rejecting identity drift after Electron starts', () => {
  const runner = fs.readFileSync(
    path.join(SCRIPT_DIR, 'run-isolated-lab-electron.mjs'),
    'utf8',
  );
  const spawnCall = runner.indexOf('electronChild = spawnLabProcessTree');
  const monitor = runner.indexOf('setInterval(() =>', spawnCall);
  const pinnedReceipt = runner.indexOf(
    'expectedReceiptDigest: frozenBuildIdentity.receiptDigest',
    monitor,
  );
  const stopChild = runner.indexOf('void stopWholeLab(1', monitor);
  assert.ok(spawnCall > 0 && monitor > spawnCall);
  assert.ok(pinnedReceipt > monitor && stopChild > pinnedReceipt);
});

test('ignores tests and excluded runtime/cache folders outside the deterministic source list', () => {
  const root = makeFixture();
  try {
    buildAndRecordLabBuildIdentity(root);
    write(root, 'src/main/main.test.mjs', 'changed test only\n');
    write(root, 'node_modules/example/index.js', 'changed dependency cache\n');
    write(root, 'dist/runtime/app.js', 'changed packaged runtime\n');
    write(root, 'cache/result.json', '{"changed":true}\n');
    write(root, 'runtime/app.db', 'not a source input\n');
    write(root, 'backend/tests/test_runtime.py', 'assert True\n');
    write(root, 'backend/app/__pycache__/main.cpython-312.pyc', 'cache only\n');
    write(root, 'backend/.venv/lib/python/site-packages/example.py', 'venv only\n');
    write(root, 'cloud_backend/tests/test_cloud.py', 'assert True\n');
    write(root, 'cloud_backend/.venv/lib/python/site-packages/example.py', 'venv only\n');
    assert.doesNotThrow(() => verifyLabBuildIdentity(root));
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('dev:lab has an explicit one-shot identity build and never auto-resigns from the watcher', () => {
  const packageJson = JSON.parse(fs.readFileSync(
    path.join(SCRIPT_DIR, '..', 'package.json'),
    'utf8',
  ));
  assert.equal(
    packageJson.scripts['build:lab-identity'],
    'node scripts/lab-build-identity.mjs build',
  );
  assert.ok(packageJson.scripts['dev:lab'].startsWith('npm run build:lab-identity && '));
  assert.equal(packageJson.scripts['dev:lab'].includes('npm:dev:main'), false);
  assert.equal(packageJson.scripts['dev:lab'].includes('concurrently'), false);
  assert.match(packageJson.scripts['dev:renderer:lab'], /serve-isolated-lab-renderer\.mjs/);
  assert.doesNotMatch(packageJson.scripts['dev:renderer:lab'], /\bvite\b/);
  assert.equal(packageJson.scripts['dev:main'].includes('lab-build-identity'), false);
});

test('isolated lab serves only the signed renderer build and owns both process trees', () => {
  const runner = fs.readFileSync(
    path.join(SCRIPT_DIR, 'run-isolated-lab-electron.mjs'),
    'utf8',
  );
  assert.match(runner, /serve-isolated-lab-renderer\.mjs/);
  assert.match(runner, /dist[',\s]+renderer/);
  assert.match(runner, /rendererChild = spawnLabProcessTree/);
  assert.match(runner, /electronChild = spawnLabProcessTree/);
  assert.doesNotMatch(runner, /vite --host/);
});

test('lab mode rejects renderer-triggered rebuild and install before validating its path', () => {
  const mainSource = fs.readFileSync(
    path.join(SCRIPT_DIR, '..', 'src', 'main', 'main.ts'),
    'utf8',
  );
  const handler = mainSource.indexOf("ipcMain.handle('yiyu-workbench:rebuildAndInstallFromRepo'");
  const labGuard = mainSource.indexOf('requireNoLabExternalSideEffect(', handler);
  const pathValidation = mainSource.indexOf("typeof repoPath !== 'string'", handler);
  assert.ok(handler > 0 && labGuard > handler && labGuard < pathValidation);
});

test('lab mode rejects release registration and every collaboration IPC before external work starts', () => {
  const mainSource = fs.readFileSync(
    path.join(SCRIPT_DIR, '..', 'src', 'main', 'main.ts'),
    'utf8',
  );
  const guardedHandlers = [
    ['setUpdateOrgIdentity', 'setUpdateOrgIdentity({'],
    ['setUpdateOrgCode', 'setUpdateOrgCode(orgCode'],
    ['selectCollabRepo', 'loadInternalCollabGit()'],
    ['getCollabRepoStatus', 'loadInternalCollabGit()'],
    ['previewPushToMain', "requireActiveMaintenanceMode('预览推送修改')"],
    ['pushSafelyToMain', "requireActiveMaintenanceMode('安全推送 main')"],
    ['publishCollabBranch', "requireActiveMaintenanceMode('发布协作分支')"],
    ['previewPullFromMain', "requireActiveMaintenanceMode('预览 main 修改')"],
    ['fastForwardMain', "requireActiveMaintenanceMode('快进接收 main')"],
    ['startCollabPreview', "requireActiveMaintenanceMode('开启协作预览')"],
    ['stopCollabPreview', "requireActiveMaintenanceMode('停止协作预览')"],
  ];

  for (const [handlerName, firstExternalWork] of guardedHandlers) {
    const handler = mainSource.indexOf(`ipcMain.handle('yiyu-workbench:${handlerName}'`);
    const guard = mainSource.indexOf('requireNoLabExternalSideEffect(', handler);
    const externalWork = mainSource.indexOf(firstExternalWork, handler);
    assert.ok(handler > 0, `${handlerName} handler must exist`);
    assert.ok(guard > handler && guard < externalWork, `${handlerName} must fail closed before external work`);
  }
});

test('auto updater has an explicit LAB_MODE fail-closed gate before packaged checks', () => {
  const updaterSource = fs.readFileSync(
    path.join(SCRIPT_DIR, '..', 'src', 'main', 'autoUpdater.ts'),
    'utf8',
  );
  const shouldEnable = updaterSource.indexOf('function shouldEnable(): boolean');
  const labGuard = updaterSource.indexOf("process.env.YIYU_LAB_MODE === '1'", shouldEnable);
  const packagedCheck = updaterSource.indexOf('!app.isPackaged', shouldEnable);
  assert.ok(shouldEnable > 0 && labGuard > shouldEnable && labGuard < packagedCheck);
});

test('lab startup repair never probes collaboration repositories for a reinstall path', () => {
  const mainSource = fs.readFileSync(
    path.join(SCRIPT_DIR, '..', 'src', 'main', 'main.ts'),
    'utf8',
  );
  const startupRepair = mainSource.indexOf("startupGateStatus === 'blocked'");
  const noRepoInLab = mainSource.indexOf('app.isPackaged || LAB_MODE', startupRepair);
  const collabProbe = mainSource.indexOf('loadInternalCollabGit()', startupRepair);
  assert.ok(startupRepair > 0 && noRepoInLab > startupRepair && noRepoInLab < collabProbe);
});

test('fails closed when required identity files or build directories are malformed', async (t) => {
  await t.test('required dependency is missing', () => {
    const root = makeFixture();
    try {
      fs.unlinkSync(path.join(root, 'backend', 'uv.lock'));
      assert.throws(
        () => buildAndRecordLabBuildIdentity(root),
        (error) => error instanceof LabBuildIdentityError && error.code === 'identity_input_missing',
      );
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  await t.test('required file path is a directory', () => {
    const root = makeFixture();
    try {
      fs.unlinkSync(path.join(root, 'package.json'));
      fs.mkdirSync(path.join(root, 'package.json'));
      assert.throws(
        () => buildAndRecordLabBuildIdentity(root),
        (error) => error instanceof LabBuildIdentityError && error.code === 'identity_input_not_file',
      );
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  await t.test('compiled root is missing', () => {
    const root = makeFixture();
    try {
      fs.rmSync(path.join(root, 'build', 'shared'), { recursive: true });
      assert.throws(
        () => buildAndRecordLabBuildIdentity(root),
        (error) => error instanceof LabBuildIdentityError && error.code === 'identity_input_missing',
      );
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });
});

test('new local or cloud Python requirements files invalidate the frozen dependencies', async (t) => {
  for (const relativePath of [
    'backend/requirements-lab.txt',
    'cloud_backend/requirements.deploy.txt',
  ]) {
    await t.test(relativePath, () => {
      const root = makeFixture();
      try {
        const receipt = buildAndRecordLabBuildIdentity(root);
        write(root, relativePath, 'example==1.0\n');
        assert.throws(
          () => verifyLabBuildIdentity(root),
          (error) => error instanceof LabBuildIdentityError && error.code === 'dependency_drift',
        );
        assert.ok(receipt.dependencies.files.every((entry) => entry.path !== relativePath));
      } finally {
        fs.rmSync(root, { recursive: true, force: true });
      }
    });
  }
});

test('controlled build records only after the compiler succeeds with stable inputs', async (t) => {
  await t.test('successful controlled build', () => {
    const root = makeFixture();
    try {
      const receipt = buildAndRecordLabBuildIdentity(root);
      assert.equal(verifyLabBuildIdentity(root).receiptDigest, receipt.receiptDigest);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });

  await t.test('failed compiler never signs a receipt', () => {
    const root = makeFixture();
    try {
      write(
        root,
        'node_modules/typescript/package.json',
        '{"name":"typescript","version":"0.0.0","type":"module"}\n',
      );
      write(root, 'node_modules/typescript/bin/tsc.js', 'process.exitCode = 2;\n');
      assert.throws(
        () => buildAndRecordLabBuildIdentity(root),
        (error) => error instanceof LabBuildIdentityError && error.code === 'main_build_failed',
      );
      assert.equal(fs.existsSync(path.join(root, 'build', LAB_BUILD_IDENTITY_FILENAME)), false);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });
});
