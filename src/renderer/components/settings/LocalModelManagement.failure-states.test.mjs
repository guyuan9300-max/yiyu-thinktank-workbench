import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const asr = fs.readFileSync(new URL('./LocalAsrModelPanel.tsx', import.meta.url), 'utf8');
const ollama = fs.readFileSync(new URL('./OllamaQuickPullPanel.tsx', import.meta.url), 'utf8');

test('ASR 与说话人模型状态失败不会永久伪装成加载中', () => {
  assert.match(asr, /const \[statusError, setStatusError\] = useState\(''\)/);
  assert.match(asr, /本地 ASR 模型状态读取失败/);
  assert.match(asr, /说话人分离模型状态读取失败/);
  assert.match(asr, /onClick=\{\(\) => void refresh\(\)\}/);
});

test('Ollama 健康、推荐和拉取状态分别呈现失败并可恢复', () => {
  assert.match(ollama, /const \[healthError, setHealthError\] = useState\(''\)/);
  assert.match(ollama, /const \[recommendedError, setRecommendedError\] = useState\(''\)/);
  assert.match(ollama, /const \[pullStatusError, setPullStatusError\] = useState\(''\)/);
  assert.match(ollama, /onClick=\{\(\) => void refreshHealth\(\)\}/);
});

test('Ollama 取消以 cancelled 回执裁决，且操作中不可重复点击', () => {
  assert.match(ollama, /if \(result\.cancelled\) \{/);
  assert.match(ollama, /当前下载已经结束，没有可取消的任务/);
  assert.match(ollama, /const \[actionPending, setActionPending\] = useState\(false\)/);
  assert.match(ollama, /disabled=\{actionPending\}/);
});

test('共享 ASR 下载管理器按模型身份隔离两张卡片', () => {
  assert.match(asr, /next\.downloadCurrentModel === next\.modelName/);
  assert.match(asr, /const isSenseVoiceDownload = status\.downloadInProgress && status\.downloadCurrentModel === status\.modelName/);
  assert.match(asr, /const isDiarizationDownload = status\.downloadInProgress/);
  assert.match(asr, /另一个语音模型正在下载/);
  assert.match(asr, /if \(result\.started\) setActionMessage/);
});
