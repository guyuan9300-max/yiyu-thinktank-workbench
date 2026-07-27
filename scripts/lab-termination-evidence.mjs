import { createHash } from 'node:crypto';
import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';

export const LAB_TERMINATION_RECEIPT_FILE = 'termination-receipt.json';
export const LAB_TERMINATION_RECEIPT_SHA_FILE = 'termination-receipt.sha256';

const HEX64 = /^[a-f0-9]{64}$/;

function sha256(raw) {
  return createHash('sha256').update(raw).digest('hex');
}

function loopbackPortAcceptsConnections(port) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host: '127.0.0.1', port });
    const finish = (value) => {
      socket.destroy();
      resolve(value);
    };
    socket.setTimeout(300);
    socket.once('connect', () => finish(true));
    socket.once('timeout', () => finish(false));
    socket.once('error', () => finish(false));
  });
}

export async function waitForLabPortsReleased(
  ports,
  { timeoutMs = 10_000, stableObservations = 3, probe = loopbackPortAcceptsConnections } = {},
) {
  if (!Array.isArray(ports) || ports.length !== 3) {
    throw new Error('清洁停机必须声明前台、本地后端、CDP 三个端口角色');
  }
  const normalized = ports.map((item) => ({
    ...item,
    supervision: item.supervision === 'disabled_by_contract'
      ? 'disabled_by_contract'
      : 'port_release',
  }));
  const roles = normalized.map((item) => String(item.role)).sort();
  if (JSON.stringify(roles) !== JSON.stringify(['backend', 'cdp', 'renderer'])) {
    throw new Error('停机核验端口角色无效');
  }
  if (normalized.some((item) => item.supervision !== 'port_release')) {
    throw new Error('前台、本地后端和 CDP 端口都必须证明已释放');
  }
  const numbers = ports.map((item) => Number(item.port));
  if (numbers.some((port) => !Number.isInteger(port) || port < 1024 || port > 65535)) {
    throw new Error('停机核验包含无效端口');
  }
  if (new Set(numbers).size !== numbers.length) throw new Error('停机核验端口不得重复');

  const supervised = normalized.filter((item) => item.supervision === 'port_release');
  const consecutive = new Map(supervised.map((item) => [item.role, 0]));
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    const active = await Promise.all(supervised.map((item) => probe(item.port)));
    for (let index = 0; index < supervised.length; index += 1) {
      const role = supervised[index].role;
      consecutive.set(role, active[index] ? 0 : (consecutive.get(role) || 0) + 1);
    }
    if (supervised.every((item) => (consecutive.get(item.role) || 0) >= stableObservations)) return;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  const unreleased = supervised
    .filter((item) => (consecutive.get(item.role) || 0) < stableObservations)
    .map((item) => `${item.role}:${item.port}`)
    .join(', ');
  throw new Error(`端口未能稳定证明释放：${unreleased}`);
}

function assertCleanDirectory(directoryPath, label) {
  if (!path.isAbsolute(directoryPath)) throw new Error(`${label}必须使用绝对路径`);
  const stat = fs.lstatSync(directoryPath);
  if (!stat.isDirectory() || stat.isSymbolicLink()) throw new Error(`${label}必须是非软链接目录`);
  return fs.realpathSync(directoryPath);
}

function assertAbsent(targetPath, label) {
  try {
    fs.lstatSync(targetPath);
  } catch (error) {
    if (error?.code === 'ENOENT') return;
    throw error;
  }
  throw new Error(`实验室启动前发现旧${label}：${targetPath}；拒绝在脏状态上续跑`);
}

export async function assertCleanLabStartupState({
  ports,
  workbenchDataDir,
  cloudDataDir,
  evidenceDir,
  bindingFilename = '.yiyu-lab-authority-binding.json',
  probe = loopbackPortAcceptsConnections,
}) {
  if (!/^[A-Za-z0-9._-]+$/.test(bindingFilename) || bindingFilename.includes('..')) {
    throw new Error('实验权威绑定文件名无效');
  }
  const workbenchRoot = assertCleanDirectory(workbenchDataDir, '工作台隔离目录');
  const cloudRoot = assertCleanDirectory(cloudDataDir, '协作隔离目录');
  const evidenceRoot = assertCleanDirectory(evidenceDir, '实验运行证据目录');
  assertAbsent(path.join(workbenchRoot, bindingFilename), '工作台权威绑定');
  assertAbsent(path.join(cloudRoot, bindingFilename), '协作权威绑定');
  assertAbsent(path.join(evidenceRoot, 'supervisor-lease.json'), '监督租约');
  assertAbsent(path.join(evidenceRoot, 'supervisor-lease.json.tmp'), '监督租约临时文件');
  assertAbsent(path.join(evidenceRoot, LAB_TERMINATION_RECEIPT_FILE), '停机回执');
  assertAbsent(path.join(evidenceRoot, LAB_TERMINATION_RECEIPT_SHA_FILE), '停机回执指纹');

  // Startup is stricter than shutdown: even the contract-disabled cloud port
  // must be free so a forgotten/shared process cannot be mistaken for T1.
  await waitForLabPortsReleased(
    (ports || []).map((item) => ({ ...item, supervision: 'port_release' })),
    { timeoutMs: 1_000, stableObservations: 3, probe },
  );
  return {
    workbenchDataDir: workbenchRoot,
    cloudDataDir: cloudRoot,
    evidenceDir: evidenceRoot,
    portsClean: true,
  };
}

export function readVerifiedLabAuthorityBinding(bindingPath, expectedSha256) {
  if (!path.isAbsolute(bindingPath) || !HEX64.test(String(expectedSha256 || '').toLowerCase())) {
    throw new Error('实验权威绑定路径或 SHA-256 无效');
  }
  const stat = fs.lstatSync(bindingPath);
  if (!stat.isFile() || stat.isSymbolicLink()) throw new Error('实验权威绑定必须是普通文件且不得为软链接');
  if ((stat.mode & 0o222) !== 0) throw new Error('实验权威绑定必须保持只读不可变');
  const raw = fs.readFileSync(bindingPath);
  const actualSha256 = sha256(raw);
  if (actualSha256 !== expectedSha256.toLowerCase()) throw new Error('实验权威绑定 SHA-256 漂移');
  const parsed = JSON.parse(raw.toString('utf8'));
  if (
    !parsed
    || parsed.schemaVersion !== 1
    || parsed.kind !== 'yiyu.lifecycle-lab-authority-binding.v1'
    || typeof parsed.runtimeRunId !== 'string'
    || !parsed.runtimeRunId.trim()
  ) throw new Error('实验权威绑定内容无效');
  return { bindingPath: fs.realpathSync(bindingPath), bindingSha256: actualSha256, payload: parsed };
}

export function readVerifiedLabAuthorityBindingPair(workbenchPath, cloudPath, expected = {}) {
  if (!path.isAbsolute(workbenchPath) || !path.isAbsolute(cloudPath)) {
    throw new Error('双目录实验权威绑定必须使用绝对路径');
  }
  const workbenchRaw = fs.readFileSync(workbenchPath);
  const digest = sha256(workbenchRaw);
  const workbench = readVerifiedLabAuthorityBinding(workbenchPath, digest);
  const cloud = readVerifiedLabAuthorityBinding(cloudPath, digest);
  if (JSON.stringify(workbench.payload) !== JSON.stringify(cloud.payload)) {
    throw new Error('双目录实验权威绑定内容不一致');
  }
  for (const [field, expectedValue] of Object.entries(expected)) {
    if (expectedValue !== undefined && workbench.payload[field] !== expectedValue) {
      throw new Error(`实验权威绑定 ${field} 与监督进程冻结值不一致`);
    }
  }
  return { ...workbench, cloudBindingPath: fs.realpathSync(cloudPath) };
}

export function createLabTerminationReceipt(input) {
  const issues = [...new Set((input.issues || []).map((item) => String(item).trim()).filter(Boolean))];
  const processTrees = (input.processTrees || []).map((item) => ({
    role: String(item.role),
    rootPid: Number.isInteger(item.rootPid) ? item.rootPid : null,
    observedPids: Array.isArray(item.observedPids)
      ? item.observedPids.filter(Number.isInteger).sort((left, right) => left - right)
      : [],
    observedProcessGroups: Array.isArray(item.observedProcessGroups)
      ? item.observedProcessGroups.filter(Number.isInteger).sort((left, right) => left - right)
      : [],
    wrapperExited: item.wrapperExited === true,
    treeGone: item.treeGone === true,
    snapshotGone: item.snapshotGone === true,
  }));
  const ports = (input.ports || []).map((item) => ({
    role: String(item.role),
    port: Number(item.port),
    supervision: item.supervision === 'disabled_by_contract'
      ? 'disabled_by_contract'
      : 'port_release',
    released: item.supervision === 'disabled_by_contract' ? null : item.released === true,
  }));
  const processRolesValid = JSON.stringify(processTrees.map((item) => item.role).sort())
    === JSON.stringify(['driver', 'electron', 'renderer']);
  const portRolesValid = JSON.stringify(ports.map((item) => item.role).sort())
    === JSON.stringify(['backend', 'cdp', 'renderer']);
  const portNumbersValid = new Set(ports.map((item) => item.port)).size === 3
    && ports.every((item) => Number.isInteger(item.port) && item.port >= 1024 && item.port <= 65535);
  const cloudDisabledByContract = input.cloudBackendDisabledByContract === true;
  const activePortsReleased = ports
    .every((item) => item.supervision === 'port_release' && item.released === true);
  const clean = Boolean(input.binding)
    && input.leaseStopped === true
    && input.forcedTerminationUsed !== true
    && processRolesValid
    && processTrees.every((item) => (
      item.observedPids.length >= 1
      && item.wrapperExited
      && item.treeGone
      && item.snapshotGone
    ))
    && portRolesValid
    && portNumbersValid
    && cloudDisabledByContract
    && activePortsReleased
    && issues.length === 0;
  if (!clean && issues.length === 0) issues.push('清洁停机证据不完整');
  const requestedExitCode = Number.isInteger(input.requestedExitCode) ? input.requestedExitCode : 1;
  const effectiveExitCode = clean ? requestedExitCode : (requestedExitCode === 0 ? 1 : requestedExitCode);
  return {
    schemaVersion: 1,
    kind: 'yiyu.lifecycle-lab-termination-receipt.v1',
    experimentId: String(input.experimentId || ''),
    runNamespace: String(input.runNamespace || ''),
    authorizationPermitSha256: String(input.authorizationPermitSha256 || ''),
    programManifestSha256: String(input.programManifestSha256 || ''),
    candidateGoReceiptSha256: String(input.candidateGoReceiptSha256 || ''),
    userAuthorizationReceiptSha256: String(input.userAuthorizationReceiptSha256 || ''),
    riskPolicySha256: String(input.riskPolicySha256 || ''),
    buildReceiptDigest: String(input.buildReceiptDigest || ''),
    runtimeBindingPath: input.binding?.bindingPath || null,
    runtimeBindingCloudPath: input.binding?.cloudBindingPath || null,
    runtimeBindingSha256: input.binding?.bindingSha256 || null,
    runtimeRunId: input.binding?.payload?.runtimeRunId || null,
    supervisorPid: process.pid,
    supervisorLeasePath: input.supervisorLeasePath || null,
    leaseStopped: input.leaseStopped === true,
    forcedTerminationUsed: input.forcedTerminationUsed === true,
    shutdownStatus: clean ? 'CLEAN' : 'DIRTY',
    runVerdict: clean ? 'TERMINATION-EVIDENCE-ONLY' : 'NO-GO',
    requestedExitCode,
    effectiveExitCode,
    requestedSignal: String(input.requestedSignal || 'SIGTERM'),
    reason: String(input.reason || ''),
    processTrees,
    cloudBackendStatus: cloudDisabledByContract ? 'disabled_by_contract' : 'invalid_or_unproven',
    ports,
    issues,
    shutdownStartedAt: String(input.shutdownStartedAt || ''),
    completedAt: new Date().toISOString(),
  };
}

export function writeImmutableLabTerminationReceipt(evidenceDir, receipt) {
  if (!path.isAbsolute(evidenceDir)) throw new Error('停机证据目录必须使用绝对路径');
  const evidenceStat = fs.lstatSync(evidenceDir);
  if (!evidenceStat.isDirectory() || evidenceStat.isSymbolicLink()) {
    throw new Error('停机证据目录必须是非软链接目录');
  }
  const canonicalEvidenceDir = fs.realpathSync(evidenceDir);
  const receiptPath = path.join(canonicalEvidenceDir, LAB_TERMINATION_RECEIPT_FILE);
  const fingerprintPath = path.join(canonicalEvidenceDir, LAB_TERMINATION_RECEIPT_SHA_FILE);
  const raw = `${JSON.stringify(receipt, null, 2)}\n`;
  const digest = sha256(raw);
  if (fs.existsSync(receiptPath) || fs.existsSync(fingerprintPath)) {
    throw new Error('EEXIST：停机回执或指纹已经存在，拒绝覆盖');
  }
  fs.writeFileSync(receiptPath, raw, { encoding: 'utf8', flag: 'wx', mode: 0o444 });
  try { fs.chmodSync(receiptPath, 0o444); } catch { /* exclusive create remains authoritative */ }
  fs.writeFileSync(fingerprintPath, `${digest}\n`, { encoding: 'utf8', flag: 'wx', mode: 0o444 });
  try { fs.chmodSync(fingerprintPath, 0o444); } catch { /* exclusive create remains authoritative */ }
  return { receiptPath, fingerprintPath, receiptSha256: digest };
}
