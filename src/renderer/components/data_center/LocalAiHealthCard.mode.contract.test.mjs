import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(
  new URL('./LocalAiHealthCard.tsx', import.meta.url),
  'utf8',
);

test('health card names online and local execution modes truthfully', () => {
  assert.match(
    source,
    /health\.parse_model_mode === 'local' \? '本地 AI 加速' : '线上解析运行条件'/,
  );
  assert.match(
    source,
    /health\.ollama_required[\s\S]*health\.ollama_reachable[\s\S]*线上模式不需要/,
  );
  assert.doesNotMatch(source, /alert\(`本地推理触发：/);
  assert.match(source, /alert\(`后台解析触发：/);
});
