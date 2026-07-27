import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

import { createRun004DocqaBrowserRuntime } from './cycle004_run004_browser_observer.mjs';
import { createRun004DocqaStageAdapter } from './cycle004_run004_docqa_stage_adapter.mjs';

export const RUN004_LIVE_STAGE_ADAPTER_KIND = 'yiyu.cycle004-run004-live-stage-adapter.v1';

const SHA256_PATTERN = /^[a-f0-9]{64}$/;
const IDENTITY_ENV = Object.freeze({
  source: ['YIYU_E2E_SOURCE_IDENTITY_PATH', 'YIYU_E2E_SOURCE_IDENTITY_SHA256'],
  build: ['YIYU_E2E_BUILD_IDENTITY_PATH', 'YIYU_E2E_BUILD_IDENTITY_SHA256'],
  runtime: ['YIYU_E2E_RUNTIME_IDENTITY_PATH', 'YIYU_E2E_RUNTIME_IDENTITY_SHA256'],
  database: ['YIYU_E2E_DATABASE_IDENTITY_PATH', 'YIYU_E2E_DATABASE_IDENTITY_SHA256'],
});
const ARTIFACT_KINDS = new Set([
  'api-response',
  'database-after',
  'database-before',
  'dom-result-snapshot',
  'screenshot',
  'trace',
]);

function refuse(message) {
  throw new Error(`run004 真实组合适配器拒绝：${message}`);
}

function nonempty(value, label) {
  if (typeof value !== 'string' || !value.trim()) refuse(`${label}必须是非空字符串`);
  return value;
}

function assertPlainDirectory(directory, label) {
  const stat = fs.lstatSync(directory);
  if (!stat.isDirectory() || stat.isSymbolicLink()) refuse(`${label}必须是已存在的普通目录且不能是软链接`);
}

function assertInside(parent, child, label) {
  const relative = path.relative(parent, child);
  if (!relative || relative.startsWith('..') || path.isAbsolute(relative)) {
    refuse(`${label}必须位于证据目录内部且不能等于根目录`);
  }
}

function readIdentityBundle(env) {
  const bundle = {};
  for (const [role, [pathKey, shaKey]] of Object.entries(IDENTITY_ENV)) {
    const identityPath = nonempty(env[pathKey], pathKey);
    if (!path.isAbsolute(identityPath)) refuse(`${pathKey}必须是绝对路径`);
    const expectedHash = nonempty(env[shaKey], shaKey);
    if (!SHA256_PATTERN.test(expectedHash)) refuse(`${shaKey}必须是64位小写SHA-256`);
    bundle[role] = Object.freeze({ path: identityPath, sha256: expectedHash });
  }
  return Object.freeze(bundle);
}

function createExclusiveArtifactSink(config) {
  const evidenceRoot = path.resolve(nonempty(config?.evidenceDir, 'config.evidenceDir'));
  if (!path.isAbsolute(config.evidenceDir)) refuse('config.evidenceDir必须是绝对路径');
  assertPlainDirectory(evidenceRoot, '证据根目录');

  return Object.freeze({
    writeArtifact({ bytes, kind, stageId }) {
      if (!Buffer.isBuffer(bytes) || bytes.length === 0) refuse('证据内容必须是非空Buffer');
      if (!ARTIFACT_KINDS.has(kind)) refuse(`未冻结的证据种类：${kind}`);
      if (!/^DOCQA-LC-S\d{2}-[A-Z0-9-]+$/.test(stageId || '')) refuse('阶段编号不属于冻结DOCQA链');

      const digest = createHash('sha256').update(bytes).digest('hex');
      const stageDirectory = path.resolve(evidenceRoot, stageId);
      assertInside(evidenceRoot, stageDirectory, '阶段证据目录');
      if (!fs.existsSync(stageDirectory)) fs.mkdirSync(stageDirectory, { mode: 0o700 });
      assertPlainDirectory(stageDirectory, '阶段证据目录');

      const artifactPath = path.resolve(stageDirectory, `${kind}.${digest}.evidence`);
      assertInside(evidenceRoot, artifactPath, '证据文件');
      let handle;
      try {
        handle = fs.openSync(artifactPath, 'wx', 0o600);
        fs.writeFileSync(handle, bytes);
        fs.fsyncSync(handle);
      } catch (error) {
        refuse(`证据文件必须首次、独占写入：${error instanceof Error ? error.message : String(error)}`);
      } finally {
        if (handle !== undefined) fs.closeSync(handle);
      }
      return Object.freeze({ path: artifactPath, sha256: digest });
    },
  });
}

let boundConfig = null;
let boundRunStage = null;

export async function runStage(args) {
  if (!args || Array.isArray(args) || typeof args !== 'object') refuse('runStage参数必须是对象');
  if (!args.config || Array.isArray(args.config) || typeof args.config !== 'object') refuse('缺少可信运行config');
  if (boundConfig && boundConfig !== args.config) refuse('同一进程禁止切换实验config');
  if (!boundRunStage) {
    boundConfig = args.config;
    const runtime = createRun004DocqaBrowserRuntime({
      config: boundConfig,
      identityBundle: readIdentityBundle(process.env),
    });
    boundRunStage = createRun004DocqaStageAdapter({
      runtime,
      artifactSink: createExclusiveArtifactSink(boundConfig),
    });
  }
  return boundRunStage(args);
}
