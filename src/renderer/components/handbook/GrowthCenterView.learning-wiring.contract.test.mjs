import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const center = fs.readFileSync(new URL('./GrowthCenterView.tsx', import.meta.url), 'utf8');
const app = fs.readFileSync(new URL('../../App.tsx', import.meta.url), 'utf8');

test('当前成长中心保留学习与沉淀功能入口', () => {
  assert.match(center, /\{ key: 'learning', label: '学习与沉淀' \}/);
  assert.match(center, /activeTab === 'learning'/);
  assert.match(center, /<GrowthHandbookView/);
  assert.match(center, /entries=\{handbookEntries\}/);
  assert.match(center, /onCreateEntry=\{onCreateEntry\}/);
  assert.match(center, /onOpenContext=\{onOpenContext\}/);
});

test('App 把真实手册数据与写入命令接到当前成长中心', () => {
  const start = app.indexOf('growth_handbook: (');
  const end = app.indexOf('plan_workshop:', start);
  assert.ok(start >= 0 && end > start);
  const wiring = app.slice(start, end);

  assert.match(wiring, /handbookEntries=\{handbookEntries\}/);
  assert.match(wiring, /const entry = await createHandbook\(payload\)/);
  assert.match(wiring, /await loadHandbookBlock\(\)/);
  assert.match(wiring, /notifyGrowthRefresh\(\)/);
  assert.match(wiring, /onOpenContext=\{requestGrowthContextJump\}/);
  assert.match(wiring, /onAppendChecklistToTask=\{async \(taskId, phase, checklistItems\) => \{/);
  assert.match(wiring, /const marker = `<!-- growth-learning-checklist:\$\{phase\} -->`/);
  assert.match(wiring, /if \(\(targetTask\.desc \|\| ''\)\.includes\(marker\)\)/);
  assert.match(wiring, /await updateTask\(/);
  assert.match(wiring, /idempotencyKey: `growth-learning-checklist:\$\{taskId\}:\$\{encodeURIComponent\(phase\)\}`/);
  assert.match(wiring, /await loadTaskBlock\(\)/);
});

test('节点清单按钮执行真实写回并诚实报告幂等结果', () => {
  const workbench = fs.readFileSync(new URL('./GrowthLearningWorkbench.tsx', import.meta.url), 'utf8');
  const button = workbench.slice(
    workbench.indexOf("activeTask.recommendationId) {", workbench.indexOf("将以上清单加入当前任务") - 2400),
    workbench.indexOf("      {modalType === 'support'", workbench.indexOf("将以上清单加入当前任务")),
  );
  assert.match(button, /await onAppendChecklistToTask\(/);
  assert.match(button, /result\.applied/);
  assert.match(button, /未重复追加/);
  assert.match(button, /节点清单写入任务失败/);
});
