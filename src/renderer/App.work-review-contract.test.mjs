import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const appSource = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');
const signalSource = readFileSync(
  new URL('./components/weekly_review/DepartmentSignalsView.tsx', import.meta.url),
  'utf8',
);

test('周复盘保留工作与个人成长两条内容域', () => {
  assert.match(appSource, />\s*工作复盘\s*</);
  assert.match(appSource, /label: '周复盘'/);
  assert.match(appSource, />\s*成长复盘\s*</);
  assert.match(appSource, /useState<'work' \| 'personal'>\(effectiveTaskSettings\.defaultReviewScope\)/);
  assert.match(appSource, /reviewPerspectiveRequiresWorkScope \? 'work' : effectiveTaskSettings\.defaultReviewScope/);
  assert.match(appSource, /reviewScope === 'work' \? '事件复盘' : '成长事项'/);
  assert.match(appSource, /reviewScope === 'work' \? '本周概览' : '成长概览'/);
  assert.doesNotMatch(appSource, /label: '部门信号'/);
  assert.doesNotMatch(appSource, />组织复盘</);
});

test('本周概览使用明确下拉视角并显示复盘覆盖提示', () => {
  assert.match(appSource, /aria-label="本周概览视角"/);
  assert.match(appSource, /\{reviewScope === 'work' \? '本周概览' : '成长概览'\}基于/);
  assert.match(appSource, /条已完成复盘的任务生成/);
  assert.match(appSource, /当前内容主要依据任务记录自动生成/);
});

test('事件复盘始终使用我的视角且不覆盖本周概览的范围选择', () => {
  assert.match(appSource, /activeReviewTab === 'events' \? 'mine' : reviewPerspective/);
  assert.doesNotMatch(
    appSource,
    /if \(tab\.id === 'events'\) \{\s*setReviewPerspective\('mine'\);/,
  );
});

test('成长复盘只允许本人视角，组织和部门视角强制回到工作域', () => {
  assert.match(appSource, /reviewPerspective === 'organization' \|\| reviewPerspective === 'department'/);
  assert.match(appSource, /if \(!reviewPerspectiveRequiresWorkScope\) setReviewScope\('personal'\)/);
  assert.match(appSource, /个人内容不会进入部门或组织视角/);
  assert.match(appSource, /reviewScope === 'work' && reviewPerspective !== 'mine'/);
});

test('切换工作与成长复盘会重新读取权威周数据，任务保存后使已打开的复盘失效', () => {
  assert.match(
    appSource,
    /\}, \[activeTab, taskViewMode, activeReviewTab, reviewPerspective, reviewDepartmentId, reviewScope\]\);/,
  );
  assert.match(
    appSource,
    /if \(reviewDashboard !== null \|\| taskViewMode === 'review'\) \{\s*void loadSelectedReviewBlock\(selectedReviewWeekLabel, \{ skipAi: true \}\);\s*\}/,
  );
});

test('周概览叙述随组织、部门、我的工作视角变化', () => {
  assert.match(appSource, /organization: '组织重点'/);
  assert.match(appSource, /department: '部门重点'/);
  assert.match(appSource, /mine: '我的工作重点'/);
  assert.doesNotMatch(appSource, /scope === 'work' \? '组织重点'/);
});

test('部门信号只呈现可追溯的资源指标而非绩效排行', () => {
  for (const label of [
    '进行中',
    '本周到期',
    '高优先级',
    '逾期',
    '跨部门协作',
    '长期未推进',
  ]) {
    assert.match(signalSource, new RegExp(label));
  }
  assert.match(signalSource, /metricTasks/);
  assert.doesNotMatch(signalSource, /价值产出/);
  assert.doesNotMatch(signalSource, /人力效率/);
  assert.doesNotMatch(signalSource, /横向对比各部门本周经营表现/);
});
