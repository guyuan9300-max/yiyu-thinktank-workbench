#!/usr/bin/env node

import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

export const LAB_BUILD_IDENTITY_FILENAME = 'lab-build-identity.json';

const SCHEMA_VERSION = 1;
const RECEIPT_KIND = 'yiyu-lifecycle-lab-build-identity';
const SOURCE_ROOTS = [
  { root: 'src/main', kind: 'node' },
  { root: 'src/shared', kind: 'node' },
  { root: 'src/renderer', kind: 'renderer' },
  { root: 'backend/app', kind: 'python' },
  { root: 'cloud_backend/app', kind: 'python' },
];
const LAUNCHER_SOURCE_FILES = [
  'scripts/lab-build-identity.mjs',
  'scripts/lab-database-template.mjs',
  'scripts/lab-execution-signing-request.mjs',
  'scripts/lab-process-tree.mjs',
  'scripts/lab-termination-evidence.mjs',
  'scripts/run004-runtime-evidence.mjs',
  'scripts/run004-restart-evidence.mjs',
  'scripts/run004-readonly-opposition-evidence.mjs',
  'scripts/run004-readonly-opposition-evidence.test.mjs',
  'scripts/run004-mutation-opposition-evidence.mjs',
  'scripts/run004-mutation-opposition-evidence.test.mjs',
  'scripts/serve-isolated-lab-renderer.mjs',
  'scripts/run-isolated-lab-electron.mjs',
  'scripts/run-isolated-lab-electron.test.mjs',
  'scripts/run-local-electron.mjs',
  'scripts/init_v21_lab_schema.py',
  'backend/scripts/extract_platform_dna_text.py',
  'index.html',
  'vite.config.ts',
  'tsconfig.json',
  'tsconfig.node.json',
];
const RUN004_EVIDENCE_SOURCE_FILES = [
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
];
const REQUIRED_DEPENDENCY_FILES = [
  'package.json',
  'package-lock.json',
  'backend/pyproject.toml',
  'backend/uv.lock',
  'cloud_backend/pyproject.toml',
  'cloud_backend/uv.lock',
];
const OPTIONAL_DEPENDENCY_FILE_NAMES = new Set([
  'npm-shrinkwrap.json',
  'poetry.lock',
  'pdm.lock',
]);
const COMPILED_ROOTS = ['build/main', 'build/shared', 'dist/renderer'];

export class LabBuildIdentityError extends Error {
  constructor(code, message, details = {}) {
    super(message);
    this.name = 'LabBuildIdentityError';
    this.code = code;
    this.details = details;
  }
}

function normalizeRelative(relativePath) {
  return relativePath.split(path.sep).join('/');
}

function assertRegularFile(projectRoot, relativePath) {
  const absolutePath = path.join(projectRoot, relativePath);
  let stat;
  try {
    stat = fs.lstatSync(absolutePath);
  } catch (error) {
    if (error?.code === 'ENOENT') {
      throw new LabBuildIdentityError(
        'identity_input_missing',
        `构建身份输入缺失：${normalizeRelative(relativePath)}`,
        { relativePath: normalizeRelative(relativePath) },
      );
    }
    throw error;
  }
  if (stat.isSymbolicLink()) {
    throw new LabBuildIdentityError(
      'identity_input_symlink',
      `构建身份拒绝符号链接：${normalizeRelative(relativePath)}`,
      { relativePath: normalizeRelative(relativePath) },
    );
  }
  if (!stat.isFile()) {
    throw new LabBuildIdentityError(
      'identity_input_not_file',
      `构建身份输入不是普通文件：${normalizeRelative(relativePath)}`,
      { relativePath: normalizeRelative(relativePath) },
    );
  }
  return { absolutePath, stat };
}

function walkRegularFiles(
  projectRoot,
  relativeRoot,
  predicate = () => true,
  excludeDirectory = () => false,
) {
  const absoluteRoot = path.join(projectRoot, relativeRoot);
  let rootStat;
  try {
    rootStat = fs.lstatSync(absoluteRoot);
  } catch (error) {
    if (error?.code === 'ENOENT') {
      throw new LabBuildIdentityError(
        'identity_input_missing',
        `构建身份目录缺失：${normalizeRelative(relativeRoot)}`,
        { relativePath: normalizeRelative(relativeRoot) },
      );
    }
    throw error;
  }
  if (rootStat.isSymbolicLink()) {
    throw new LabBuildIdentityError(
      'identity_input_symlink',
      `构建身份拒绝符号链接目录：${normalizeRelative(relativeRoot)}`,
      { relativePath: normalizeRelative(relativeRoot) },
    );
  }
  if (!rootStat.isDirectory()) {
    throw new LabBuildIdentityError(
      'identity_input_not_directory',
      `构建身份路径不是目录：${normalizeRelative(relativeRoot)}`,
      { relativePath: normalizeRelative(relativeRoot) },
    );
  }

  const found = [];
  const visit = (relativeDirectory) => {
    const absoluteDirectory = path.join(projectRoot, relativeDirectory);
    for (const name of fs.readdirSync(absoluteDirectory).sort()) {
      const relativePath = path.join(relativeDirectory, name);
      const absolutePath = path.join(projectRoot, relativePath);
      const stat = fs.lstatSync(absolutePath);
      if (stat.isSymbolicLink()) {
        throw new LabBuildIdentityError(
          'identity_input_symlink',
          `构建身份拒绝符号链接：${normalizeRelative(relativePath)}`,
          { relativePath: normalizeRelative(relativePath) },
        );
      }
      if (stat.isDirectory()) {
        if (!excludeDirectory(normalizeRelative(relativePath))) visit(relativePath);
      } else if (stat.isFile() && predicate(normalizeRelative(relativePath))) {
        found.push(normalizeRelative(relativePath));
      }
    }
  };
  visit(relativeRoot);
  return found.sort();
}

function isExcludedSourceFile(relativePath) {
  if (/\.(?:test|spec)\.[^/]+$/i.test(relativePath)) return true;
  if (/\.(?:bak|deprecated|py[co]|DS_Store)$/i.test(relativePath)) return true;
  return false;
}

function isExcludedSourceDirectory(relativePath) {
  return /(^|\/)(?:__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.venv|venv|node_modules|dist|build|cache|runtime|output)(?:\/|$)/i.test(relativePath);
}

function isNodeSource(relativePath) {
  if (isExcludedSourceFile(relativePath)) return false;
  if (/(^|\/)legacy_features\//.test(relativePath)) return false;
  return /\.(?:[cm]?[jt]sx?|json)$/i.test(relativePath);
}

function isRendererSource(relativePath) {
  if (isExcludedSourceFile(relativePath)) return false;
  if (/(^|\/)legacy_features\//.test(relativePath)) return false;
  return true;
}

function isPythonRuntimeSource(relativePath) {
  if (isExcludedSourceFile(relativePath)) return false;
  return /\.(?:py|json|ya?ml|toml|txt|md|jinja2?|html)$/i.test(relativePath);
}

function isCompiledArtifact(relativePath) {
  if (relativePath.endsWith(`/${LAB_BUILD_IDENTITY_FILENAME}`)) return false;
  if (/\.(?:tsbuildinfo|DS_Store)$/.test(relativePath)) return false;
  return true;
}

function discoverSourceFiles(projectRoot) {
  const predicates = {
    node: isNodeSource,
    renderer: isRendererSource,
    python: isPythonRuntimeSource,
  };
  const sourceFiles = SOURCE_ROOTS.flatMap(({ root, kind }) =>
    walkRegularFiles(projectRoot, root, predicates[kind], isExcludedSourceDirectory),
  );
  return [
    ...new Set([
      ...sourceFiles,
      ...LAUNCHER_SOURCE_FILES,
      ...RUN004_EVIDENCE_SOURCE_FILES,
    ]),
  ].sort();
}

function discoverDependencyFiles(projectRoot) {
  const files = [...REQUIRED_DEPENDENCY_FILES];
  for (const relativeRoot of ['backend', 'cloud_backend']) {
    const dependencyRoot = path.join(projectRoot, relativeRoot);
    if (!fs.existsSync(dependencyRoot)) continue;
    for (const name of fs.readdirSync(dependencyRoot).sort()) {
      if (/^requirements(?:[-_.].+)?\.txt$/i.test(name) || OPTIONAL_DEPENDENCY_FILE_NAMES.has(name)) {
        files.push(normalizeRelative(path.join(relativeRoot, name)));
      }
    }
  }
  for (const name of fs.readdirSync(projectRoot).sort()) {
    if (OPTIONAL_DEPENDENCY_FILE_NAMES.has(name)) files.push(name);
  }
  return [...new Set(files)].sort();
}

function discoverCompiledFiles(projectRoot) {
  return COMPILED_ROOTS.flatMap((root) =>
    walkRegularFiles(projectRoot, root, isCompiledArtifact),
  ).sort();
}

function sha256Buffer(buffer) {
  return createHash('sha256').update(buffer).digest('hex');
}

function entriesForFiles(projectRoot, relativePaths) {
  return relativePaths.map((relativePath) => {
    const normalizedPath = normalizeRelative(relativePath);
    const { absolutePath, stat } = assertRegularFile(projectRoot, normalizedPath);
    const content = fs.readFileSync(absolutePath);
    return {
      path: normalizedPath,
      size: stat.size,
      sha256: sha256Buffer(content),
    };
  }).sort((left, right) => left.path.localeCompare(right.path));
}

function digestEntries(entries) {
  const hash = createHash('sha256');
  for (const entry of entries) {
    hash.update(entry.path);
    hash.update('\0');
    hash.update(String(entry.size));
    hash.update('\0');
    hash.update(entry.sha256);
    hash.update('\n');
  }
  return hash.digest('hex');
}

function category(entries) {
  return {
    digest: digestEntries(entries),
    fileCount: entries.length,
    files: entries,
  };
}

function captureInputs(projectRoot) {
  const source = category(entriesForFiles(projectRoot, discoverSourceFiles(projectRoot)));
  const dependencies = category(entriesForFiles(projectRoot, discoverDependencyFiles(projectRoot)));
  return { source, dependencies };
}

function captureIdentity(projectRoot) {
  const inputs = captureInputs(projectRoot);
  const compiledFiles = discoverCompiledFiles(projectRoot);
  if (compiledFiles.length === 0) {
    throw new LabBuildIdentityError(
      'compiled_artifact_missing',
      '没有找到可冻结的应用编译产物',
    );
  }
  return {
    ...inputs,
    compiled: category(entriesForFiles(projectRoot, compiledFiles)),
  };
}

function receiptCore(identity) {
  return {
    schemaVersion: SCHEMA_VERSION,
    kind: RECEIPT_KIND,
    source: identity.source,
    dependencies: identity.dependencies,
    compiled: identity.compiled,
  };
}

function receiptDigest(core) {
  return sha256Buffer(Buffer.from(JSON.stringify(core), 'utf8'));
}

function identityReceiptPath(projectRoot) {
  return path.join(projectRoot, 'build', LAB_BUILD_IDENTITY_FILENAME);
}

function changedPaths(previous, current) {
  const previousByPath = new Map((previous?.files || []).map((entry) => [entry.path, entry]));
  const currentByPath = new Map((current?.files || []).map((entry) => [entry.path, entry]));
  const paths = new Set([...previousByPath.keys(), ...currentByPath.keys()]);
  return [...paths].filter((relativePath) => {
    const left = previousByPath.get(relativePath);
    const right = currentByPath.get(relativePath);
    return !left || !right || left.size !== right.size || left.sha256 !== right.sha256;
  }).sort();
}

function assertSameCategory(expected, actual, code, label) {
  if (expected?.digest === actual.digest && expected?.fileCount === actual.fileCount) return;
  const changed = changedPaths(expected, actual);
  throw new LabBuildIdentityError(
    code,
    `${label}已漂移，拒绝启动隔离实验室${changed.length ? `：${changed.slice(0, 8).join(', ')}` : ''}`,
    { changedPaths: changed },
  );
}

function parseReceipt(projectRoot) {
  const receiptPath = identityReceiptPath(projectRoot);
  let receiptStat;
  try {
    receiptStat = fs.lstatSync(receiptPath);
  } catch (error) {
    if (error?.code === 'ENOENT') {
      throw new LabBuildIdentityError(
        'identity_receipt_missing',
        `缺少 ${LAB_BUILD_IDENTITY_FILENAME}；必须先执行受控应用构建`,
      );
    }
    throw error;
  }
  if (receiptStat.isSymbolicLink()) {
    throw new LabBuildIdentityError(
      'identity_receipt_symlink',
      '构建身份回执不能是符号链接',
    );
  }
  if (!receiptStat.isFile()) {
    throw new LabBuildIdentityError(
      'identity_receipt_invalid',
      '构建身份回执不是普通文件',
    );
  }
  let raw;
  try {
    raw = fs.readFileSync(receiptPath, 'utf8');
  } catch (error) {
    throw error;
  }
  let receipt;
  try {
    receipt = JSON.parse(raw);
  } catch {
    throw new LabBuildIdentityError('identity_receipt_invalid', '构建身份回执不是有效 JSON');
  }
  if (
    receipt?.schemaVersion !== SCHEMA_VERSION
    || receipt?.kind !== RECEIPT_KIND
    || !receipt?.source
    || !receipt?.dependencies
    || !receipt?.compiled
    || typeof receipt?.receiptDigest !== 'string'
  ) {
    throw new LabBuildIdentityError('identity_receipt_invalid', '构建身份回执结构或版本无效');
  }
  const core = receiptCore(receipt);
  if (receiptDigest(core) !== receipt.receiptDigest) {
    throw new LabBuildIdentityError('identity_receipt_invalid', '构建身份回执已被改写或损坏');
  }
  return receipt;
}

function writeLabBuildIdentityReceipt(projectRoot) {
  const root = path.resolve(projectRoot);
  const identity = captureIdentity(root);
  const core = receiptCore(identity);
  const receipt = { ...core, receiptDigest: receiptDigest(core) };
  const receiptPath = identityReceiptPath(root);
  fs.mkdirSync(path.dirname(receiptPath), { recursive: true });
  const temporaryPath = `${receiptPath}.${process.pid}.tmp`;
  fs.writeFileSync(temporaryPath, `${JSON.stringify(receipt, null, 2)}\n`, { encoding: 'utf8', mode: 0o600 });
  fs.renameSync(temporaryPath, receiptPath);
  fs.chmodSync(receiptPath, 0o444);
  return receipt;
}

export function verifyLabBuildIdentity(projectRoot, options = {}) {
  const root = path.resolve(projectRoot);
  const receipt = parseReceipt(root);
  const current = captureIdentity(root);
  assertSameCategory(receipt.source, current.source, 'source_drift', '应用源码/启动器');
  assertSameCategory(receipt.dependencies, current.dependencies, 'dependency_drift', 'Node/Python 依赖输入');
  assertSameCategory(receipt.compiled, current.compiled, 'compiled_artifact_drift', '应用编译产物');
  if (options.expectedReceiptDigest && options.expectedReceiptDigest !== receipt.receiptDigest) {
    throw new LabBuildIdentityError(
      'identity_changed_during_startup',
      '构建身份在启动等待期间发生变化，拒绝继续',
    );
  }
  return {
    receiptDigest: receipt.receiptDigest,
    sourceDigest: current.source.digest,
    dependencyDigest: current.dependencies.digest,
    compiledDigest: current.compiled.digest,
  };
}

function assertInputsUnchanged(before, after) {
  assertSameCategory(before.source, after.source, 'source_changed_during_build', '应用源码/启动器');
  assertSameCategory(
    before.dependencies,
    after.dependencies,
    'dependency_changed_during_build',
    'Node/Python 依赖输入',
  );
}

function resolveLockedPackageBin(projectRequire, packageName, fallbackSubpath) {
  try {
    return projectRequire.resolve(fallbackSubpath);
  } catch (error) {
    if (error?.code !== 'ERR_PACKAGE_PATH_NOT_EXPORTED') throw error;
  }
  const packageJsonPath = projectRequire.resolve(`${packageName}/package.json`);
  const packageJson = JSON.parse(fs.readFileSync(packageJsonPath, 'utf8'));
  const rawBin = typeof packageJson.bin === 'string'
    ? packageJson.bin
    : packageJson.bin?.[packageName];
  if (!rawBin || typeof rawBin !== 'string') {
    throw new LabBuildIdentityError(
      'build_tool_missing',
      `${packageName} 未声明可执行构建入口，拒绝生成构建身份`,
    );
  }
  return path.join(path.dirname(packageJsonPath), rawBin);
}

export function buildAndRecordLabBuildIdentity(projectRoot) {
  const root = path.resolve(projectRoot);
  const before = captureInputs(root);
  let tscPath;
  let vitePath;
  try {
    const projectRequire = createRequire(path.join(root, 'package.json'));
    tscPath = resolveLockedPackageBin(projectRequire, 'typescript', 'typescript/bin/tsc');
    vitePath = resolveLockedPackageBin(projectRequire, 'vite', 'vite/bin/vite.js');
  } catch {
    throw new LabBuildIdentityError(
      'build_tool_missing',
      '找不到项目锁定的 TypeScript/Vite 构建工具，拒绝生成构建身份',
    );
  }
  const runBuildStep = (code, label, executable, args) => {
    const result = spawnSync(
      process.execPath,
      [executable, ...args],
      { cwd: root, encoding: 'utf8', maxBuffer: 4 * 1024 * 1024 },
    );
    if (!result.error && result.status === 0) return;
    const diagnostic = String(result.stderr || result.stdout || result.error?.message || '')
      .trim()
      .split('\n')
      .slice(-20)
      .join('\n');
    throw new LabBuildIdentityError(
      code,
      `${label}失败，未签发身份回执${diagnostic ? `\n${diagnostic}` : ''}`,
    );
  };
  runBuildStep(
    'main_build_failed',
    '主进程受控构建',
    tscPath,
    ['--build', 'tsconfig.node.json', '--force', '--pretty', 'false'],
  );
  runBuildStep(
    'renderer_typecheck_failed',
    '前台类型检查',
    tscPath,
    ['--noEmit', '--pretty', 'false', '--incremental', 'false', '-p', 'tsconfig.json'],
  );
  runBuildStep('renderer_build_failed', '前台受控构建', vitePath, ['build']);
  const after = captureInputs(root);
  assertInputsUnchanged(before, after);
  const receipt = writeLabBuildIdentityReceipt(root);
  assertInputsUnchanged(before, receipt);
  verifyLabBuildIdentity(root, { expectedReceiptDigest: receipt.receiptDigest });
  return receipt;
}

function printIdentitySummary(identity) {
  process.stdout.write(
    `[lab-build-identity] verified receipt=${identity.receiptDigest.slice(0, 12)} `
      + `source=${identity.sourceDigest.slice(0, 12)} dependencies=${identity.dependencyDigest.slice(0, 12)} `
      + `compiled=${identity.compiledDigest.slice(0, 12)}\n`,
  );
}

const isDirectExecution = process.argv[1]
  && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));

if (isDirectExecution) {
  const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
  const command = process.argv[2];
  try {
    if (command === 'build') {
      buildAndRecordLabBuildIdentity(projectRoot);
      printIdentitySummary(verifyLabBuildIdentity(projectRoot));
    } else if (command === 'verify') {
      printIdentitySummary(verifyLabBuildIdentity(projectRoot));
    } else {
      throw new LabBuildIdentityError(
        'invalid_command',
        '用法：node scripts/lab-build-identity.mjs build|verify',
      );
    }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    process.stderr.write(`[lab-build-identity] ${message}\n`);
    process.exitCode = 1;
  }
}
