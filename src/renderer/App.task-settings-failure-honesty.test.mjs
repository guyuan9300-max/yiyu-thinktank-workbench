import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('任务设置草稿只在未编辑时跟随后端状态，保存失败不被后台刷新覆盖', () => {
  assert.match(app, /const \[isTaskSettingsDraftDirty, setIsTaskSettingsDraftDirty\] = useState\(false\)/);
  assert.match(
    app,
    /useEffect\(\(\) => \{\s+if \(!isTaskSettingsDraftDirty\) \{\s+setTaskSettingsDraft\(effectiveTaskSettings\)/,
  );
  assert.match(app, /\}, \[effectiveTaskSettings, isTaskSettingsDraftDirty\]\)/);
  assert.match(app, /setIsTaskSettingsDraftDirty\(false\);\s+\}, \[workspacesState\?\.activeSandboxId\]\)/);
});

test('所有可编辑任务默认项都会标记草稿为脏，只有成功回执后清理', () => {
  const settingsStart = app.indexOf('const handleSaveTaskSettings');
  const nextHandler = app.indexOf('const handleChangeOrgModelDraft', settingsStart);
  assert.ok(settingsStart >= 0 && nextHandler > settingsStart);
  const saveHandler = app.slice(settingsStart, nextHandler);

  assert.ok(saveHandler.indexOf('await updateTaskSettings') < saveHandler.indexOf('setIsTaskSettingsDraftDirty(false)'));
  assert.match(saveHandler, /setTaskSettingsDraft\(next\)/);
  const failureBranch = saveHandler.slice(saveHandler.indexOf('} catch (error)'));
  assert.doesNotMatch(failureBranch, /setTaskSettingsDraft|setIsTaskSettingsDraftDirty\(false\)/);

  const taskSectionStart = app.indexOf('const renderTasksSection');
  const topicsSectionStart = app.indexOf('const renderTopicsSection', taskSectionStart);
  const taskSection = app.slice(taskSectionStart, topicsSectionStart);
  assert.equal(
    (taskSection.match(/setIsTaskSettingsDraftDirty\(true\)/g) || []).length,
    4,
    'default list, priority, date and assignee policy must all preserve dirty drafts',
  );
});

test('保存回执使更早发起的设置读取失效，旧 GET 不覆盖新默认值', () => {
  const loaderStart = app.indexOf('async function loadTaskSettingsBlock');
  const nextLoader = app.indexOf('async function loadOrgModelBlock', loaderStart);
  assert.ok(loaderStart >= 0 && nextLoader > loaderStart);
  const loader = app.slice(loaderStart, nextLoader);
  assert.match(loader, /const requestSequence = \+\+taskSettingsRequestSequenceRef\.current/);
  assert.match(loader, /requestSequence === taskSettingsRequestSequenceRef\.current/);

  const saveStart = app.indexOf('const handleSaveTaskSettings');
  const saveEnd = app.indexOf('const handleChangeOrgModelDraft', saveStart);
  const save = app.slice(saveStart, saveEnd);
  assert.ok(
    save.indexOf('await updateTaskSettings') < save.indexOf('taskSettingsRequestSequenceRef.current += 1'),
  );
  assert.ok(
    save.indexOf('taskSettingsRequestSequenceRef.current += 1') < save.indexOf('setTaskSettingsState(next)'),
  );
});

test('全局新建任务保留已保存的默认优先级与日期策略', () => {
  assert.match(
    app,
    /const hasPriorityInferenceInput = Boolean\(editingTask\.title\.trim\(\) \|\| editingTask\.desc\.trim\(\)\)/,
  );
  assert.match(
    app,
    /const nextPriority = !editingTask\.priorityTouched && hasPriorityInferenceInput/,
  );

  const taskHeaderStart = app.indexOf('顶部“新建任务”是全局入口');
  assert.ok(taskHeaderStart >= 0);
  const headerWindow = app.slice(taskHeaderStart, taskHeaderStart + 420);
  assert.match(headerWindow, /resetTaskDraft\(\)/);
  assert.doesNotMatch(headerWindow, /taskSelectedDate|presetDueDate/);

  assert.match(
    app,
    /openTaskEditor\(undefined, dueDateOnly \|\| undefined\)/,
    '日历/来源明确给出日期的入口仍应保留显式日期',
  );
});

test('本机草稿不伪造负责人，设置与任务编辑器都明确组织身份边界', () => {
  assert.match(
    app,
    /disabled=\{!canEditBusinessSettings \|\| !taskWriteSessionUser\}/,
  );
  assert.match(
    app,
    /本机草稿没有组织成员身份，负责人会留空；连接组织后才按这项设置自动指派。/,
  );
  assert.match(
    app,
    /\{taskWriteSessionUser \? '点击选择负责人' : '本机草稿不写入组织负责人'\}/,
  );
  assert.match(
    app,
    /\{taskWriteSessionUser \? '点击选择协作者' : '连接组织后可添加协作者'\}/,
  );
});

test('任务子视图从实时桥接身份派生写入用户，登录后不会沿用启动时的本机草稿闭包', () => {
  const tasksViewStart = app.indexOf('const TasksView = useMemo(() => function TasksView()');
  const tasksViewEnd = app.indexOf('const buildDefaultCollaborators', tasksViewStart);
  assert.ok(tasksViewStart >= 0 && tasksViewEnd > tasksViewStart);
  const identityBridge = app.slice(tasksViewStart, tasksViewEnd);

  assert.match(identityBridge, /currentSessionUser,/);
  assert.match(
    identityBridge,
    /const taskWriteSessionUser = isLocalDraftSessionUser\(currentSessionUser\)\s+\? null\s+: currentSessionUser;/,
  );
});
