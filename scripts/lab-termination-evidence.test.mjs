import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  assertCleanLabStartupState,
  createLabTerminationReceipt,
  LAB_TERMINATION_RECEIPT_FILE,
  readVerifiedLabAuthorityBinding,
  readVerifiedLabAuthorityBindingPair,
  waitForLabPortsReleased,
  writeImmutableLabTerminationReceipt,
} from './lab-termination-evidence.mjs';

const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');

test('three distinct ports must be stably unavailable before release is accepted', async () => {
  const attempts = new Map();
  await waitForLabPortsReleased(
    [
      { role: 'renderer', port: 41001 },
      { role: 'backend', port: 41002 },
      { role: 'cdp', port: 41003 },
    ],
    {
      timeoutMs: 500,
      stableObservations: 3,
      probe: async (port) => {
        const attempt = (attempts.get(port) || 0) + 1;
        attempts.set(port, attempt);
        return attempt === 1;
      },
    },
  );
  assert.deepEqual([...attempts.values()], [4, 4, 4]);
  await assert.rejects(
    waitForLabPortsReleased(
      [
        { role: 'renderer', port: 41001 },
        { role: 'backend', port: 41002 },
        { role: 'cdp', port: 41003 },
      ],
      { timeoutMs: 50, probe: async (port) => port === 41002 },
    ),
    /backend:41002/,
  );
});

test('CDP is an active runtime port and must always be probed', async () => {
  const probed = [];
  await waitForLabPortsReleased(
    [
      { role: 'renderer', port: 41001, supervision: 'port_release' },
      { role: 'backend', port: 41002, supervision: 'port_release' },
      { role: 'cdp', port: 41003, supervision: 'port_release' },
    ],
    {
      timeoutMs: 500,
      stableObservations: 1,
      probe: async (port) => {
        probed.push(port);
        return false;
      },
    },
  );
  assert.deepEqual(probed.sort(), [41001, 41002, 41003]);
});

test('startup fails closed on any occupied port or stale lease, binding, or receipt', async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-lab-start-clean-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const workbench = path.join(root, 'workbench');
  const cloud = path.join(root, 'cloud');
  const evidence = path.join(root, 'evidence');
  for (const target of [workbench, cloud, evidence]) fs.mkdirSync(target);
  const input = {
    ports: [
      { role: 'renderer', port: 41011 },
      { role: 'backend', port: 41012 },
      { role: 'cdp', port: 41013 },
    ],
    workbenchDataDir: workbench,
    cloudDataDir: cloud,
    evidenceDir: evidence,
  };
  await assertCleanLabStartupState({ ...input, probe: async () => false });
  await assert.rejects(
    assertCleanLabStartupState({ ...input, probe: async (port) => port === 41013 }),
    /cdp:41013/,
  );
  fs.writeFileSync(path.join(evidence, 'supervisor-lease.json'), '{}\n');
  await assert.rejects(
    assertCleanLabStartupState({ ...input, probe: async () => false }),
    /旧监督租约/,
  );
  fs.unlinkSync(path.join(evidence, 'supervisor-lease.json'));
  fs.writeFileSync(path.join(workbench, '.yiyu-lab-authority-binding.json'), '{}\n');
  await assert.rejects(
    assertCleanLabStartupState({ ...input, probe: async () => false }),
    /旧工作台权威绑定/,
  );
  fs.unlinkSync(path.join(workbench, '.yiyu-lab-authority-binding.json'));
  fs.writeFileSync(path.join(evidence, LAB_TERMINATION_RECEIPT_FILE), '{}\n');
  await assert.rejects(
    assertCleanLabStartupState({ ...input, probe: async () => false }),
    /旧停机回执/,
  );
});

test('authority binding is read-only and hash-bound', (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-lab-binding-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const target = path.join(root, 'binding.json');
  const raw = `${JSON.stringify({
    schemaVersion: 1,
    kind: 'yiyu.lifecycle-lab-authority-binding.v1',
    runtimeRunId: 'run_test_001',
  })}\n`;
  fs.writeFileSync(target, raw, { mode: 0o444 });
  fs.chmodSync(target, 0o444);
  assert.equal(readVerifiedLabAuthorityBinding(target, sha256(raw)).payload.runtimeRunId, 'run_test_001');
  assert.throws(() => readVerifiedLabAuthorityBinding(target, '0'.repeat(64)), /漂移/);
  const cloud = path.join(root, 'cloud-binding.json');
  fs.writeFileSync(cloud, raw, { mode: 0o444 });
  fs.chmodSync(cloud, 0o444);
  assert.equal(
    readVerifiedLabAuthorityBindingPair(target, cloud, { runtimeRunId: 'run_test_001' }).bindingSha256,
    sha256(raw),
  );
  assert.throws(
    () => readVerifiedLabAuthorityBindingPair(target, cloud, { runtimeRunId: 'other' }),
    /runtimeRunId.*不一致/,
  );
});

test('missing proof produces DIRTY NO-GO and immutable receipt cannot be replaced', (t) => {
  const evidenceDir = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-lab-termination-'));
  t.after(() => fs.rmSync(evidenceDir, { recursive: true, force: true }));
  const receipt = createLabTerminationReceipt({
    experimentId: 'exp',
    runNamespace: 'run',
    requestedExitCode: 0,
    leaseStopped: true,
    processTrees: [
      { role: 'renderer', rootPid: 1, observedPids: [1], wrapperExited: true, treeGone: true, snapshotGone: true },
      { role: 'electron', rootPid: 2, observedPids: [2], wrapperExited: true, treeGone: false, snapshotGone: true },
      { role: 'driver', rootPid: 3, observedPids: [3], wrapperExited: true, treeGone: true, snapshotGone: true },
    ],
    ports: [
      { role: 'renderer', port: 41001, released: true },
      { role: 'backend', port: 41002, released: true },
      { role: 'cdp', port: 41003, released: true },
    ],
  });
  assert.equal(receipt.shutdownStatus, 'DIRTY');
  assert.equal(receipt.runVerdict, 'NO-GO');
  assert.equal(receipt.effectiveExitCode, 1);
  const written = writeImmutableLabTerminationReceipt(evidenceDir, receipt);
  assert.equal(fs.statSync(written.receiptPath).mode & 0o222, 0);
  assert.equal(fs.statSync(written.fingerprintPath).mode & 0o222, 0);
  assert.throws(() => writeImmutableLabTerminationReceipt(evidenceDir, receipt), /EEXIST/);
});

test('complete shutdown proof is CLEAN but never claims overall architecture GO', () => {
  const binding = {
    bindingPath: '/tmp/binding.json',
    bindingSha256: '1'.repeat(64),
    payload: { runtimeRunId: 'run_test_002' },
  };
  const receipt = createLabTerminationReceipt({
    binding,
    requestedExitCode: 0,
    leaseStopped: true,
    processTrees: [
      { role: 'renderer', rootPid: 1, observedPids: [1], wrapperExited: true, treeGone: true, snapshotGone: true },
      { role: 'electron', rootPid: 2, observedPids: [2, 3], wrapperExited: true, treeGone: true, snapshotGone: true },
      { role: 'driver', rootPid: 4, observedPids: [4], wrapperExited: true, treeGone: true, snapshotGone: true },
    ],
    ports: [
      { role: 'renderer', port: 41001, released: true },
      { role: 'backend', port: 41002, released: true },
      { role: 'cdp', port: 41003, released: true },
    ],
    cloudBackendDisabledByContract: true,
    issues: [],
  });
  assert.equal(receipt.shutdownStatus, 'CLEAN');
  assert.equal(receipt.cloudBackendStatus, 'disabled_by_contract');
  assert.equal(receipt.runVerdict, 'TERMINATION-EVIDENCE-ONLY');
  assert.equal(receipt.effectiveExitCode, 0);
});

test('forced termination can prove absence but is always DIRTY NO-GO', () => {
  const receipt = createLabTerminationReceipt({
    binding: {
      bindingPath: '/tmp/binding.json',
      bindingSha256: '1'.repeat(64),
      payload: { runtimeRunId: 'run_forced' },
    },
    requestedExitCode: 0,
    leaseStopped: true,
    forcedTerminationUsed: true,
    processTrees: [
      { role: 'renderer', rootPid: 1, observedPids: [1], wrapperExited: true, treeGone: true, snapshotGone: true },
      { role: 'electron', rootPid: 2, observedPids: [2], wrapperExited: true, treeGone: true, snapshotGone: true },
      { role: 'driver', rootPid: 3, observedPids: [3], wrapperExited: true, treeGone: true, snapshotGone: true },
    ],
    ports: [
      { role: 'renderer', port: 41001, released: true },
      { role: 'backend', port: 41002, released: true },
      { role: 'cdp', port: 41003, released: true },
    ],
    cloudBackendDisabledByContract: true,
  });
  assert.equal(receipt.forcedTerminationUsed, true);
  assert.equal(receipt.shutdownStatus, 'DIRTY');
  assert.equal(receipt.runVerdict, 'NO-GO');
  assert.equal(receipt.effectiveExitCode, 1);
});

test('runner requires tree, three-port and immutable-receipt evidence before exit', () => {
  const source = fs.readFileSync(new URL('./run-isolated-lab-electron.mjs', import.meta.url), 'utf8');
  assert.match(source, /waitForLabProcessTreeGone/);
  assert.match(source, /waitForLabPortsReleased/);
  assert.match(source, /readVerifiedLabAuthorityBindingPair/);
  assert.match(source, /writeImmutableLabTerminationReceipt/);
  assert.match(source, /receipt\.effectiveExitCode/);
  const leaseStart = source.indexOf('startLabSupervisorLease');
  assert.ok(leaseStart >= 0);
  assert.equal(source.slice(leaseStart).includes('fail('), false, '租约建立后不得绕过统一清洁停机');
  const firstSpawn = source.indexOf('rendererChild = spawnLabProcessTree');
  const fatalHandlerRegistration = source.indexOf('installLabFatalShutdownHandlers(requestUnifiedShutdown, process)');
  assert.ok(fatalHandlerRegistration >= 0 && fatalHandlerRegistration < firstSpawn, 'fatal handlers must be registered before spawn');
  assert.match(source, /assertCleanLabStartupState/);
});
