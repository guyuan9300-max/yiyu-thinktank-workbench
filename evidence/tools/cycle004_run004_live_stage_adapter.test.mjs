import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';

const adapterPath = path.resolve('evidence/tools/cycle004_run004_live_stage_adapter.mjs');

test('真实组合根只导出固定runStage并接入浏览器观察器和阶段适配器', () => {
  const source = fs.readFileSync(adapterPath, 'utf8');
  assert.match(source, /createRun004DocqaBrowserRuntime/);
  assert.match(source, /createRun004DocqaStageAdapter/);
  assert.match(source, /export async function runStage/);
  assert.doesNotMatch(source, /ForTest|testOnlyAllow|browserFactory|fetchImpl|WebSocketImpl/);
});

test('真实组合根要求四类身份路径和摘要且不提供默认回退', () => {
  const source = fs.readFileSync(adapterPath, 'utf8');
  for (const role of ['SOURCE', 'BUILD', 'RUNTIME', 'DATABASE']) {
    assert.match(source, new RegExp(`YIYU_E2E_${role}_IDENTITY_PATH`));
    assert.match(source, new RegExp(`YIYU_E2E_${role}_IDENTITY_SHA256`));
  }
  assert.doesNotMatch(source, /4174|47831|candidate-runtime-20260720/);
});

test('证据只允许独占写入隔离证据目录，不能覆盖既有证据', () => {
  const source = fs.readFileSync(adapterPath, 'utf8');
  assert.match(source, /fs\.openSync\(artifactPath, 'wx', 0o600\)/);
  assert.match(source, /assertInside\(evidenceRoot, artifactPath/);
  assert.doesNotMatch(source, /writeFileSync\(artifactPath/);
});
