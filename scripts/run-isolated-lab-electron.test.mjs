import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const source = fs.readFileSync(
  path.join(projectRoot, 'scripts', 'run-isolated-lab-electron.mjs'),
  'utf8',
);

test('run004 launcher disables multipass before any Electron process is spawned', () => {
  const assignment = source.indexOf("process.env.YIYU_WORKSPACE_MULTIPASS_ENABLED = '0'");
  const electronSpawn = source.indexOf('electronChild = spawnLabProcessTree');
  assert.ok(assignment >= 0, 'launcher must freeze deterministic single-pass mode');
  assert.ok(electronSpawn > assignment, 'multipass must be disabled before Electron inherits env');
  assert.equal(
    /YIYU_WORKSPACE_MULTIPASS_ENABLED\s*=\s*['"]1['"]/.test(source),
    false,
    'launcher must not re-enable multipass',
  );
});

test('run004 launcher cannot report success before both live opposition chains', () => {
  const restart = source.indexOf('executeRun004BackendRestartProbe({');
  const readonly = source.indexOf('executeRun004ReadonlyOppositionProbe({');
  const mutation = source.indexOf('executeRun004MutationOppositionProbe({');
  const successMessage = source.indexOf(
    'run004 S01—S26、后端真实重启、只读与生命周期反对验证已完成',
  );
  assert.ok(restart >= 0);
  assert.ok(readonly > restart);
  assert.ok(mutation > readonly);
  assert.ok(successMessage > mutation);
  assert.match(source, /readonlyEvidence:\s*readonlyOppositionEvidence/);
});
