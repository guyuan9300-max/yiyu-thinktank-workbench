import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

function weeklySubmitHandler() {
  const start = app.indexOf('const generateGlobalSummary');
  const end = app.indexOf('const mergeDraftReviewDashboard', start);
  assert.ok(start >= 0 && end > start);
  return app.slice(start, end);
}

test('生成周复盘即使草稿已经保存也始终调用正式提交接口', () => {
  const handler = weeklySubmitHandler();

  assert.match(handler, /const rowsToSubmit = allReviewRows\(\)/);
  assert.match(handler, /const reviewPayload = buildReviewPayload\(undefined, rowsToSubmit\)/);
  assert.match(handler, /await createWeeklyReview\(reviewPayload\)/);
  assert.doesNotMatch(handler, /if \(rowsToSave\.length > 0\)/);
  assert.doesNotMatch(handler, /const rowsToSave = dirtyReviewRows\(\)/);
});

test('正式提交期间的后续编辑不会被错误清成已保存', () => {
  const handler = weeklySubmitHandler();

  assert.match(handler, /const revisionSnapshot = Object\.fromEntries/);
  assert.match(handler, /reviewDraftRevisionRef\.current\[taskId\].*=== revisionSnapshot\[taskId\]/s);
  assert.match(handler, /clearReviewTasksDirty\(unchangedTaskIds\)/);
});

test('任务型复盘不会把云端汇总文本回灌成用户自由笔记', () => {
  const start = app.indexOf('const buildReviewPayload =');
  const end = app.indexOf('const readActionPayloadStrings =', start);
  assert.ok(start >= 0 && end > start);
  const payloadBuilder = app.slice(start, end);

  assert.match(payloadBuilder, /const reuseLegacyReviewNotes = taskEntries\.length === 0/);
  assert.match(
    payloadBuilder,
    /workFreeNote: draftOverride\?\.workFreeNote \?\? \(reuseLegacyReviewNotes \? latestReview\?\.workFreeNote \?\? '' : ''\)/,
  );
  assert.match(
    payloadBuilder,
    /workFreeNote: reuseLegacyReviewNotes \? latestReview\?\.workFreeNote \?\? '' : ''/,
  );
});
