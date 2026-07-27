import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const sourceText = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('客户 DNA 面板必须保留依据当前资料生成候选的真实入口', () => {
  const labelIndex = sourceText.indexOf('依据当前资料生成候选');
  const overlaySource = sourceText.slice(Math.max(0, labelIndex - 3000), labelIndex + 1000);

  assert.notEqual(labelIndex, -1, '未找到客户 DNA 候选生成入口');
  assert.match(overlaySource, /clientOverlayMode === 'dna'/);
  assert.match(overlaySource, /依据当前资料生成候选/);
  assert.match(overlaySource, /handleGenerateClientDnaCandidates\(\)/);
  assert.match(overlaySource, /knowledgeStatus\?\.pendingJobs/);
  assert.match(overlaySource, /knowledgeStatus\?\.runningJobs/);
});

test('客户 DNA 后台任务必须进入实时进度轮询，不能停留在旧失败回执', () => {
  const handlerIndex = sourceText.indexOf('const handleGenerateClientDnaCandidates');
  const handlerEnd = sourceText.indexOf('const handleCreateProjectModule', handlerIndex);
  assert.ok(handlerIndex >= 0 && handlerEnd > handlerIndex, '应存在 DNA 候选生成处理器');
  const handlerSource = sourceText.slice(handlerIndex, handlerEnd);
  assert.match(handlerSource, /setIsImportSubmitting\(true\)/);
  assert.match(handlerSource, /importProgressHoldUntilRef\.current = Date\.now\(\) \+ 10_000/);
  assert.match(handlerSource, /Date\.now\(\) \+ 3_000/);
  assert.match(handlerSource, /refreshWorkspace\(currentClientId\)/);
  assert.match(handlerSource, /setIsImportSubmitting\(false\)/);

  const pollingIndex = sourceText.indexOf('const nextActiveJobs = Math.max(');
  const pollingSource = sourceText.slice(pollingIndex, pollingIndex + 700);
  assert.ok(pollingIndex >= 0, '轮询退出条件必须核对真实任务行');
  assert.match(pollingSource, /progress\.knowledgeJobs/);
  assert.match(pollingSource, /job\.status === 'queued' \|\| job\.status === 'running'/);
});
