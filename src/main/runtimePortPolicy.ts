import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';

export const SHARED_DEV_PORTS = new Set([4173, 4174, 47829, 47830, 47831, 47832]);
export const LAB_RUNTIME_MANIFEST_FILE = '.yiyu-lifecycle-lab-run.json';
export const LAB_RUNTIME_MANIFEST_AUTHORITY_ENV = 'YIYU_LAB_MANIFEST_SHA256';
export const LAB_EVIDENCE_DIR_ENV = 'YIYU_LAB_EVIDENCE_DIR';
export const LAB_RUNTIME_MANIFEST_FINGERPRINT_FILE = 'lifecycle-lab-manifest.sha256';
export const LAB_DATABASE_TEMPLATE_SHA_ENV = 'YIYU_LAB_DATABASE_TEMPLATE_SHA256';
export const LAB_DATABASE_TEMPLATE_SIZE_ENV = 'YIYU_LAB_DATABASE_TEMPLATE_SIZE';
export const LAB_DATABASE_TEMPLATE_IDENTITY_PATH_ENV = 'YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_PATH';
export const LAB_DATABASE_TEMPLATE_IDENTITY_SHA_ENV = 'YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_SHA256';

const REMOTE_WRITE_ENV_KEYS = [
  'YIYU_REMOTE_CLOUD_API_URL',
  'YIYU_PACKAGED_REMOTE_CLOUD_API_URL',
  'YIYU_FEEDBACK_CENTRAL_BASE_URL',
  'YIYU_FEISHU_OAUTH_RELAY_BASE_URL',
  'YIYU_TOS_BUCKET',
  'YIYU_TOS_PUBLIC_BASE_URL',
] as const;

export type LifecycleLabRuntimeConfig = {
  workbenchDataDir: string;
  cloudDataDir: string;
  evidenceDir: string;
  rendererPort: number;
  backendPort: number;
  cloudBackendPort: number;
  rendererUrl: string;
  secretNamespace: string;
  lifecycleLabStartupMode: 'fresh' | 'resume';
  manifestAuthoritySha256: string | null;
};

type LifecycleLabValidationOptions = {
  env: NodeJS.ProcessEnv;
  forbiddenDataRoots?: string[];
  evidenceDirectoryPhase?: 'pre-claim' | 'supervised-child';
  workbenchDirectoryPhase?: 'pre-template' | 'template-installed';
};

export function parseLifecycleLabRunnerArguments(
  rawArgs: string[],
  inheritedResumeMode: string | undefined,
) {
  for (const argument of rawArgs) {
    if (
      argument.startsWith('--remote-debugging-')
      || argument.startsWith('--inspect')
      || argument.startsWith('--user-data-dir')
    ) {
      throw new Error(`隔离实验室禁止调用方注入 Chromium/Node 调试参数：${argument}`);
    }
  }
  const resumeFlagCount = rawArgs.filter((arg) => arg === '--resume').length;
  if (resumeFlagCount > 1) {
    throw new Error('--resume 只能显式提供一次');
  }
  const inherited = String(inheritedResumeMode || '').trim();
  if (resumeFlagCount === 1 && inherited && inherited !== '1') {
    throw new Error('--resume 与现有 YIYU_LAB_RESUME 配置冲突');
  }
  return {
    appArgs: rawArgs.filter((arg) => arg !== '--resume'),
    resumeEnvValue: resumeFlagCount === 1 ? '1' : (inherited || undefined),
  };
}

/** Parse an optional loopback service port without silently changing it. */
export function parseRuntimePortOverride(
  rawValue: string | undefined,
  environmentKey: string,
): number | undefined {
  const raw = String(rawValue || '').trim();
  if (!raw) return undefined;
  if (!/^\d+$/.test(raw)) {
    throw new Error(`${environmentKey} 必须是 1024 到 65535 之间的整数`);
  }
  const port = Number(raw);
  if (!Number.isSafeInteger(port) || port < 1024 || port > 65535) {
    throw new Error(`${environmentKey} 必须是 1024 到 65535 之间的整数`);
  }
  return port;
}

function requiredPort(env: NodeJS.ProcessEnv, key: string) {
  const port = parseRuntimePortOverride(env[key], key);
  if (port === undefined) {
    throw new Error(`隔离实验室必须显式设置 ${key}`);
  }
  if (SHARED_DEV_PORTS.has(port)) {
    throw new Error(`${key}=${port} 属于共享 DEV 禁用端口，隔离实验室拒绝启动`);
  }
  return port;
}

function normalizedExplicitDirectory(env: NodeJS.ProcessEnv, key: string) {
  const raw = String(env[key] || '').trim();
  if (!raw || !path.isAbsolute(raw)) {
    throw new Error(`隔离实验室必须为 ${key} 提供绝对路径`);
  }
  try {
    if (fs.lstatSync(raw).isSymbolicLink()) {
      throw new Error(`${key} 不得使用软链接目录`);
    }
  } catch (error) {
    if (!(error && typeof error === 'object' && 'code' in error && error.code === 'ENOENT')) {
      throw error;
    }
  }
  return fs.existsSync(raw) ? fs.realpathSync(raw) : path.resolve(raw);
}

function canonicalPath(rawPath: string) {
  const resolved = path.resolve(rawPath);
  return fs.existsSync(resolved) ? fs.realpathSync(resolved) : resolved;
}

export function expectedLifecycleLabSecretNamespace(
  workbenchDataDir: string,
  cloudDataDir: string,
) {
  const fingerprint = createHash('sha256')
    .update(`${canonicalPath(workbenchDataDir)}\n${canonicalPath(cloudDataDir)}`)
    .digest('hex')
    .slice(0, 16);
  return `lifecycle-lab-${fingerprint}`;
}

function isSameOrDescendant(candidate: string, root: string) {
  const relative = path.relative(root, candidate);
  return relative === '' || (!relative.startsWith('..') && !path.isAbsolute(relative));
}

function assertFreshEmptyDirectory(directory: string, key: string) {
  if (!fs.existsSync(directory) || !fs.statSync(directory).isDirectory()) {
    throw new Error(`${key} 必须指向启动前新建的空目录`);
  }
  if (fs.readdirSync(directory).length > 0) {
    throw new Error(`${key} 不是全新空目录，隔离实验室拒绝复用`);
  }
}

function sha256File(target: string) {
  return createHash('sha256').update(fs.readFileSync(target)).digest('hex');
}

function assertInstalledDatabaseTemplateDirectory(
  directory: string,
  env: NodeJS.ProcessEnv,
) {
  if (!fs.existsSync(directory) || !fs.statSync(directory).isDirectory()) {
    throw new Error('YIYU_WORKBENCH_DATA_DIR 必须是本次监督进程创建的工作台目录');
  }
  const entries = fs.readdirSync(directory, { withFileTypes: true });
  if (entries.length !== 1 || entries[0].name !== 'app.db' || !entries[0].isFile()) {
    throw new Error('工作台子进程启动阶段只能包含唯一获签 app.db 模板');
  }
  const databasePath = path.join(directory, 'app.db');
  const metadata = fs.lstatSync(databasePath);
  if (metadata.isSymbolicLink() || !metadata.isFile()) {
    throw new Error('获签 app.db 模板必须是普通文件且不得为软链接');
  }
  const expectedSha256 = String(env[LAB_DATABASE_TEMPLATE_SHA_ENV] || '').trim();
  const expectedSize = String(env[LAB_DATABASE_TEMPLATE_SIZE_ENV] || '').trim();
  const identityPath = String(env[LAB_DATABASE_TEMPLATE_IDENTITY_PATH_ENV] || '').trim();
  const identitySha256 = String(env[LAB_DATABASE_TEMPLATE_IDENTITY_SHA_ENV] || '').trim();
  if (
    !/^[a-f0-9]{64}$/.test(expectedSha256)
    || !/^[1-9]\d*$/.test(expectedSize)
    || !path.isAbsolute(identityPath)
    || !/^[a-f0-9]{64}$/.test(identitySha256)
  ) {
    throw new Error('子进程缺少总监督进程注入的冻结数据库模板身份');
  }
  if (metadata.size !== Number(expectedSize) || sha256File(databasePath) !== expectedSha256) {
    throw new Error('工作台 app.db 不是总监督进程安装的获签模板字节');
  }
  const identityMetadata = fs.lstatSync(identityPath);
  if (
    !identityMetadata.isFile()
    || identityMetadata.isSymbolicLink()
    || (identityMetadata.mode & 0o222) !== 0
    || sha256File(identityPath) !== identitySha256
  ) {
    throw new Error('冻结数据库模板身份不存在、可写或摘要漂移');
  }
}

const LAB_PERMIT_NONCE_CLAIM_FILE = /^\.yiyu-lab-permit-nonce-[a-f0-9]{64}\.claimed\.json$/;
const LAB_SUPERVISOR_LEASE_FILE = 'supervisor-lease.json';

/**
 * After the supervisor consumes the one-time permit, Electron must see exactly
 * the immutable nonce claim and the live supervisor lease.  Their signatures,
 * contents and ancestry are verified by labExecutionAuthority before callers
 * are allowed to select this structural phase.
 */
function assertSupervisedChildEvidenceDirectory(directory: string, key: string) {
  if (!fs.existsSync(directory) || !fs.statSync(directory).isDirectory()) {
    throw new Error(`${key} 必须指向本次监督进程创建的证据目录`);
  }
  const entries = fs.readdirSync(directory, { withFileTypes: true });
  const claims = entries.filter((entry) => LAB_PERMIT_NONCE_CLAIM_FILE.test(entry.name));
  const leases = entries.filter((entry) => entry.name === LAB_SUPERVISOR_LEASE_FILE);
  if (entries.length !== 2 || claims.length !== 1 || leases.length !== 1) {
    throw new Error(`${key} 子进程启动阶段只能包含唯一许可认领回执和监督租约`);
  }
  for (const entry of entries) {
    const stat = fs.lstatSync(path.join(directory, entry.name));
    if (!entry.isFile() || stat.isSymbolicLink()) {
      throw new Error(`${key} 子进程启动凭证必须是普通文件且不得为软链接`);
    }
    if (LAB_PERMIT_NONCE_CLAIM_FILE.test(entry.name) && (stat.mode & 0o222) !== 0) {
      throw new Error(`${key} 许可认领回执必须只读`);
    }
    if (entry.name === LAB_SUPERVISOR_LEASE_FILE && (stat.mode & 0o077) !== 0) {
      throw new Error(`${key} 监督租约不得向组或其他用户开放`);
    }
  }
}

const LIFECYCLE_LAB_MANIFEST_KEYS = [
  'backendPort',
  'cloudBackendMode',
  'cloudBackendPort',
  'cloudBackendUrl',
  'cloudDataDir',
  'createdAt',
  'kind',
  'pid',
  'remoteWritesEnabled',
  'rendererPort',
  'rendererUrl',
  'runId',
  'schemaVersion',
  'secretNamespace',
  'workbenchDataDir',
] as const;

function assertReadOnlyRegularManifest(manifestPath: string) {
  let stat: fs.Stats;
  try {
    stat = fs.lstatSync(manifestPath);
  } catch {
    throw new Error('安全恢复要求两个数据目录中的实验室回执成对存在');
  }
  if (stat.isSymbolicLink()) {
    throw new Error(`实验室回执不得使用软链接：${manifestPath}`);
  }
  if (!stat.isFile()) {
    throw new Error(`实验室回执必须是普通文件：${manifestPath}`);
  }
  if ((stat.mode & 0o222) !== 0) {
    throw new Error(`实验室回执不是只读不可变文件：${manifestPath}`);
  }
}

function parseLifecycleLabManifest(raw: string) {
  let manifest: Record<string, unknown>;
  try {
    manifest = JSON.parse(raw) as Record<string, unknown>;
  } catch {
    throw new Error('实验室回执不是有效 JSON，拒绝安全恢复');
  }
  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest)) {
    throw new Error('实验室回执类型无效，拒绝安全恢复');
  }
  const actualKeys = Object.keys(manifest).sort();
  if (JSON.stringify(actualKeys) !== JSON.stringify([...LIFECYCLE_LAB_MANIFEST_KEYS].sort())) {
    throw new Error('实验室回执类型无效，字段集合不属于固定 v2 合同');
  }
  if (
    typeof manifest.runId !== 'string'
    || !manifest.runId.trim()
    || typeof manifest.createdAt !== 'string'
    || !manifest.createdAt.trim()
    || !Number.isInteger(manifest.pid)
    || Number(manifest.pid) <= 0
  ) {
    throw new Error('实验室回执类型无效，运行身份字段不完整');
  }
  return manifest;
}

function assertResumableManifestPair(config: LifecycleLabRuntimeConfig) {
  const manifestPath = path.join(config.workbenchDataDir, LAB_RUNTIME_MANIFEST_FILE);
  const cloudManifestPath = path.join(config.cloudDataDir, LAB_RUNTIME_MANIFEST_FILE);
  assertReadOnlyRegularManifest(manifestPath);
  assertReadOnlyRegularManifest(cloudManifestPath);

  const raw = fs.readFileSync(manifestPath, 'utf8');
  const cloudRaw = fs.readFileSync(cloudManifestPath, 'utf8');
  if (raw !== cloudRaw) {
    throw new Error('两个数据目录中的实验室回执内容不完全一致，拒绝安全恢复');
  }
  const actualManifestSha256 = createHash('sha256').update(raw, 'utf8').digest('hex');
  if (!config.manifestAuthoritySha256 || actualManifestSha256 !== config.manifestAuthoritySha256) {
    throw new Error('实验室回执不匹配目录外保存的外部权威指纹，可能已被篡改，拒绝安全恢复');
  }
  const manifest = parseLifecycleLabManifest(raw);
  const expected = {
    schemaVersion: 2,
    kind: 'yiyu.lifecycle-lab-runtime.v2',
    workbenchDataDir: config.workbenchDataDir,
    cloudDataDir: config.cloudDataDir,
    rendererPort: config.rendererPort,
    backendPort: config.backendPort,
    cloudBackendPort: config.cloudBackendPort,
    cloudBackendMode: 'disabled_by_contract',
    cloudBackendUrl: null,
    rendererUrl: config.rendererUrl,
    secretNamespace: config.secretNamespace,
    remoteWritesEnabled: false,
  } as const;
  for (const [key, expectedValue] of Object.entries(expected)) {
    if (manifest[key] !== expectedValue) {
      throw new Error(`实验室回执 ${key} 与当前隔离启动参数不一致，拒绝安全恢复`);
    }
  }
  return manifestPath;
}

function parseLoopbackRendererUrl(rawUrl: string, expectedPort: number) {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error('VITE_DEV_SERVER_URL 必须是明确的本机前端地址');
  }
  const port = Number(parsed.port || (parsed.protocol === 'https:' ? 443 : 80));
  if (
    parsed.protocol !== 'http:'
    || !['127.0.0.1', 'localhost'].includes(parsed.hostname)
    || port !== expectedPort
    || parsed.username
    || parsed.password
  ) {
    throw new Error(`VITE_DEV_SERVER_URL 必须是 http://127.0.0.1:${expectedPort}`);
  }
  return `http://127.0.0.1:${expectedPort}`;
}

/**
 * Fail-closed guard for destructive lifecycle experiments.
 *
 * Fresh mode deliberately requires caller-created empty directories. Resume
 * mode is opt-in and accepts only the exact read-only manifest pair that fresh
 * mode wrote for the same directories, ports and secret namespace.
 */
export function validateLifecycleLabRuntime(
  options: LifecycleLabValidationOptions,
): LifecycleLabRuntimeConfig {
  const { env } = options;
  if (env.YIYU_LAB_MODE !== '1') {
    throw new Error('隔离生命周期实验室必须设置 YIYU_LAB_MODE=1');
  }
  if (env.YIYU_BACKEND_NO_RELOAD !== '1') {
    throw new Error('隔离生命周期实验室必须设置 YIYU_BACKEND_NO_RELOAD=1');
  }
  const rawResumeMode = String(env.YIYU_LAB_RESUME || '').trim();
  if (rawResumeMode && rawResumeMode !== '0' && rawResumeMode !== '1') {
    throw new Error('YIYU_LAB_RESUME 只能是 1 或 0');
  }
  const lifecycleLabStartupMode = rawResumeMode === '1' ? 'resume' : 'fresh';
  const rawManifestAuthority = String(env[LAB_RUNTIME_MANIFEST_AUTHORITY_ENV] || '').trim();
  let manifestAuthoritySha256: string | null = null;
  if (lifecycleLabStartupMode === 'resume') {
    if (!/^[a-f0-9]{64}$/i.test(rawManifestAuthority)) {
      throw new Error(`${LAB_RUNTIME_MANIFEST_AUTHORITY_ENV} 必须是首次签发后保存于数据目录外的 64 位 SHA-256 指纹`);
    }
    manifestAuthoritySha256 = rawManifestAuthority.toLowerCase();
  } else if (rawManifestAuthority) {
    throw new Error(`${LAB_RUNTIME_MANIFEST_AUTHORITY_ENV} 只允许用于显式安全恢复`);
  }

  const rendererPort = requiredPort(env, 'YIYU_RENDERER_PORT');
  const backendPort = requiredPort(env, 'YIYU_BACKEND_PORT');
  const cloudBackendPort = requiredPort(env, 'YIYU_CLOUD_BACKEND_PORT');
  if (new Set([rendererPort, backendPort, cloudBackendPort]).size !== 3) {
    throw new Error('隔离实验室的前端、本地后端、协作后端端口必须互不相同');
  }

  const workbenchDataDir = normalizedExplicitDirectory(env, 'YIYU_WORKBENCH_DATA_DIR');
  const cloudDataDir = normalizedExplicitDirectory(env, 'YIYU_CLOUD_DATA_DIR');
  const evidenceDir = normalizedExplicitDirectory(env, LAB_EVIDENCE_DIR_ENV);
  if (
    isSameOrDescendant(workbenchDataDir, cloudDataDir)
    || isSameOrDescendant(cloudDataDir, workbenchDataDir)
  ) {
    throw new Error('YIYU_WORKBENCH_DATA_DIR 与 YIYU_CLOUD_DATA_DIR 必须是两个独立目录');
  }
  if (
    isSameOrDescendant(evidenceDir, workbenchDataDir)
    || isSameOrDescendant(workbenchDataDir, evidenceDir)
    || isSameOrDescendant(evidenceDir, cloudDataDir)
    || isSameOrDescendant(cloudDataDir, evidenceDir)
  ) {
    throw new Error('实验室证据目录必须位于两个数据目录之外，且不得互相包含');
  }
  for (const rawRoot of options.forbiddenDataRoots || []) {
    const root = canonicalPath(rawRoot);
    if (
      isSameOrDescendant(workbenchDataDir, root)
      || isSameOrDescendant(root, workbenchDataDir)
      || isSameOrDescendant(cloudDataDir, root)
      || isSameOrDescendant(root, cloudDataDir)
    ) {
      throw new Error(`隔离实验室数据目录误指真实或共享目录：${root}`);
    }
    if (
      isSameOrDescendant(evidenceDir, root)
      || isSameOrDescendant(root, evidenceDir)
    ) {
      throw new Error(`隔离实验室证据目录误指真实或共享目录：${root}`);
    }
  }
  const secretNamespace = String(env.YIYU_SECRET_STORE_NAMESPACE || '').trim();
  const expectedSecretNamespace = expectedLifecycleLabSecretNamespace(workbenchDataDir, cloudDataDir);
  if (secretNamespace !== expectedSecretNamespace) {
    throw new Error(`YIYU_SECRET_STORE_NAMESPACE 必须绑定本次双数据目录：${expectedSecretNamespace}`);
  }
  if (String(env.YIYU_CLOUD_SECRET_KEY || '').trim()) {
    throw new Error('隔离实验室禁止复用 YIYU_CLOUD_SECRET_KEY，必须由全新协作目录生成');
  }
  for (const key of REMOTE_WRITE_ENV_KEYS) {
    if (String(env[key] || '').trim()) {
      throw new Error(`隔离实验室禁止配置远端写目标 ${key}`);
    }
  }
  const inheritedCloudUrl = String(env.YIYU_CLOUD_API_URL || '').trim();
  if (inheritedCloudUrl) {
    throw new Error('隔离实验室禁止继承 YIYU_CLOUD_API_URL，由本次本机协作后端统一注入');
  }
  if (String(env.YIYU_BACKEND_URL || '').trim()) {
    throw new Error('隔离实验室禁止继承 YIYU_BACKEND_URL，由本次本机后端统一注入');
  }

  const rendererUrl = parseLoopbackRendererUrl(
    String(env.VITE_DEV_SERVER_URL || '').trim(),
    rendererPort,
  );
  const config: LifecycleLabRuntimeConfig = {
    workbenchDataDir,
    cloudDataDir,
    evidenceDir,
    rendererPort,
    backendPort,
    cloudBackendPort,
    rendererUrl,
    secretNamespace,
    lifecycleLabStartupMode,
    manifestAuthoritySha256,
  };
  if (lifecycleLabStartupMode === 'resume') {
    assertResumableManifestPair(config);
  } else {
    if (options.workbenchDirectoryPhase === 'template-installed') {
      assertInstalledDatabaseTemplateDirectory(workbenchDataDir, env);
    } else {
      assertFreshEmptyDirectory(workbenchDataDir, 'YIYU_WORKBENCH_DATA_DIR');
      for (const key of [
        LAB_DATABASE_TEMPLATE_SHA_ENV,
        LAB_DATABASE_TEMPLATE_SIZE_ENV,
        LAB_DATABASE_TEMPLATE_IDENTITY_PATH_ENV,
        LAB_DATABASE_TEMPLATE_IDENTITY_SHA_ENV,
      ]) {
        if (String(env[key] || '').trim()) {
          throw new Error(`${key} 只能由总监督进程在许可验证后注入`);
        }
      }
    }
    assertFreshEmptyDirectory(cloudDataDir, 'YIYU_CLOUD_DATA_DIR');
    if (options.evidenceDirectoryPhase === 'supervised-child') {
      assertSupervisedChildEvidenceDirectory(evidenceDir, LAB_EVIDENCE_DIR_ENV);
    } else {
      assertFreshEmptyDirectory(evidenceDir, LAB_EVIDENCE_DIR_ENV);
    }
  }
  return config;
}

export function writeImmutableLifecycleLabManifest(
  config: LifecycleLabRuntimeConfig,
  metadata: { runId: string; createdAt: string; pid: number },
) {
  const manifestPath = path.join(config.workbenchDataDir, LAB_RUNTIME_MANIFEST_FILE);
  const cloudManifestPath = path.join(config.cloudDataDir, LAB_RUNTIME_MANIFEST_FILE);
  if (config.lifecycleLabStartupMode === 'resume') {
    return assertResumableManifestPair(config);
  }
  const payload = {
    schemaVersion: 2,
    kind: 'yiyu.lifecycle-lab-runtime.v2',
    ...metadata,
    workbenchDataDir: config.workbenchDataDir,
    cloudDataDir: config.cloudDataDir,
    rendererPort: config.rendererPort,
    backendPort: config.backendPort,
    cloudBackendPort: config.cloudBackendPort,
    cloudBackendMode: 'disabled_by_contract',
    cloudBackendUrl: null,
    rendererUrl: config.rendererUrl,
    secretNamespace: config.secretNamespace,
    remoteWritesEnabled: false,
  };
  fs.writeFileSync(manifestPath, `${JSON.stringify(payload, null, 2)}\n`, {
    encoding: 'utf8',
    flag: 'wx',
    mode: 0o444,
  });
  fs.writeFileSync(cloudManifestPath, `${JSON.stringify(payload, null, 2)}\n`, {
    encoding: 'utf8',
    flag: 'wx',
    mode: 0o444,
  });
  try {
    fs.chmodSync(manifestPath, 0o444);
    fs.chmodSync(cloudManifestPath, 0o444);
  } catch {
    // The exclusive create is the authority on filesystems without chmod.
  }
  return manifestPath;
}

export function writeExternalLifecycleLabManifestFingerprint(
  config: LifecycleLabRuntimeConfig,
  manifestPath: string,
) {
  if (config.lifecycleLabStartupMode !== 'fresh') {
    throw new Error('外部权威指纹只允许在首次全新启动时签发，安全恢复必须由操作者显式提供 SHA-256');
  }
  const expectedManifestPath = path.join(config.workbenchDataDir, LAB_RUNTIME_MANIFEST_FILE);
  const cloudManifestPath = path.join(config.cloudDataDir, LAB_RUNTIME_MANIFEST_FILE);
  if (path.resolve(manifestPath) !== expectedManifestPath) {
    throw new Error('拒绝为非本次工作台数据目录中的实验室回执签发外部指纹');
  }
  assertReadOnlyRegularManifest(expectedManifestPath);
  assertReadOnlyRegularManifest(cloudManifestPath);
  const raw = fs.readFileSync(expectedManifestPath, 'utf8');
  const cloudRaw = fs.readFileSync(cloudManifestPath, 'utf8');
  if (raw !== cloudRaw) {
    throw new Error('两个数据目录中的实验室回执内容不完全一致，拒绝签发外部指纹');
  }
  parseLifecycleLabManifest(raw);
  const manifestSha256 = createHash('sha256').update(raw, 'utf8').digest('hex');
  const fingerprintPath = path.join(
    config.evidenceDir,
    LAB_RUNTIME_MANIFEST_FINGERPRINT_FILE,
  );
  fs.writeFileSync(fingerprintPath, `${manifestSha256}\n`, {
    encoding: 'utf8',
    flag: 'wx',
    mode: 0o400,
  });
  try {
    fs.chmodSync(fingerprintPath, 0o400);
  } catch {
    // Exclusive create remains authoritative on filesystems without chmod.
  }
  return { fingerprintPath, manifestSha256 };
}
