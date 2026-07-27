import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

import {
  Run004RestartEvidenceError,
  executeRun004BackendRestartProbe,
} from './run004-restart-evidence.mjs';

test('重启探针在任何进程信号前要求同一次26阶段账本全PASS', async () => {
  await assert.rejects(
    () => executeRun004BackendRestartProbe({
      loadedPermit: {
        permitSha256: 'a'.repeat(64),
        permit: {
          workbenchDataDir: '/tmp/should-not-be-read',
          evidenceDir: '/tmp/should-not-be-read',
        },
      },
      runtimeEvidence: {},
      ledger: {
        status: 'PASS',
        stages: Array.from({ length: 26 }, (_, index) => ({
          stageId: `DOCQA-LC-S${String(index + 1).padStart(2, '0')}`,
          status: index === 25 ? 'FAIL' : 'PASS',
        })),
      },
      electronWrapperPid: process.pid,
    }),
    (error) => error instanceof Run004RestartEvidenceError
      && error.code === 'LEDGER_NOT_PASS',
  );
});

test('重启探针没有可由调用者注入的任意kill目标或跳过UI/DB复验开关', () => {
  const source = fs.readFileSync(new URL('./run004-restart-evidence.mjs', import.meta.url), 'utf8');
  assert.match(source, /discoverRun004ProcessFacts\(electronWrapperPid, permit\.backendPort\)/);
  assert.match(source, /process\.kill\(oldBackendPid, 'SIGTERM'\)/);
  assert.match(source, /Page\.reload/);
  assert.match(source, /cycle004_run004_database_snapshot\.py/);
  assert.doesNotMatch(source, /YIYU_[A-Z0-9_]*(?:KILL|RESTART_PID|SKIP_RESTART|SKIP_UI)/);
});
