#!/usr/bin/env node

import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const LAB_DATABASE_TEMPLATE_SHA_ENV = 'YIYU_LAB_DATABASE_TEMPLATE_SHA256';
export const LAB_DATABASE_TEMPLATE_SIZE_ENV = 'YIYU_LAB_DATABASE_TEMPLATE_SIZE';
export const LAB_DATABASE_TEMPLATE_IDENTITY_PATH_ENV = 'YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_PATH';
export const LAB_DATABASE_TEMPLATE_IDENTITY_SHA_ENV = 'YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_SHA256';
export const TEMPLATE_DATABASE_RELATIVE_PATH = 'database/app.db';
export const TEMPLATE_IDENTITY_RELATIVE_PATH = 'database/template-identity.json';
export const TEMPLATE_IDENTITY_KIND = 'yiyu.run004-schema-only-database-template.v1';

const RUN004_FIXTURE_PATHS = Object.freeze([
  'v1/同名验证资料.txt',
  'v2/同名验证资料.txt',
  TEMPLATE_DATABASE_RELATIVE_PATH,
  TEMPLATE_IDENTITY_RELATIVE_PATH,
]);
const IDENTITY_KEYS = Object.freeze([
  'bootstrapRowCount', 'bootstrapRowDigest', 'businessRowCount', 'createdAt',
  'databaseRelativePath', 'databaseSchemaVersion', 'databaseSha256', 'databaseSize', 'encoding',
  'indexCount', 'kind', 'pageCount', 'pageSize', 'quickCheck', 'schemaDigest',
  'schemaObjectCount', 'schemaVersion', 'schemaWritePolicy', 'tableCount',
  'triggerCount', 'viewCount',
]);

export class LabDatabaseTemplateError extends Error {
  constructor(code, message) {
    super(message);
    this.name = 'LabDatabaseTemplateError';
    this.code = code;
  }
}

const fail = (code, message) => {
  throw new LabDatabaseTemplateError(code, message);
};
const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');
const canonicalJson = (value) => `${JSON.stringify(value, null, 2)}\n`;

function exactKeys(value, keys, label) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) fail('INVALID_OBJECT', `${label}必须是对象`);
  if (JSON.stringify(Object.keys(value).sort()) !== JSON.stringify([...keys].sort())) {
    fail('FIELD_DRIFT', `${label}字段集合不属于固定合同`);
  }
}

function regularFile(target, label, { readonly = false } = {}) {
  let stat;
  try { stat = fs.lstatSync(target); } catch { fail('MISSING_FILE', `${label}不存在`); }
  if (!stat.isFile() || stat.isSymbolicLink()) fail('UNSAFE_FILE', `${label}必须是普通文件且不得为软链接`);
  if (readonly && (stat.mode & 0o222) !== 0) fail('MUTABLE_FILE', `${label}必须冻结为只读`);
  return stat;
}

function safeInside(root, relative, label) {
  if (!relative || path.isAbsolute(relative) || relative.split(/[\\/]/u).includes('..') || relative.includes('\\')) {
    fail('UNSAFE_PATH', `${label}不是规范相对路径`);
  }
  const target = path.resolve(root, relative);
  const remainder = path.relative(root, target);
  if (!remainder || remainder.startsWith('..') || path.isAbsolute(remainder)) fail('PATH_ESCAPE', `${label}越出根目录`);
  return target;
}

function readTemplateIdentity(root, { readonly = true } = {}) {
  const identityPath = safeInside(root, TEMPLATE_IDENTITY_RELATIVE_PATH, '模板身份路径');
  const databasePath = safeInside(root, TEMPLATE_DATABASE_RELATIVE_PATH, '模板数据库路径');
  const identityStat = regularFile(identityPath, '模板身份', { readonly });
  const databaseStat = regularFile(databasePath, '模板数据库', { readonly });
  const identityRaw = fs.readFileSync(identityPath);
  let identity;
  try { identity = JSON.parse(identityRaw); } catch { fail('INVALID_IDENTITY', '模板身份不是有效 JSON'); }
  exactKeys(identity, IDENTITY_KEYS, '模板身份');
  if (
    identity.kind !== TEMPLATE_IDENTITY_KIND
    || identity.schemaVersion !== 1
    || identity.databaseRelativePath !== TEMPLATE_DATABASE_RELATIVE_PATH
    || identity.schemaWritePolicy !== 'OFFLINE_BOOTSTRAP_ONLY_RUNTIME_VERIFY_ONLY'
    || identity.businessRowCount !== 0
    || identity.quickCheck?.length !== 1
    || identity.quickCheck[0] !== 'ok'
    || !/^[a-f0-9]{64}$/.test(identity.databaseSha256 || '')
    || !/^[a-f0-9]{64}$/.test(identity.schemaDigest || '')
    || !/^[a-f0-9]{64}$/.test(identity.bootstrapRowDigest || '')
  ) {
    fail('INVALID_IDENTITY', '模板身份没有闭合 Schema-only / verify-only 合同');
  }
  const databaseRaw = fs.readFileSync(databasePath);
  if (databaseRaw.length !== identity.databaseSize || databaseStat.size !== identity.databaseSize
    || sha256(databaseRaw) !== identity.databaseSha256) {
    fail('DATABASE_DRIFT', '模板数据库字节与模板身份不一致');
  }
  return {
    root: fs.realpathSync(root),
    databasePath: fs.realpathSync(databasePath),
    databaseSha256: identity.databaseSha256,
    databaseSize: identity.databaseSize,
    identityPath: fs.realpathSync(identityPath),
    identitySha256: sha256(identityRaw),
    identitySize: identityStat.size,
    identity,
  };
}

function readFixtureManifest(root, manifestPath) {
  const stat = regularFile(manifestPath, '合成夹具清单', { readonly: true });
  const raw = fs.readFileSync(manifestPath);
  let manifest;
  try { manifest = JSON.parse(raw); } catch { fail('INVALID_MANIFEST', '合成夹具清单不是有效 JSON'); }
  exactKeys(manifest, ['files', 'kind', 'schemaVersion'], '合成夹具清单');
  if (manifest.kind !== 'yiyu.synthetic-fixture-manifest.v1' || manifest.schemaVersion !== 1 || !Array.isArray(manifest.files)) {
    fail('INVALID_MANIFEST', '合成夹具清单版本无效');
  }
  const relativeManifest = path.relative(root, fs.realpathSync(manifestPath));
  if (!relativeManifest || relativeManifest.startsWith('..') || path.isAbsolute(relativeManifest)) {
    fail('MANIFEST_ESCAPE', '合成夹具清单不在夹具根目录内');
  }
  return { stat, raw, manifest };
}

export function validateRun004DatabaseFixtureBundle(rootValue, manifestPathValue = path.join(rootValue, 'manifest.json')) {
  const root = fs.realpathSync(path.resolve(rootValue));
  const manifestPath = path.resolve(manifestPathValue);
  const { raw, manifest } = readFixtureManifest(root, manifestPath);
  const actualPaths = manifest.files.map((entry) => entry?.relativePath);
  if (JSON.stringify(actualPaths) !== JSON.stringify(RUN004_FIXTURE_PATHS)) {
    fail('FIXTURE_PATH_DRIFT', '运行夹具清单必须精确包含 V1、V2、数据库和模板身份');
  }
  for (const entry of manifest.files) {
    exactKeys(entry, ['relativePath', 'sha256', 'size'], '合成夹具条目');
    const target = safeInside(root, entry.relativePath, '合成夹具条目');
    const stat = regularFile(target, `合成夹具 ${entry.relativePath}`, { readonly: true });
    const bytes = fs.readFileSync(target);
    if (stat.size !== entry.size || bytes.length !== entry.size || sha256(bytes) !== entry.sha256) {
      fail('FIXTURE_DRIFT', `合成夹具 ${entry.relativePath} 与清单不一致`);
    }
  }
  const template = readTemplateIdentity(root);
  if (
    manifest.files[2].sha256 !== template.databaseSha256
    || manifest.files[2].size !== template.databaseSize
    || manifest.files[3].sha256 !== template.identitySha256
    || manifest.files[3].size !== template.identitySize
  ) {
    fail('TEMPLATE_MANIFEST_DRIFT', '模板数据库或身份没有被夹具清单精确绑定');
  }
  return Object.freeze({
    status: 'PASS_RUN004_DATABASE_FIXTURE_BUNDLE',
    root,
    manifestPath: fs.realpathSync(manifestPath),
    manifestSha256: sha256(raw),
    template,
  });
}

export function createRun004DatabaseFixtureBundle({
  documentFixtureRoot,
  databaseTemplateRoot,
  targetRoot,
}) {
  const sourceDocumentRoot = fs.realpathSync(path.resolve(documentFixtureRoot));
  const templateRoot = fs.realpathSync(path.resolve(databaseTemplateRoot));
  const target = path.resolve(targetRoot);
  if (fs.existsSync(target) && fs.readdirSync(target).length > 0) fail('NONEMPTY_TARGET', '运行夹具目标必须不存在或为空');
  fs.mkdirSync(target, { recursive: true, mode: 0o700 });
  const sourceManifestPath = path.join(sourceDocumentRoot, 'manifest.json');
  const sourceManifest = readFixtureManifest(sourceDocumentRoot, sourceManifestPath).manifest;
  if (
    sourceManifest.files.length !== 2
    || JSON.stringify(sourceManifest.files.map((entry) => entry.relativePath))
      !== JSON.stringify(RUN004_FIXTURE_PATHS.slice(0, 2))
  ) {
    fail('DOCUMENT_FIXTURE_DRIFT', '文档夹具不是冻结的 run004 V1/V2 清单');
  }
  const template = readTemplateIdentity(templateRoot);
  const sources = [
    ...sourceManifest.files.map((entry) => ({
      relativePath: entry.relativePath,
      source: safeInside(sourceDocumentRoot, entry.relativePath, '文档夹具路径'),
      sha256: entry.sha256,
      size: entry.size,
    })),
    {
      relativePath: TEMPLATE_DATABASE_RELATIVE_PATH,
      source: template.databasePath,
      sha256: template.databaseSha256,
      size: template.databaseSize,
    },
    {
      relativePath: TEMPLATE_IDENTITY_RELATIVE_PATH,
      source: template.identityPath,
      sha256: template.identitySha256,
      size: template.identitySize,
    },
  ];
  for (const item of sources) {
    const destination = safeInside(target, item.relativePath, '运行夹具目标路径');
    fs.mkdirSync(path.dirname(destination), { recursive: true, mode: 0o700 });
    fs.copyFileSync(item.source, destination, fs.constants.COPYFILE_EXCL);
    fs.chmodSync(destination, 0o444);
  }
  const manifest = {
    files: sources.map(({ relativePath, sha256: digest, size }) => ({ relativePath, sha256: digest, size })),
    kind: 'yiyu.synthetic-fixture-manifest.v1',
    schemaVersion: 1,
  };
  const manifestPath = path.join(target, 'manifest.json');
  fs.writeFileSync(manifestPath, canonicalJson(manifest), { encoding: 'utf8', mode: 0o444, flag: 'wx' });
  fs.chmodSync(manifestPath, 0o444);
  return validateRun004DatabaseFixtureBundle(target, manifestPath);
}

function fsyncFile(target) {
  const descriptor = fs.openSync(target, 'r');
  try { fs.fsyncSync(descriptor); } finally { fs.closeSync(descriptor); }
}

export function installSignedLabDatabaseTemplate(loadedPermit, env = process.env) {
  const permit = loadedPermit?.permit;
  if (!permit || permit.experimentId !== 'cycle004-run004' || permit.runNamespace !== 'cycle004_run004') {
    fail('INVALID_PERMIT', '数据库模板只能由已验证的 run004 许可安装');
  }
  const bundle = validateRun004DatabaseFixtureBundle(
    permit.syntheticFixtureRoot,
    permit.syntheticFixtureManifestPath,
  );
  if (bundle.manifestSha256 !== permit.syntheticFixtureManifestSha256) {
    fail('PERMIT_FIXTURE_DRIFT', '许可没有绑定当前数据库运行夹具清单');
  }
  const workbench = fs.realpathSync(permit.workbenchDataDir);
  if (fs.readdirSync(workbench).length !== 0) fail('WORKBENCH_NOT_EMPTY', '模板安装前工作台目录必须为空');
  const destination = path.join(workbench, 'app.db');
  fs.copyFileSync(bundle.template.databasePath, destination, fs.constants.COPYFILE_EXCL);
  fs.chmodSync(destination, 0o600);
  fsyncFile(destination);
  fsyncFile(workbench);
  const copied = fs.readFileSync(destination);
  if (copied.length !== bundle.template.databaseSize || sha256(copied) !== bundle.template.databaseSha256) {
    fail('INSTALL_DRIFT', '安装后的 app.db 不是签名模板的精确字节副本');
  }
  env[LAB_DATABASE_TEMPLATE_SHA_ENV] = bundle.template.databaseSha256;
  env[LAB_DATABASE_TEMPLATE_SIZE_ENV] = String(bundle.template.databaseSize);
  env[LAB_DATABASE_TEMPLATE_IDENTITY_PATH_ENV] = bundle.template.identityPath;
  env[LAB_DATABASE_TEMPLATE_IDENTITY_SHA_ENV] = bundle.template.identitySha256;
  return Object.freeze({
    status: 'INSTALLED_SIGNED_SCHEMA_ONLY_TEMPLATE',
    databasePath: destination,
    databaseSha256: bundle.template.databaseSha256,
    databaseSize: bundle.template.databaseSize,
    identityPath: bundle.template.identityPath,
    identitySha256: bundle.template.identitySha256,
    fixtureManifestSha256: bundle.manifestSha256,
  });
}

const mainPath = process.argv[1] ? path.resolve(process.argv[1]) : '';
if (mainPath === fileURLToPath(import.meta.url)) {
  const [action, first, second, third] = process.argv.slice(2);
  try {
    if (action === 'bundle' && first && second && third) {
      console.log(JSON.stringify(createRun004DatabaseFixtureBundle({
        documentFixtureRoot: first,
        databaseTemplateRoot: second,
        targetRoot: third,
      }), null, 2));
    } else if (action === 'verify' && first) {
      console.log(JSON.stringify(validateRun004DatabaseFixtureBundle(first, second), null, 2));
    } else {
      fail('USAGE', '用法：lab-database-template.mjs bundle <文档夹具根> <数据库模板根> <目标根> | verify <运行夹具根> [manifest]');
    }
  } catch (error) {
    console.error(JSON.stringify({ status: 'FAIL', code: error.code || 'UNEXPECTED', error: error.message }));
    process.exitCode = 1;
  }
}
