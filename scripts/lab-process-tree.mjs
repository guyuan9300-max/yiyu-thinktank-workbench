import { randomBytes } from 'node:crypto';
import { spawn, spawnSync } from 'node:child_process';

const PROCESS_FENCE_ENV = 'YIYU_LAB_PROCESS_FENCE';
const TRACK_INTERVAL_MS = 100;

function processFenceToken() {
  return `yiyu_lab_${process.pid}_${randomBytes(16).toString('hex')}`;
}

export function installLabFatalShutdownHandlers(requestShutdown, processLike = process) {
  if (typeof requestShutdown !== 'function' || typeof processLike?.once !== 'function') {
    throw new TypeError('实验室致命退出处理器需要有效的关闭函数与事件源');
  }
  for (const [signal, exitCode] of [
    ['SIGHUP', 129],
    ['SIGINT', 130],
    ['SIGQUIT', 131],
    ['SIGTERM', 143],
  ]) {
    processLike.once(signal, () => requestShutdown(exitCode, `收到 ${signal}，关闭整个实验室`, signal));
  }
  processLike.once('uncaughtException', (error) => {
    requestShutdown(1, `未捕获异常，关闭整个实验室：${error?.stack || error}`, 'SIGTERM');
  });
  processLike.once('unhandledRejection', (error) => {
    requestShutdown(1, `未处理异步拒绝，关闭整个实验室：${error?.stack || error}`, 'SIGTERM');
  });
}

export function spawnLabProcessTree(command, args, options = {}) {
  const fenceToken = processFenceToken();
  const child = spawn(command, args, {
    ...options,
    env: { ...(options.env || process.env), [PROCESS_FENCE_ENV]: fenceToken },
    detached: process.platform !== 'win32',
    windowsHide: true,
  });
  child.labProcessFenceToken = fenceToken;
  child.labObservedPids = new Set(Number.isInteger(child.pid) ? [child.pid] : []);
  child.labObservedProcessGroups = new Set(
    process.platform !== 'win32' && Number.isInteger(child.pid) ? [child.pid] : [],
  );
  child.labProcessTracker = setInterval(() => {
    try { refreshLabProcessTree(child); } catch { /* shutdown verification records lookup failures */ }
  }, TRACK_INTERVAL_MS);
  child.labProcessTracker.unref?.();
  try { refreshLabProcessTree(child); } catch { /* first verified snapshot remains mandatory */ }
  return child;
}

function terminateOrphanedWindowsDescendants(rootPid) {
  const script = [
    "$ErrorActionPreference = 'Stop'",
    '$rootPid = [int]$args[0]',
    '$processes = @(Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId)',
    '$frontier = @($rootPid)',
    '$descendants = @()',
    'while ($frontier.Count -gt 0) {',
    '  $parents = $frontier',
    '  $frontier = @($processes | Where-Object { $parents -contains [int]$_.ParentProcessId } | ForEach-Object { [int]$_.ProcessId })',
    '  $descendants += $frontier',
    '}',
    'for ($index = $descendants.Count - 1; $index -ge 0; $index -= 1) {',
    '  Stop-Process -Id $descendants[$index] -Force -ErrorAction SilentlyContinue',
    '}',
  ].join('; ');
  return spawnSync(
    'powershell.exe',
    ['-NoProfile', '-NonInteractive', '-Command', script, String(rootPid)],
    { stdio: 'ignore', windowsHide: true },
  ).status === 0;
}

function windowsProcessTreeIsAlive(rootPid) {
  const script = [
    "$ErrorActionPreference = 'Stop'",
    '$rootPid = [int]$args[0]',
    '$processes = @(Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId)',
    '$frontier = @($rootPid)',
    '$seen = @{}',
    '$alive = $false',
    'while ($frontier.Count -gt 0) {',
    '  $parents = @($frontier | Where-Object { -not $seen.ContainsKey($_) })',
    '  if ($parents.Count -eq 0) { break }',
    '  foreach ($pidValue in $parents) { $seen[$pidValue] = $true }',
    '  if ($processes | Where-Object { $parents -contains [int]$_.ProcessId }) { $alive = $true }',
    '  $frontier = @($processes | Where-Object { $parents -contains [int]$_.ParentProcessId } | ForEach-Object { [int]$_.ProcessId })',
    '  if ($frontier.Count -gt 0) { $alive = $true }',
    '}',
    'if ($alive) { exit 10 } else { exit 0 }',
  ].join('; ');
  const result = spawnSync(
    'powershell.exe',
    ['-NoProfile', '-NonInteractive', '-Command', script, String(rootPid)],
    { stdio: 'ignore', windowsHide: true },
  );
  if (result.status === 0) return false;
  if (result.status === 10) return true;
  throw new Error(`无法核验 Windows 实验室进程树 ${rootPid} 是否退出`);
}

export function labProcessTreeIsAlive(child) {
  if (!child || !Number.isInteger(child.pid)) return false;
  let refreshed;
  try { refreshed = refreshLabProcessTree(child, { forceFenceScan: true }); } catch { refreshed = null; }
  if (process.platform === 'win32') {
    if (windowsProcessTreeIsAlive(child.pid)) return true;
    return [...(child.labObservedPids || [])].some(processPidIsAlive);
  }
  if ([...(refreshed?.observedGroups || child.labObservedProcessGroups || [])].some(processGroupIsAlive)) {
    return true;
  }
  return [...(refreshed?.observed || child.labObservedPids || [])].some(processPidIsAlive);
}

export function parseLabProcessTable(output) {
  return String(output || '')
    .trim()
    .split(/\r?\n/)
    .map((line) => {
      // macOS ps pads short PIDs with leading spaces.  Omitting this whitespace
      // loses real descendants and can leave an escaped LAB process alive.
      const match = line.match(/^\s*(\d+)\s+(\d+)\s+(\d+)(?:\s+(.*))?$/);
      return match ? {
        pid: Number(match[1]),
        parentPid: Number(match[2]),
        processGroupId: Number(match[3]),
        command: match[4] || '',
      } : null;
    })
    .filter(Boolean);
}

function labProcessTable(includeEnvironment = false) {
  const result = process.platform === 'win32'
    ? spawnSync(
      'powershell.exe',
      [
        '-NoProfile',
        '-NonInteractive',
        '-Command',
        'Get-CimInstance Win32_Process | ForEach-Object { "{0} {1} {0}" -f $_.ProcessId, $_.ParentProcessId }',
      ],
      { encoding: 'utf8', windowsHide: true },
    )
    : spawnSync(
      'ps',
      [...(includeEnvironment ? ['eww'] : []), '-axo', 'pid=,ppid=,pgid=,command='],
      { encoding: 'utf8' },
    );
  if (result.status !== 0) throw new Error('无法读取实验室进程关系表');
  return parseLabProcessTable(result.stdout);
}

function processPidIsAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    if (error?.code === 'ESRCH') return false;
    if (error?.code === 'EPERM') return true;
    throw error;
  }
}

function refreshLabProcessTree(child, { forceFenceScan = false } = {}) {
  if (!child || !Number.isInteger(child.pid)) throw new Error('无法记录缺少根进程编号的实验室进程树');
  const table = labProcessTable();
  const observed = child.labObservedPids instanceof Set
    ? child.labObservedPids
    : new Set([child.pid]);
  const observedGroups = child.labObservedProcessGroups instanceof Set
    ? child.labObservedProcessGroups
    : new Set(process.platform === 'win32' ? [] : [child.pid]);
  observed.add(child.pid);
  const now = Date.now();
  const shouldScanFence = process.platform !== 'win32'
    && (forceFenceScan || !child.labLastFenceScanMs || now - child.labLastFenceScanMs >= 500);
  const fenceRows = shouldScanFence ? labProcessTable(true) : [];
  if (shouldScanFence) child.labLastFenceScanMs = now;
  for (const row of table) {
    if (observed.has(row.pid) && process.platform !== 'win32') {
      observedGroups.add(row.processGroupId);
    }
  }
  for (const row of fenceRows) {
    if (child.labProcessFenceToken && row.command.includes(`${PROCESS_FENCE_ENV}=${child.labProcessFenceToken}`)) {
      observed.add(row.pid);
      if (process.platform !== 'win32') observedGroups.add(row.processGroupId);
    }
  }
  let changed = true;
  while (changed) {
    changed = false;
    for (const row of table) {
      if (observed.has(row.parentPid) && !observed.has(row.pid)) {
        observed.add(row.pid);
        if (process.platform !== 'win32') observedGroups.add(row.processGroupId);
        changed = true;
      }
    }
  }
  child.labObservedPids = observed;
  child.labObservedProcessGroups = observedGroups;
  return { table, observed, observedGroups };
}

export function snapshotLabProcessTree(child) {
  const { observed, observedGroups } = refreshLabProcessTree(child, { forceFenceScan: true });
  return {
    rootPid: child.pid,
    fenceToken: child.labProcessFenceToken || '',
    observedPids: [...observed].sort((left, right) => left - right),
    observedProcessGroups: [...observedGroups].sort((left, right) => left - right),
  };
}

export async function waitForLabProcessSnapshotGone(snapshot, timeoutMs = 10_000) {
  if (!snapshot || !Array.isArray(snapshot.observedPids) || snapshot.observedPids.length === 0) {
    throw new Error('实验室进程快照无效');
  }
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    const observedAlive = snapshot.observedPids.some(processPidIsAlive);
    const groupAlive = process.platform !== 'win32'
      && (snapshot.observedProcessGroups || []).some(processGroupIsAlive);
    const fencedAlive = snapshot.fenceToken ? labFenceProcessPids(snapshot.fenceToken).length > 0 : false;
    if (!observedAlive && !groupAlive && !fencedAlive) return;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  const alive = snapshot.observedPids.filter(processPidIsAlive);
  throw new Error(`实验室已观察子进程仍存活：${alive.join(',')}`);
}

function processGroupIsAlive(processGroupId) {
  if (!Number.isInteger(processGroupId) || processGroupId <= 1) return false;
  try {
    process.kill(-processGroupId, 0);
    return true;
  } catch (error) {
    if (error?.code === 'ESRCH') return false;
    if (error?.code === 'EPERM') return true;
    throw error;
  }
}

function labFenceProcessPids(fenceToken) {
  if (!fenceToken || process.platform === 'win32') return [];
  return labProcessTable(true)
    .filter((row) => row.command.includes(`${PROCESS_FENCE_ENV}=${fenceToken}`))
    .map((row) => row.pid);
}

function stopTracker(child) {
  if (child?.labProcessTracker) clearInterval(child.labProcessTracker);
  if (child) child.labProcessTracker = null;
}

function signalObservedProcesses(child, signal) {
  let signaled = false;
  let refreshed;
  try { refreshed = refreshLabProcessTree(child, { forceFenceScan: true }); } catch { refreshed = null; }
  if (process.platform !== 'win32') {
    const groups = refreshed?.observedGroups || child.labObservedProcessGroups || new Set([child.pid]);
    for (const groupId of [...groups].sort((left, right) => right - left)) {
      if (!Number.isInteger(groupId) || groupId <= 1) continue;
      try {
        process.kill(-groupId, signal);
        signaled = true;
      } catch (error) {
        if (error?.code !== 'ESRCH') throw error;
      }
    }
    const fencedPids = child.labProcessFenceToken ? labFenceProcessPids(child.labProcessFenceToken) : [];
    for (const pid of fencedPids.sort((left, right) => right - left)) {
      try {
        process.kill(pid, signal);
        signaled = true;
      } catch (error) {
        if (error?.code !== 'ESRCH') throw error;
      }
    }
  }
  return signaled;
}

export function terminateLabProcessTree(child, signal = 'SIGTERM') {
  if (!child || !Number.isInteger(child.pid)) return false;
  if (process.platform === 'win32') {
    const result = spawnSync(
      'taskkill',
      ['/pid', String(child.pid), '/T', ...(signal === 'SIGKILL' ? ['/F'] : [])],
      { stdio: 'ignore', windowsHide: true },
    );
    if (result.status === 0) return true;
    // taskkill /T may lose the root after a short-lived wrapper exits. Windows
    // keeps ParentProcessId on surviving descendants, so scan that recorded
    // relationship and terminate deepest descendants first.
    if (terminateOrphanedWindowsDescendants(child.pid)) return true;
  } else {
    // Continuously observed descendants may create their own process groups or
    // outlive a short wrapper. Signal every observed group and every process
    // that still carries the per-run fence token; wrapper exit is never proof.
    if (signalObservedProcesses(child, signal)) return true;
  }
  if (child.exitCode !== null || child.signalCode !== null) return false;
  try {
    return child.kill(signal);
  } catch (error) {
    if (error?.code === 'ESRCH') return false;
    throw error;
  }
}

export function terminateLabProcessTrees(children, signal = 'SIGTERM') {
  return children.map((child) => terminateLabProcessTree(child, signal));
}

export function waitForLabProcessExit(child, timeoutMs = 5_000) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => {
      cleanup();
      reject(new Error(`实验室进程 ${child.pid || 'unknown'} 未在 ${timeoutMs}ms 内退出`));
    }, timeoutMs);
    const cleanup = () => {
      clearTimeout(timeout);
      child.off('exit', onExit);
      child.off('error', onError);
    };
    const onExit = () => {
      cleanup();
      resolve();
    };
    const onError = (error) => {
      cleanup();
      reject(error);
    };
    child.once('exit', onExit);
    child.once('error', onError);
  });
}

export async function waitForLabProcessTreeGone(child, timeoutMs = 10_000) {
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    if (!labProcessTreeIsAlive(child)) {
      stopTracker(child);
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  throw new Error(`实验室进程树 ${child?.pid || 'unknown'} 未在 ${timeoutMs}ms 内完全退出`);
}
