import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const appUrl = new URL('./App.tsx', import.meta.url);
const sourceText = readFileSync(appUrl, 'utf8');

test('任务列表和日历共用受权限保护的详情侧栏入口', () => {
  assert.match(sourceText, /import \{ TaskDetailDrawer \} from '\.\/components\/tasks\/TaskDetailDrawer'/);
  assert.match(sourceText, /const \[taskDetailTaskId, setTaskDetailTaskId\] = useState<string \| null>\(null\)/);
  assert.match(sourceText, /const \[taskDetailTab, setTaskDetailTab\] = useState<TaskDetailTab>\('overview'\)/);
  assert.match(sourceText, /const openTaskDetail = \(task\?: Task\) =>/);
  assert.match(sourceText, /viewerCapabilities\?\.includes\('readDetail'\)/);
  assert.match(sourceText, /onOpenTask=\{\(taskId\) => openTaskDetail/);
  assert.match(sourceText, /canReadDetail:\s*card\.canReadDetail/);
  assert.match(sourceText, /onOpenTaskDetail=\{openTaskDetail\}/);
  assert.match(sourceText, /<TaskDetailDrawer[\s\S]*?task=\{taskDetailTask\}/);
  assert.match(sourceText, /onOpenAttachment=\{handleOpenTaskDetailAttachment\}/);
  assert.match(sourceText, /onEdit=\{taskDetailCanEdit \? handleEditTaskFromDetail : undefined\}/);
});

test('任务卡事件线不显示历史或未匹配技术兜底', () => {
  assert.doesNotMatch(sourceText, /历史／未匹配事件线/);
  assert.match(
    sourceText,
    /buildTaskListCardModel\(task, now, availableTaskProjects, availableTaskEventLines\)/,
  );
});

test('详情与编辑入口按需请求完整任务并丢弃迟到响应', () => {
  assert.match(sourceText, /getTaskDetail,/);
  assert.match(sourceText, /mergeTaskDetailWithLatestSummary/);
  assert.match(sourceText, /const \[hydratedTaskDetail, setHydratedTaskDetail\] = useState<Task \| null>\(null\)/);
  assert.match(sourceText, /const taskDetailRequestSequenceRef = useRef\(0\)/);
  assert.match(sourceText, /const taskEditorRequestSequenceRef = useRef\(0\)/);
  assert.match(sourceText, /void getTaskDetail\(task\.id\)/);
  assert.match(sourceText, /requestSequence !== taskDetailRequestSequenceRef\.current/);
  assert.match(sourceText, /requestSequence !== taskEditorRequestSequenceRef\.current/);
  assert.match(sourceText, /taskEditorRequestSequenceRef\.current \+= 1;[\s\S]*?const requestSequence = \+\+taskDetailRequestSequenceRef\.current/);
  assert.match(sourceText, /taskDetailRequestSequenceRef\.current \+= 1;[\s\S]*?if \(!task\)/);
  assert.match(sourceText, /setTaskDetailTaskId\(null\);[\s\S]*?setHydratedTaskDetail\(null\);[\s\S]*?flash\('error'/);
  assert.match(sourceText, /detailHydrated: true/);
});
