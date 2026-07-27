#!/usr/bin/env node
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

import {
  createRun004EvidenceLedger,
  createRun004StaticValidationPlan,
  executeRun004FrontendChain,
  loadRun004FrontendDriverConfig,
} from './cycle004_run004_frontend_driver.mjs';

export function buildValidatedRun004FrontendPlan(env = process.env, options = {}) {
  const config = loadRun004FrontendDriverConfig(env, options);
  return createRun004EvidenceLedger(config, options);
}

async function loadHashBoundStageAdapter(env) {
  const adapterPath = env.YIYU_E2E_STAGE_ADAPTER_PATH;
  const expectedHash = env.YIYU_E2E_STAGE_ADAPTER_SHA256;
  if (!adapterPath || !path.isAbsolute(adapterPath)) throw new Error('真实 --run 必须提供绝对路径 YIYU_E2E_STAGE_ADAPTER_PATH');
  if (!/^[a-f0-9]{64}$/.test(expectedHash || '')) throw new Error('真实 --run 必须提供 YIYU_E2E_STAGE_ADAPTER_SHA256');
  const raw = fs.readFileSync(adapterPath);
  const actualHash = createHash('sha256').update(raw).digest('hex');
  if (actualHash !== expectedHash) throw new Error(`阶段适配器摘要漂移：期望 ${expectedHash}，实际 ${actualHash}`);
  const module = await import(`${pathToFileURL(adapterPath).href}?sha256=${actualHash}`);
  if (typeof module.runStage !== 'function') throw new Error('阶段适配器必须导出 runStage 函数');
  return module.runStage;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const mode = process.argv[2];
  if (process.argv.length !== 3 || !['--validate-only', '--dry-run', '--run'].includes(mode)) {
    throw new Error('用法：--validate-only（无许可静态校验）| --dry-run（可选许可绑定但不执行）| --run（可信许可后执行）');
  }
  let result;
  if (mode === '--validate-only') {
    result = createRun004StaticValidationPlan();
  } else if (mode === '--dry-run') {
    result = process.env.YIYU_E2E_PERMIT_PATH
      ? buildValidatedRun004FrontendPlan(process.env)
      : createRun004StaticValidationPlan();
  } else {
    const config = loadRun004FrontendDriverConfig(process.env, { requireTrustedSignature: true });
    const runStage = await loadHashBoundStageAdapter(process.env);
    result = await executeRun004FrontendChain(config, { runStage });
  }
  process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
}
