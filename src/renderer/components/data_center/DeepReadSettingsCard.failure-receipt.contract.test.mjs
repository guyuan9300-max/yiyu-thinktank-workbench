import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(new URL('./DeepReadSettingsCard.tsx', import.meta.url), 'utf8');

test('手动深读在首条模型任务失败时关闭运行态并显示权威失败原因', () => {
  assert.match(source, /const result = await runLocalAiNow\(true\)/);
  assert.match(
    source,
    /if \(result\.failed > 0\) \{\s*await updateLocalAiSettings\(\{ manualActive: false \}\);/,
  );
  assert.match(source, /`深度解析未能启动：\$\{result\.failure_reason\}`/);
});

test('没有可解析文档时不保留手动运行假状态', () => {
  assert.match(
    source,
    /if \(result\.processed === 0 && result\.skipped === 0\) \{\s*await updateLocalAiSettings\(\{ manualActive: false \}\);/,
  );
  assert.match(source, /当前没有符合条件的待解析文档/);
});
