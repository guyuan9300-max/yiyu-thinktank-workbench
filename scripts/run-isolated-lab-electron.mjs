#!/usr/bin/env node

import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

import {
  LAB_BUILD_IDENTITY_FILENAME,
  verifyLabBuildIdentity,
} from './lab-build-identity.mjs';
import {
  installLabFatalShutdownHandlers,
  labProcessTreeIsAlive,
  snapshotLabProcessTree,
  spawnLabProcessTree,
  terminateLabProcessTrees,
  waitForLabProcessExit,
  waitForLabProcessSnapshotGone,
  waitForLabProcessTreeGone,
} from './lab-process-tree.mjs';
import {
  assertCleanLabStartupState,
  createLabTerminationReceipt,
  readVerifiedLabAuthorityBindingPair,
  waitForLabPortsReleased,
  writeImmutableLabTerminationReceipt,
} from './lab-termination-evidence.mjs';
import { installSignedLabDatabaseTemplate } from './lab-database-template.mjs';
import { waitForRun004RuntimeEvidence } from './run004-runtime-evidence.mjs';
import { executeRun004BackendRestartProbe } from './run004-restart-evidence.mjs';
import { executeRun004ReadonlyOppositionProbe } from './run004-readonly-opposition-evidence.mjs';
import { executeRun004MutationOppositionProbe } from './run004-mutation-opposition-evidence.mjs';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const projectRoot = path.resolve(scriptDir, '..');
const builtMainPath = path.join(projectRoot, 'build', 'main', 'main.js');
const builtPolicyPath = path.join(projectRoot, 'build', 'main', 'runtimePortPolicy.js');
const builtAuthorityPath = path.join(projectRoot, 'build', 'main', 'labExecutionAuthority.js');
const builtIdentityPath = path.join(projectRoot, 'build', LAB_BUILD_IDENTITY_FILENAME);
const signedRendererPath = path.join(projectRoot, 'dist', 'renderer');
const rendererServerPath = path.join(scriptDir, 'serve-isolated-lab-renderer.mjs');
const run004DriverPath = path.join(
  projectRoot,
  'evidence',
  'tools',
  'run_cycle004_run004_frontend_driver.mjs',
);
const rawAppArgs = process.argv.slice(2);

// Register every fatal-path handler before this launcher can create a child.
// Before the unified cleanup delegate exists, no child exists and a direct
// non-zero exit is safe. After it exists, every path must produce cleanup
// evidence (or its absence remains an explicit NO-GO after SIGKILL/power loss).
let unifiedShutdownDelegate = null;
function requestUnifiedShutdown(exitCode, reason, signal = 'SIGTERM') {
  if (unifiedShutdownDelegate) {
    void unifiedShutdownDelegate(exitCode, reason, signal);
    return;
  }
  console.error(`[isolated-lab] ${reason}`);
  process.exit(exitCode === 0 ? 1 : exitCode);
}
installLabFatalShutdownHandlers(requestUnifiedShutdown, process);

function fail(message) {
  console.error(`[isolated-lab] ${message}`);
  process.exit(1);
}

function explicitRendererPort() {
  const raw = String(process.env.YIYU_RENDERER_PORT || '').trim();
  const port = Number(raw);
  if (!/^\d+$/.test(raw) || !Number.isInteger(port) || port < 1024 || port > 65535) {
    fail('必须显式设置有效的 YIYU_RENDERER_PORT');
  }
  if (new Set([4173, 4174, 47829, 47830, 47831, 47832]).has(port)) {
    fail(`YIYU_RENDERER_PORT=${port} 属于共享 DEV 禁用端口`);
  }
  return port;
}

async function waitFor(predicate, label, timeoutMs = 60_000) {
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    if (await predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  throw new Error(`等待 ${label} 超时`);
}

function canConnect(port) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host: '127.0.0.1', port });
    const finish = (value) => {
      socket.destroy();
      resolve(value);
    };
    socket.setTimeout(400);
    socket.once('connect', () => finish(true));
    socket.once('timeout', () => finish(false));
    socket.once('error', () => finish(false));
  });
}

const rendererPort = explicitRendererPort();
process.env.YIYU_LAB_MODE = '1';
process.env.VITE_DEV_SERVER_URL = `http://127.0.0.1:${rendererPort}`;

try {
  await waitFor(
    () => fs.existsSync(builtMainPath)
      && fs.existsSync(builtPolicyPath)
      && fs.existsSync(builtAuthorityPath)
      && fs.existsSync(builtIdentityPath),
    '带身份回执的主进程构建产物',
  );
} catch (error) {
  fail(error instanceof Error ? error.message : String(error));
}

let frozenBuildIdentity;
try {
  frozenBuildIdentity = verifyLabBuildIdentity(projectRoot);
} catch (error) {
  fail(error instanceof Error ? error.message : String(error));
}

const policy = await import(`${pathToFileURL(builtPolicyPath).href}?v=${Date.now()}`);
const authority = await import(`${pathToFileURL(builtAuthorityPath).href}?v=${Date.now()}`);
if (
  typeof policy.validateLifecycleLabRuntime !== 'function'
  || typeof policy.parseLifecycleLabRunnerArguments !== 'function'
) {
  fail('主进程构建仍是旧版本，缺少隔离实验室保护；请等待 dev:main 完成编译后重试');
}
let appArgs;
try {
  const parsedRunnerArguments = policy.parseLifecycleLabRunnerArguments(
    rawAppArgs,
    process.env.YIYU_LAB_RESUME,
  );
  appArgs = parsedRunnerArguments.appArgs;
  if (parsedRunnerArguments.resumeEnvValue) {
    process.env.YIYU_LAB_RESUME = parsedRunnerArguments.resumeEnvValue;
  }
} catch (error) {
  fail(error instanceof Error ? error.message : String(error));
}
if (!String(process.env.YIYU_SECRET_STORE_NAMESPACE || '').trim()) {
  process.env.YIYU_SECRET_STORE_NAMESPACE = policy.expectedLifecycleLabSecretNamespace(
    String(process.env.YIYU_WORKBENCH_DATA_DIR || ''),
    String(process.env.YIYU_CLOUD_DATA_DIR || ''),
  );
}
const appDataRoot = process.platform === 'darwin'
  ? path.join(os.homedir(), 'Library', 'Application Support')
  : process.env.APPDATA || path.join(os.homedir(), '.config');
policy.validateLifecycleLabRuntime({
  env: process.env,
  forbiddenDataRoots: [
    projectRoot,
    path.join(appDataRoot, 'YiyuThinkTankWorkbench2'),
    path.join(appDataRoot, 'YiyuThinkTankWorkbench2_V21Lab'),
    path.join(appDataRoot, 'YiyuThinkTankWorkbench2_CollabPreview'),
    path.join(appDataRoot, 'YiyuThinkTankCloud'),
  ],
});

try {
  verifyLabBuildIdentity(projectRoot, {
    expectedReceiptDigest: frozenBuildIdentity.receiptDigest,
  });
} catch (error) {
  fail(error instanceof Error ? error.message : String(error));
}
if (!fs.existsSync(path.join(signedRendererPath, 'index.html'))) {
  fail('缺少已签名的前台成品 dist/renderer/index.html');
}
process.env.YIYU_LAB_BUILD_RECEIPT_DIGEST = frozenBuildIdentity.receiptDigest;
let loadedExecutionPermit;
let supervisorLease;
try {
  loadedExecutionPermit = authority.loadLabExecutionPermit(
    process.env,
    frozenBuildIdentity.receiptDigest,
  );
} catch (error) {
  fail(error instanceof Error ? error.message : String(error));
}
try {
  await assertCleanLabStartupState({
    ports: [
      { role: 'renderer', port: loadedExecutionPermit.permit.rendererPort },
      { role: 'backend', port: loadedExecutionPermit.permit.backendPort },
      { role: 'cloud', port: loadedExecutionPermit.permit.cloudBackendPort },
    ],
    workbenchDataDir: loadedExecutionPermit.permit.workbenchDataDir,
    cloudDataDir: loadedExecutionPermit.permit.cloudDataDir,
    evidenceDir: loadedExecutionPermit.permit.evidenceDir,
    bindingFilename: authority.LAB_RUNTIME_BINDING_FILE || '.yiyu-lab-authority-binding.json',
  });
} catch (error) {
  fail(`启动前脏状态核验失败：${error instanceof Error ? error.message : String(error)}`);
}
let installedDatabaseTemplate;
try {
  installedDatabaseTemplate = installSignedLabDatabaseTemplate(
    loadedExecutionPermit,
    process.env,
  );
  console.log(
    `[isolated-lab] 获签 Schema-only 数据库模板已安装 databaseSha256=${installedDatabaseTemplate.databaseSha256} identitySha256=${installedDatabaseTemplate.identitySha256}`,
  );
} catch (error) {
  fail(`冻结数据库模板安装失败：${error instanceof Error ? error.message : String(error)}`);
}
// A verified T1 permit freezes externalModelsEnabled and remoteWritesEnabled
// to false.  Scrub every inherited cloud target before Electron starts so the
// renderer cannot silently reconnect to an old/shared collaboration backend.
for (const key of [
  'YIYU_CLOUD_API_URL',
  'YIYU_REMOTE_CLOUD_API_URL',
  'YIYU_PACKAGED_REMOTE_CLOUD_API_URL',
]) delete process.env[key];
process.env.YIYU_LAB_CLOUD_BACKEND_MODE = 'disabled_by_contract';
// run004 is the deterministic-first, single-working-document chain.  Force
// its three QA calls through the lab manifest/request-seal gateway instead of
// allowing the optional multipass path to create additional model attempts.
process.env.YIYU_WORKSPACE_MULTIPASS_ENABLED = '0';
let stoppedForIdentityDrift = false;
let shuttingDown = false;
let identityMonitor;
let rendererChild;
let electronChild;
let driverChild;

const invalidateSupervisorLease = () => {
  if (!supervisorLease) return false;
  supervisorLease.stop();
  fs.writeFileSync(supervisorLease.leasePath, `${JSON.stringify({
    schemaVersion: 1,
    token: supervisorLease.token,
    updatedAtMs: 0,
    supervisorPid: process.pid,
  })}\n`, { encoding: 'utf8', mode: 0o600 });
  try {
    authority.assertLabSupervisorLease(process.env);
    return false;
  } catch {
    return true;
  }
};

const stopWholeLab = async (exitCode, reason, signal = 'SIGTERM') => {
  if (shuttingDown) return;
  shuttingDown = true;
  const shutdownStartedAt = new Date().toISOString();
  const issues = [];
  let leaseStopped = false;
  let binding = null;
  if (identityMonitor) clearInterval(identityMonitor);
  if (reason) console.error(`[isolated-lab] ${reason}`);
  try {
    leaseStopped = invalidateSupervisorLease();
  } catch (error) {
    issues.push(`监督租约无法立即失效：${error instanceof Error ? error.message : String(error)}`);
  }
  try {
    const bindingFile = authority.LAB_RUNTIME_BINDING_FILE || '.yiyu-lab-authority-binding.json';
    binding = readVerifiedLabAuthorityBindingPair(
      path.join(loadedExecutionPermit.permit.workbenchDataDir, bindingFile),
      path.join(loadedExecutionPermit.permit.cloudDataDir, bindingFile),
      {
        experimentId: loadedExecutionPermit.permit.experimentId,
        runNamespace: loadedExecutionPermit.permit.runNamespace,
        authorizationPermitSha256: loadedExecutionPermit.permitSha256,
        buildReceiptDigest: frozenBuildIdentity.receiptDigest,
        workbenchDataDir: loadedExecutionPermit.permit.workbenchDataDir,
        cloudDataDir: loadedExecutionPermit.permit.cloudDataDir,
        evidenceDir: loadedExecutionPermit.permit.evidenceDir,
        rendererPort: loadedExecutionPermit.permit.rendererPort,
        backendPort: loadedExecutionPermit.permit.backendPort,
        cloudBackendPort: loadedExecutionPermit.permit.cloudBackendPort,
      },
    );
  } catch (error) {
    issues.push(`实验权威绑定无法核验：${error instanceof Error ? error.message : String(error)}`);
  }

  const children = [rendererChild, electronChild, driverChild].filter(Boolean);
  const snapshots = new Map();
  for (const child of children) {
    try {
      snapshots.set(child, snapshotLabProcessTree(child));
    } catch (error) {
      issues.push(`停机前进程树快照失败：${error instanceof Error ? error.message : String(error)}`);
    }
  }
  try {
    terminateLabProcessTrees(children, signal);
  } catch (error) {
    issues.push(`发送 ${signal} 失败：${error instanceof Error ? error.message : String(error)}`);
  }
  let wrapperResults = await Promise.allSettled(children.map((child) => waitForLabProcessExit(child)));
  let treeResults = await Promise.allSettled(children.map((child) => waitForLabProcessTreeGone(child)));
  for (const child of children) {
    try { snapshots.set(child, snapshotLabProcessTree(child)); } catch { /* recorded below */ }
  }
  let snapshotResults = await Promise.allSettled(children.map((child) => {
    const snapshot = snapshots.get(child);
    return snapshot
      ? waitForLabProcessSnapshotGone(snapshot)
      : Promise.reject(new Error(`进程树 ${child.pid} 缺少停机前快照`));
  }));
  const forcedTerminationUsed = [...wrapperResults, ...treeResults, ...snapshotResults]
    .some((result) => result.status === 'rejected');
  if (forcedTerminationUsed) {
    // A hard kill can remove processes but cannot prove graceful cleanup or a
    // durable application receipt. Preserve that uncertainty as NO-GO even if
    // the final absence checks succeed.
    issues.push('使用 SIGKILL 强制清理；本轮不得判为清洁停机或运行通过');
    try {
      terminateLabProcessTrees(children, 'SIGKILL');
    } catch (error) {
      issues.push(`强制结束进程树失败：${error instanceof Error ? error.message : String(error)}`);
    }
    wrapperResults = await Promise.allSettled(children.map((child) => waitForLabProcessExit(child)));
    treeResults = await Promise.allSettled(children.map((child) => waitForLabProcessTreeGone(child)));
    for (const child of children) {
      try { snapshots.set(child, snapshotLabProcessTree(child)); } catch { /* recorded below */ }
    }
    snapshotResults = await Promise.allSettled(children.map((child) => {
      const snapshot = snapshots.get(child);
      return snapshot
        ? waitForLabProcessSnapshotGone(snapshot)
        : Promise.reject(new Error(`进程树 ${child.pid} 缺少强制停机快照`));
    }));
  }
  const ports = [
    { role: 'renderer', port: loadedExecutionPermit.permit.rendererPort, supervision: 'port_release', released: false },
    { role: 'backend', port: loadedExecutionPermit.permit.backendPort, supervision: 'port_release', released: false },
    { role: 'cdp', port: loadedExecutionPermit.permit.cloudBackendPort, supervision: 'port_release', released: false },
  ];
  try {
    await waitForLabPortsReleased(ports);
    for (const port of ports) {
      if (port.supervision === 'port_release') port.released = true;
    }
  } catch (error) {
    issues.push(error instanceof Error ? error.message : String(error));
  }
  const processTrees = [
    { role: 'renderer', child: rendererChild, resultIndex: rendererChild ? children.indexOf(rendererChild) : -1 },
    { role: 'electron', child: electronChild, resultIndex: electronChild ? children.indexOf(electronChild) : -1 },
    { role: 'driver', child: driverChild, resultIndex: driverChild ? children.indexOf(driverChild) : -1 },
  ].map(({ role, child, resultIndex }) => {
    const wrapperExited = Boolean(child) && (child.exitCode !== null || child.signalCode !== null);
    let treeGone = false;
    try {
      treeGone = Boolean(child)
        && resultIndex >= 0
        && treeResults[resultIndex]?.status === 'fulfilled'
        && !labProcessTreeIsAlive(child);
    } catch (error) {
      issues.push(`${role} 进程树终态核验失败：${error instanceof Error ? error.message : String(error)}`);
    }
    if (!wrapperExited) issues.push(`${role} 外层进程退出无法证明`);
    if (!treeGone) issues.push(`${role} 完整进程树退出无法证明`);
    const snapshotGone = Boolean(child)
      && resultIndex >= 0
      && snapshotResults[resultIndex]?.status === 'fulfilled';
    if (!snapshotGone) issues.push(`${role} 已观察子进程退出无法证明`);
    return {
      role,
      rootPid: child?.pid,
      observedPids: child ? snapshots.get(child)?.observedPids : [],
      observedProcessGroups: child ? snapshots.get(child)?.observedProcessGroups : [],
      wrapperExited,
      treeGone,
      snapshotGone,
    };
  });
  for (const result of wrapperResults) {
    if (result.status === 'rejected') issues.push(`外层进程退出等待失败：${result.reason?.message || result.reason}`);
  }
  for (const result of treeResults) {
    if (result.status === 'rejected') issues.push(`进程树退出等待失败：${result.reason?.message || result.reason}`);
  }
  for (const result of snapshotResults) {
    if (result.status === 'rejected') issues.push(`已观察子进程退出等待失败：${result.reason?.message || result.reason}`);
  }

  const receipt = createLabTerminationReceipt({
    experimentId: loadedExecutionPermit.permit.experimentId,
    runNamespace: loadedExecutionPermit.permit.runNamespace,
    authorizationPermitSha256: loadedExecutionPermit.permitSha256,
    programManifestSha256: loadedExecutionPermit.permit.programManifestSha256,
    candidateGoReceiptSha256: loadedExecutionPermit.permit.candidateGoReceiptSha256,
    userAuthorizationReceiptSha256: loadedExecutionPermit.permit.userAuthorizationReceiptSha256,
    riskPolicySha256: loadedExecutionPermit.permit.riskPolicySha256,
    buildReceiptDigest: frozenBuildIdentity.receiptDigest,
    binding,
    leaseStopped,
    supervisorLeasePath: supervisorLease?.leasePath,
    requestedExitCode: exitCode,
    requestedSignal: signal,
    reason,
    processTrees,
    ports,
    issues,
    forcedTerminationUsed,
    cloudBackendDisabledByContract: true,
    shutdownStartedAt,
  });
  try {
    const written = writeImmutableLabTerminationReceipt(
      loadedExecutionPermit.permit.evidenceDir,
      receipt,
    );
    console.error(
      `[isolated-lab] 停机证据 ${receipt.shutdownStatus}/${receipt.runVerdict}: ${written.receiptPath} sha256=${written.receiptSha256}`,
    );
  } catch (error) {
    console.error(`[isolated-lab] DIRTY/NO-GO：不可变停机回执写入失败：${error instanceof Error ? error.message : String(error)}`);
    process.exit(1);
  }
  process.exit(receipt.effectiveExitCode);
};

unifiedShutdownDelegate = stopWholeLab;

try {
  supervisorLease = authority.startLabSupervisorLease(process.env, loadedExecutionPermit);
  authority.assertSupervisedLabStartupEvidence(process.env, loadedExecutionPermit);
} catch (error) {
  await stopWholeLab(1, `总监督租约启动失败：${error instanceof Error ? error.message : String(error)}`);
}

rendererChild = spawnLabProcessTree(process.execPath, [rendererServerPath], {
  cwd: projectRoot,
  stdio: 'inherit',
  env: process.env,
});
rendererChild.once('error', (error) => {
  void stopWholeLab(1, `前台静态服务启动失败：${error.message}`);
});
rendererChild.on('exit', (code) => {
  if (shuttingDown) return;
  void stopWholeLab(code === 0 ? 1 : (code ?? 1), '实验室前台已退出，关闭 Electron');
});
try {
  await waitFor(() => canConnect(rendererPort), `隔离前端端口 ${rendererPort}`);
} catch (error) {
  await stopWholeLab(1, error instanceof Error ? error.message : String(error));
}

try {
  verifyLabBuildIdentity(projectRoot, {
    expectedReceiptDigest: frozenBuildIdentity.receiptDigest,
  });
} catch (error) {
  await stopWholeLab(1, error instanceof Error ? error.message : String(error));
}

electronChild = spawnLabProcessTree(
  process.execPath,
  [
    path.join(scriptDir, 'run-local-electron.mjs'),
    ...(appArgs.length ? appArgs : ['.']),
    `--remote-debugging-port=${loadedExecutionPermit.permit.cloudBackendPort}`,
    '--remote-debugging-address=127.0.0.1',
  ],
  {
    cwd: projectRoot,
    stdio: 'inherit',
    env: process.env,
  },
);

identityMonitor = setInterval(() => {
  try {
    verifyLabBuildIdentity(projectRoot, {
      expectedReceiptDigest: frozenBuildIdentity.receiptDigest,
    });
  } catch (error) {
    stoppedForIdentityDrift = true;
    const message = error instanceof Error ? error.message : String(error);
    void stopWholeLab(1, `运行期间构建身份发生漂移，正在关闭整个实验室：${message}`);
  }
}, 1_000);
electronChild.on('error', (error) => {
  void stopWholeLab(1, `Electron 启动失败：${error.message}`);
});
electronChild.on('exit', (code, signal) => {
  if (shuttingDown) return;
  void stopWholeLab(stoppedForIdentityDrift ? 1 : (code ?? (signal ? 1 : 0)), 'Electron 已退出，关闭实验室前台');
});

function writeImmutableCapturedOutput(filename, raw) {
  const target = path.join(loadedExecutionPermit.permit.evidenceDir, filename);
  fs.writeFileSync(target, raw, { flag: 'wx', mode: 0o400 });
  fs.chmodSync(target, 0o444);
  return target;
}

async function executeAuthorizedRun004Chain() {
  let runtimeEvidence;
  try {
    runtimeEvidence = await waitForRun004RuntimeEvidence({
      loadedPermit: loadedExecutionPermit,
      electronWrapperPid: electronChild.pid,
    });
    verifyLabBuildIdentity(projectRoot, {
      expectedReceiptDigest: frozenBuildIdentity.receiptDigest,
    });
  } catch (error) {
    await stopWholeLab(1, `run004 运行身份与启动前置证据失败：${error instanceof Error ? error.message : String(error)}`);
    return;
  }
  const stdoutChunks = [];
  const stderrChunks = [];
  let outputTooLarge = false;
  const append = (chunks, chunk) => {
    chunks.push(Buffer.from(chunk));
    const size = chunks.reduce((total, item) => total + item.length, 0);
    if (size > 32 * 1024 * 1024) outputTooLarge = true;
  };
  driverChild = spawnLabProcessTree(
    process.execPath,
    [run004DriverPath, '--run'],
    {
      cwd: projectRoot,
      stdio: ['ignore', 'pipe', 'pipe'],
      env: { ...process.env, ...runtimeEvidence.driverEnv },
    },
  );
  driverChild.stdout.on('data', (chunk) => append(stdoutChunks, chunk));
  driverChild.stderr.on('data', (chunk) => append(stderrChunks, chunk));
  driverChild.once('error', (error) => {
    void stopWholeLab(1, `run004 前台驱动启动失败：${error.message}`);
  });
  try {
    await waitForLabProcessExit(driverChild, 20 * 60 * 1_000);
  } catch (error) {
    await stopWholeLab(1, `run004 前台驱动未正常退出：${error instanceof Error ? error.message : String(error)}`);
    return;
  }
  const stdout = Buffer.concat(stdoutChunks);
  const stderr = Buffer.concat(stderrChunks);
  try {
    if (stderr.length) writeImmutableCapturedOutput('run004-frontend-driver.stderr.log', stderr);
  } catch (error) {
    await stopWholeLab(1, `run004 驱动 stderr 证据无法冻结：${error instanceof Error ? error.message : String(error)}`);
    return;
  }
  if (outputTooLarge) {
    try { writeImmutableCapturedOutput('run004-frontend-driver.stdout.oversized.log', stdout); } catch { /* NO-GO below */ }
    await stopWholeLab(1, 'run004 前台驱动输出超过 32 MiB 安全上限');
    return;
  }
  let ledger;
  try {
    ledger = JSON.parse(stdout.toString('utf8'));
  } catch (error) {
    try { writeImmutableCapturedOutput('run004-frontend-driver.stdout.invalid.log', stdout); } catch { /* NO-GO below */ }
    await stopWholeLab(1, `run004 前台驱动没有返回有效账本：${error instanceof Error ? error.message : String(error)}`);
    return;
  }
  let ledgerPath;
  try {
    ledgerPath = writeImmutableCapturedOutput(
      'run004-frontend-evidence-ledger.json',
      Buffer.from(`${JSON.stringify(ledger, null, 2)}\n`, 'utf8'),
    );
  } catch (error) {
    await stopWholeLab(1, `run004 前台账本无法冻结：${error instanceof Error ? error.message : String(error)}`);
    return;
  }
  const passedStages = Array.isArray(ledger.stages)
    ? ledger.stages.filter((stage) => stage?.status === 'PASS').length
    : 0;
  if (driverChild.exitCode !== 0 || ledger.status !== 'PASS' || passedStages !== 26) {
    await stopWholeLab(
      1,
      `run004 在最早断点停止：ledger=${ledger.status || 'INVALID'} passedStages=${passedStages}/26 evidence=${ledgerPath}`,
    );
    return;
  }
  let restartEvidence;
  try {
    restartEvidence = await executeRun004BackendRestartProbe({
      loadedPermit: loadedExecutionPermit,
      runtimeEvidence,
      ledger,
      electronWrapperPid: electronChild.pid,
    });
  } catch (error) {
    await stopWholeLab(
      1,
      `run004 后端真实重启复验失败：${error instanceof Error ? error.message : String(error)}`,
    );
    return;
  }
  let readonlyOppositionEvidence;
  try {
    readonlyOppositionEvidence = await executeRun004ReadonlyOppositionProbe({
      loadedPermit: loadedExecutionPermit,
      runtimeEvidence,
      ledger,
      restartEvidence,
    });
  } catch (error) {
    await stopWholeLab(
      1,
      `run004 真实只读反对验证失败：${error instanceof Error ? error.message : String(error)}`,
    );
    return;
  }
  let mutationOppositionEvidence;
  try {
    mutationOppositionEvidence = await executeRun004MutationOppositionProbe({
      loadedPermit: loadedExecutionPermit,
      runtimeEvidence,
      ledger,
      restartEvidence,
      readonlyEvidence: readonlyOppositionEvidence,
    });
  } catch (error) {
    await stopWholeLab(
      1,
      `run004 真实生命周期反对验证失败：${error instanceof Error ? error.message : String(error)}`,
    );
    return;
  }
  await stopWholeLab(
    0,
    `run004 S01—S26、后端真实重启、只读与生命周期反对验证已完成，账本=${ledgerPath} restart=${restartEvidence.written.path} readonly=${readonlyOppositionEvidence.written.path} mutation=${mutationOppositionEvidence.written.path}`,
  );
}

void executeAuthorizedRun004Chain();
