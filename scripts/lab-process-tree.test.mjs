import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  installLabFatalShutdownHandlers,
  labProcessTreeIsAlive,
  parseLabProcessTable,
  snapshotLabProcessTree,
  spawnLabProcessTree,
  terminateLabProcessTree,
  terminateLabProcessTrees,
  waitForLabProcessExit,
  waitForLabProcessSnapshotGone,
  waitForLabProcessTreeGone,
} from './lab-process-tree.mjs';

const delay = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

test('process table parser keeps padded macOS PIDs and long commands', () => {
  assert.deepEqual(parseLabProcessTable([
    '    1     0     1 /sbin/launchd',
    '  247     1   247 node child.js --label long command',
    '14460  1000 14460 /usr/bin/env YIYU_LAB_PROCESS_FENCE=abc node',
  ].join('\n')), [
    { pid: 1, parentPid: 0, processGroupId: 1, command: '/sbin/launchd' },
    { pid: 247, parentPid: 1, processGroupId: 247, command: 'node child.js --label long command' },
    { pid: 14460, parentPid: 1000, processGroupId: 14460, command: '/usr/bin/env YIYU_LAB_PROCESS_FENCE=abc node' },
  ]);
});

async function waitForFile(targetPath, timeoutMs = 3_000) {
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    if (fs.existsSync(targetPath)) return;
    await delay(20);
  }
  throw new Error(`timed out waiting for ${targetPath}`);
}

function processExists(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    if (error?.code === 'ESRCH') return false;
    throw error;
  }
}

test('fatal handlers route every signal and runtime exception through unified shutdown', () => {
  const events = new EventEmitter();
  const calls = [];
  installLabFatalShutdownHandlers((...args) => calls.push(args), events);

  events.emit('SIGHUP');
  events.emit('SIGINT');
  events.emit('SIGQUIT');
  events.emit('SIGTERM');
  events.emit('uncaughtException', new Error('boom'));
  events.emit('unhandledRejection', new Error('rejected'));

  assert.deepEqual(calls.slice(0, 4).map(([exitCode, , signal]) => [exitCode, signal]), [
    [129, 'SIGHUP'],
    [130, 'SIGINT'],
    [131, 'SIGQUIT'],
    [143, 'SIGTERM'],
  ]);
  assert.equal(calls[4][0], 1);
  assert.match(calls[4][1], /boom/);
  assert.equal(calls[5][0], 1);
  assert.match(calls[5][1], /rejected/);
});

test('terminating the lab shuts down renderer and Electron descendants, not only wrappers', async (t) => {
  if (process.platform === 'win32') {
    t.skip('POSIX process-group behavior is covered on macOS/Linux');
    return;
  }
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-lab-process-tree-'));
  const wrapperPath = path.join(root, 'wrapper.mjs');
  fs.writeFileSync(wrapperPath, [
    "import { spawn } from 'node:child_process';",
    "import fs from 'node:fs';",
    "const child = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });",
    "fs.writeFileSync(process.argv[2], String(child.pid));",
    "setInterval(() => {}, 1000);",
    '',
  ].join('\n'));
  const rendererPidFile = path.join(root, 'renderer.pid');
  const electronPidFile = path.join(root, 'electron.pid');
  const renderer = spawnLabProcessTree(process.execPath, [wrapperPath, rendererPidFile], { stdio: 'ignore' });
  const electron = spawnLabProcessTree(process.execPath, [wrapperPath, electronPidFile], { stdio: 'ignore' });
  try {
    await Promise.all([waitForFile(rendererPidFile), waitForFile(electronPidFile)]);
    const descendantPids = [
      Number(fs.readFileSync(rendererPidFile, 'utf8')),
      Number(fs.readFileSync(electronPidFile, 'utf8')),
    ];
    assert.ok(descendantPids.every(processExists));
    const rendererSnapshot = snapshotLabProcessTree(renderer);
    const electronSnapshot = snapshotLabProcessTree(electron);
    assert.ok(rendererSnapshot.observedPids.includes(descendantPids[0]));
    assert.ok(electronSnapshot.observedPids.includes(descendantPids[1]));
    assert.equal(labProcessTreeIsAlive(renderer), true);
    assert.equal(labProcessTreeIsAlive(electron), true);

    terminateLabProcessTrees([renderer, electron]);
    await Promise.all([waitForLabProcessExit(renderer), waitForLabProcessExit(electron)]);
    await Promise.all([waitForLabProcessTreeGone(renderer), waitForLabProcessTreeGone(electron)]);
    await Promise.all([
      waitForLabProcessSnapshotGone(rendererSnapshot),
      waitForLabProcessSnapshotGone(electronSnapshot),
    ]);
    assert.deepEqual(descendantPids.map(processExists), [false, false]);
    assert.equal(labProcessTreeIsAlive(renderer), false);
    assert.equal(labProcessTreeIsAlive(electron), false);
  } finally {
    terminateLabProcessTrees([renderer, electron], 'SIGKILL');
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('terminating an exited wrapper still kills a surviving descendant in its process group', async (t) => {
  if (process.platform === 'win32') {
    t.skip('The real detached process-group behavior is POSIX-specific');
    return;
  }
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-lab-orphan-tree-'));
  const wrapperPath = path.join(root, 'exiting-wrapper.mjs');
  const descendantPidFile = path.join(root, 'descendant.pid');
  fs.writeFileSync(wrapperPath, [
    "import { spawn } from 'node:child_process';",
    "import fs from 'node:fs';",
    "const child = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });",
    'child.unref();',
    "fs.writeFileSync(process.argv[2], String(child.pid));",
    'process.exit(0);',
    '',
  ].join('\n'));
  const wrapper = spawnLabProcessTree(
    process.execPath,
    [wrapperPath, descendantPidFile],
    { stdio: 'ignore' },
  );
  try {
    await waitForFile(descendantPidFile);
    const descendantPid = Number(fs.readFileSync(descendantPidFile, 'utf8'));
    await waitForLabProcessExit(wrapper);
    assert.equal(wrapper.exitCode, 0);
    assert.equal(processExists(descendantPid), true);

    assert.equal(terminateLabProcessTree(wrapper, 'SIGKILL'), true);
    await waitForLabProcessTreeGone(wrapper);
    assert.equal(processExists(descendantPid), false);
  } finally {
    try {
      process.kill(-wrapper.pid, 'SIGKILL');
    } catch (error) {
      if (error?.code !== 'ESRCH') throw error;
    }
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('continuous fence tracking catches a descendant that escapes into a new process group', async (t) => {
  if (process.platform === 'win32') {
    t.skip('POSIX detached process-group escape is covered on macOS/Linux');
    return;
  }
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-lab-escaped-tree-'));
  const wrapperPath = path.join(root, 'escaped-wrapper.mjs');
  const escapedPidFile = path.join(root, 'escaped.pid');
  fs.writeFileSync(wrapperPath, [
    "import { spawn } from 'node:child_process';",
    "import fs from 'node:fs';",
    "const escaped = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { detached: true, stdio: 'ignore' });",
    'escaped.unref();',
    "fs.writeFileSync(process.argv[2], String(escaped.pid));",
    'process.exit(0);',
    '',
  ].join('\n'));
  const wrapper = spawnLabProcessTree(process.execPath, [wrapperPath, escapedPidFile], { stdio: 'ignore' });
  try {
    await waitForFile(escapedPidFile);
    const escapedPid = Number(fs.readFileSync(escapedPidFile, 'utf8'));
    await waitForLabProcessExit(wrapper);
    assert.notEqual(escapedPid, wrapper.pid);
    assert.equal(processExists(escapedPid), true);
    await delay(150);
    const snapshot = snapshotLabProcessTree(wrapper);
    assert.ok(snapshot.observedPids.includes(escapedPid));
    assert.ok(snapshot.observedProcessGroups.includes(escapedPid));

    assert.equal(terminateLabProcessTree(wrapper, 'SIGKILL'), true);
    await waitForLabProcessTreeGone(wrapper);
    await waitForLabProcessSnapshotGone(snapshot);
    assert.equal(processExists(escapedPid), false);
  } finally {
    terminateLabProcessTree(wrapper, 'SIGKILL');
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('Windows cleanup retains an orphan-descendant fallback after taskkill loses the wrapper', () => {
  const source = fs.readFileSync(new URL('./lab-process-tree.mjs', import.meta.url), 'utf8');
  const terminateStart = source.indexOf('export function terminateLabProcessTree');
  const platformBranch = source.indexOf("process.platform === 'win32'", terminateStart);
  const prematureExitGuard = source.indexOf('child.exitCode !== null', terminateStart);
  const cimFallback = source.indexOf('terminateOrphanedWindowsDescendants(child.pid)', platformBranch);
  assert.ok(platformBranch > terminateStart);
  assert.ok(cimFallback > platformBranch);
  assert.ok(prematureExitGuard > cimFallback, 'wrapper exit must not bypass Windows descendant cleanup');
});
