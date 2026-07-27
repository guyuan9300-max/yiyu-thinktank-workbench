import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(new URL('./FeedbackSection.tsx', import.meta.url), 'utf8');

test('提交失败保留表单草稿并恢复显式重试入口', () => {
  const handlerStart = source.indexOf('const handleSubmit = async () =>');
  const messageStart = source.indexOf('const submitMessage', handlerStart);
  assert.ok(handlerStart >= 0 && messageStart > handlerStart);
  const handler = source.slice(handlerStart, messageStart);

  assert.match(handler, /const cleanTitle = title\.trim\(\)/);
  assert.match(handler, /setSubmitState\('submitting'\)/);
  assert.match(handler, /setSubmitError\(message\)/);
  assert.match(handler, /setSubmitState\('idle'\)/);
  assert.doesNotMatch(
    handler.slice(handler.indexOf('} catch (error)')),
    /setTitle\(|setDescription\(|resetForm\(/,
  );
});

test('提交回执直接进入本地列表，不因打开列表重复触发 GET 与 outbox 重试', () => {
  const handlerStart = source.indexOf('const handleSubmit = async () =>');
  const messageStart = source.indexOf('const submitMessage', handlerStart);
  const handler = source.slice(handlerStart, messageStart);

  assert.match(handler, /setFeedbackItems\(\(previous\) =>/);
  assert.match(handler, /response\.record/);
  assert.match(handler, /setListOpen\(true\)/);
  assert.doesNotMatch(handler, /await loadFeedback\(\)/);
});

test('待发送状态和中央不可用状态不会伪装成已提交或空列表', () => {
  assert.match(source, /if \(item\.queued\) return \{ text: '待联网提交'/);
  assert.match(source, /中央反馈后台暂不可用，已显示本地待发送反馈。/);
  assert.match(source, /上次提交未成功，联网后会自动重试。/);
  assert.match(source, /retrySoftwareFeedback\(localOutboxId\)/);
  assert.match(source, /'立即重试'/);
  assert.match(source, /feedbackError \? <p/);
});
