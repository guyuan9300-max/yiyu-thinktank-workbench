import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const viewSource = readFileSync(
  new URL('./IntelligenceStationView.tsx', import.meta.url),
  'utf8',
);
const appSource = readFileSync(new URL('../../App.tsx', import.meta.url), 'utf8');

test('current intelligence station receives workspace topics settings', () => {
  assert.match(viewSource, /topicsSettings: TopicsSettings;/);
  assert.match(appSource, /topicsSettings=\{topicsSettingsState\}/);
  assert.match(
    appSource,
    /operators\.find\(\(operator\) => operator\.id === settingsState\?\.currentOperatorId\)\?\.name/,
  );
  assert.match(
    appSource,
    /if \(activeTab !== 'topics_management'\) return;\s+void loadTopicsSettingsBlock\(\)/,
  );
});

test('unverified intelligence is blocked in both interaction and presentation paths', () => {
  assert.match(
    viewSource,
    /topicsSettings\.requireInsightBeforeActions && item\.verificationStatus !== 'verified'/,
  );
  assert.match(viewSource, /disabled=\{pending \|\| taskBlocked\}/);
  assert.match(viewSource, /taskBlocked \? '待核验' : '转任务'/);
  assert.match(viewSource, /\{!isPending && !isConverted && !isDismissed && \(/);
});

test('empty owner mode means no prefill and requires an explicit valid owner', () => {
  assert.match(
    viewSource,
    /setTaskDraftCacheByItemId\(\(current\) => \(\{ \.\.\.current, \[item\.id\]: response\.draft \}\)\)/,
  );
  assert.match(viewSource, /value=\{taskDraft\.ownerId \|\| ''\}/);
  assert.match(viewSource, /<option value="" disabled>请选择负责人<\/option>/);
  assert.match(viewSource, /if \(!taskDraft\.ownerId\) \{/);
  assert.match(
    viewSource,
    /disabled=\{pendingItemId === taskDraftTarget\.id \|\| !taskDraft\.title\?\.trim\(\) \|\| !taskDraft\.ownerId\}/,
  );
  assert.doesNotMatch(
    viewSource,
    /ownerId: taskDraft\.ownerId \?\? currentOwnerId/,
  );
});

test('settings UI does not advertise retired time and source fields as live controls', () => {
  assert.match(appSource, /抓取设置已迁入实时工作台/);
  assert.match(appSource, /旧版时间窗和来源策略不再作为当前抓取入口/);
  assert.match(appSource, /不预填，由创建人明确选择/);
  assert.doesNotMatch(appSource, /改完立刻影响下一次抓取行为/);
});
