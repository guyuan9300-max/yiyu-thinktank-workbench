import assert from 'node:assert/strict';
import test from 'node:test';

import React, { type ReactElement, type ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

import { TaskDetailDrawer, type TaskDetailDrawerProps } from './TaskDetailDrawer.js';
import { buildTaskDetailPresentation } from './TaskDetailPresentation.js';
import type { Task } from '../../../shared/types.js';

function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    id: 'task-1',
    title: '准备董事会材料',
    desc: '汇总本季度关键进展与风险。',
    status: 'doing',
    priority: 'high',
    listId: 'legacy-list',
    listName: 'Legacy inbox',
    listColor: '#7C3AED',
    ddl: '旧状态',
    scheduledStartAt: '2026-07-21T09:30:00',
    scheduledEndAt: '2026-07-21T10:30:00',
    clientId: 'project-1',
    clientName: '北区增长计划',
    eventLineId: 'stale-event-line',
    eventLineName: '失效事件线快照',
    ownerId: 'owner-1',
    ownerName: '顾源源',
    sourceType: 'batch_import',
    currentBlocker: '财务口径尚未确认',
    nextAction: '周五前完成数据复核',
    recentDecision: '先使用审计后口径',
    note: '已和财务负责人对齐一次。',
    evidenceCount: 1,
    tags: [],
    attachments: [
      {
        id: 'attachment-1',
        taskId: 'task-1',
        clientId: 'project-1',
        title: '董事会材料初稿.docx',
        summary: '包含季度数据和风险提示。',
        path: '/tmp/board.docx',
        kind: 'document',
        source: 'local',
        sizeBytes: 1536,
        createdAt: '2026-07-18T08:00:00',
      },
    ],
    collaborators: [
      {
        userId: 'owner-1',
        fullName: '顾源源',
        email: 'owner@example.com',
        orderIndex: 0,
        isOwner: true,
        inboxStatus: 'accepted',
      },
      {
        userId: 'member-1',
        fullName: '林清',
        email: 'member@example.com',
        orderIndex: 1,
        isOwner: false,
        inboxStatus: 'accepted',
      },
    ],
    collaborationSummary: {},
    createdAt: '2026-07-15T08:00:00',
    updatedAt: '2026-07-18T08:00:00',
    ...overrides,
  };
}

function defaultProps(overrides: Partial<TaskDetailDrawerProps> = {}): TaskDetailDrawerProps {
  return {
    task: makeTask(),
    permissions: { readDetail: true, edit: true },
    activeTab: 'overview',
    project: { id: 'confirmed-project-1', label: '董事会项目' },
    eventLine: { id: 'event-line-1', label: '董事会筹备' },
    records: [
      {
        id: 'record-1',
        title: '完成第一轮材料核对',
        detail: '数据团队已确认经营指标。',
        actorName: '林清',
        createdAt: '2026-07-18T10:00:00',
      },
    ],
    onTabChange: () => undefined,
    onClose: () => undefined,
    onOpenAttachment: () => undefined,
    onEdit: () => undefined,
    ...overrides,
  };
}

function findElements(
  node: ReactNode,
  predicate: (element: ReactElement<Record<string, unknown>>) => boolean,
  matches: ReactElement<Record<string, unknown>>[] = [],
): ReactElement<Record<string, unknown>>[] {
  if (Array.isArray(node)) {
    node.forEach((child) => findElements(child, predicate, matches));
    return matches;
  }
  if (!React.isValidElement(node)) return matches;
  const element = node as ReactElement<Record<string, unknown>>;
  if (predicate(element)) matches.push(element);
  findElements(element.props.children as ReactNode, predicate, matches);
  return matches;
}

function elementByAriaLabel(tree: ReactNode, label: string) {
  const matches = findElements(tree, (element) => element.props['aria-label'] === label);
  assert.equal(matches.length, 1, `应当存在唯一的 aria-label=${label} 元素`);
  return matches[0];
}

test('没有 readDetail 权限时完全不渲染侧栏及任务内容', () => {
  const props = defaultProps({ permissions: { readDetail: false, edit: true } });

  assert.equal(TaskDetailDrawer(defaultProps({ task: null })), null);
  assert.equal(TaskDetailDrawer(props), null);
  assert.equal(renderToStaticMarkup(React.createElement(TaskDetailDrawer, props)), '');
});

test('概览将显式项目、业务归属和有效事件线作为三种独立关系展示', () => {
  const markup = renderToStaticMarkup(React.createElement(TaskDetailDrawer, defaultProps()));

  assert.match(markup, /准备董事会材料/);
  assert.match(markup, /汇总本季度关键进展与风险/);
  assert.match(markup, /2026-07-21/);
  assert.match(markup, /09:30-10:30/);
  assert.match(markup, /顾源源/);
  assert.match(markup, /林清/);
  assert.match(markup, /项目 · 董事会项目/);
  assert.match(markup, /业务归属 · 北区增长计划/);
  assert.match(markup, /事件线 · 董事会筹备/);
  assert.match(markup, /高优先级/);
  assert.match(markup, /财务口径尚未确认/);
  assert.match(markup, /完成第一轮材料核对/);
  assert.doesNotMatch(markup, /Legacy inbox/);
  assert.doesNotMatch(markup, /batch_import/);
  assert.doesNotMatch(markup, /失效事件线快照/);
});

test('没有显式 project 时绝不把 client 字段命名为项目', () => {
  const markup = renderToStaticMarkup(React.createElement(TaskDetailDrawer, defaultProps({
    project: null,
  })));

  assert.match(markup, /业务归属 · 北区增长计划/);
  assert.doesNotMatch(markup, /项目 · 北区增长计划/);
  assert.doesNotMatch(markup, /董事会项目/);
});

test('关闭、切换附件页、编辑和打开附件均交给受控回调', () => {
  let closed = 0;
  let edited = 0;
  let selectedTab = '';
  let openedAttachmentId = '';
  const props = defaultProps({
    activeTab: 'attachments',
    onClose: () => { closed += 1; },
    onEdit: () => { edited += 1; },
    onTabChange: (tab) => { selectedTab = tab; },
    onOpenAttachment: (attachment) => { openedAttachmentId = attachment.id; },
  });
  const tree = TaskDetailDrawer(props);

  (elementByAriaLabel(tree, '关闭任务详情').props.onClick as () => void)();
  (elementByAriaLabel(tree, '编辑任务').props.onClick as () => void)();
  (elementByAriaLabel(tree, '查看任务概览').props.onClick as () => void)();
  (elementByAriaLabel(tree, '打开附件：董事会材料初稿.docx').props.onClick as () => void)();

  const dialogs = findElements(tree, (element) => element.props.role === 'dialog');
  assert.equal(dialogs.length, 1);
  const onKeyDown = dialogs[0].props.onKeyDown as ((event: { key: string }) => void) | undefined;
  assert.equal(typeof onKeyDown, 'function', '侧栏应支持 Escape 关闭');
  onKeyDown?.({ key: 'Enter' });
  onKeyDown?.({ key: 'Escape' });

  assert.equal(closed, 2);
  assert.equal(edited, 1);
  assert.equal(selectedTab, 'overview');
  assert.equal(openedAttachmentId, 'attachment-1');
});

test('附件页提供文件信息与空状态，且无编辑权限时隐藏编辑入口', () => {
  const attachmentMarkup = renderToStaticMarkup(React.createElement(TaskDetailDrawer, defaultProps({
    activeTab: 'attachments',
    permissions: { readDetail: true, edit: false },
    eventLine: null,
  })));

  assert.match(attachmentMarkup, /董事会材料初稿\.docx/);
  assert.match(attachmentMarkup, /包含季度数据和风险提示/);
  assert.match(attachmentMarkup, /1\.5 KB/);
  assert.doesNotMatch(attachmentMarkup, /编辑任务/);
  assert.doesNotMatch(attachmentMarkup, /失效事件线快照/);

  const emptyMarkup = renderToStaticMarkup(React.createElement(TaskDetailDrawer, defaultProps({
    activeTab: 'attachments',
    task: makeTask({ attachments: [] }),
  })));
  assert.match(emptyMarkup, /还没有附件/);
});

test('缺省字段使用克制空状态，且纯展示模型不会创造项目或事件线语义', () => {
  const emptyTask = makeTask({
    title: ' ',
    desc: ' ',
    priority: 'low',
    scheduledStartAt: null,
    scheduledEndAt: null,
    deadlineAt: null,
    dueDate: null,
    ownerId: null,
    ownerName: '',
    clientId: null,
    clientName: null,
    eventLineId: 'stale-event-line',
    eventLineName: '失效事件线快照',
    currentBlocker: null,
    nextAction: null,
    recentDecision: null,
    note: null,
    collaborators: [],
    attachments: [],
  });
  const model = buildTaskDetailPresentation(emptyTask, { id: ' ', label: ' ' }, { id: ' ', label: ' ' }, [
    { id: '', title: '无效记录' },
    { id: 'valid', title: ' ', detail: '也应忽略' },
  ]);

  assert.equal(model.title, '未命名任务');
  assert.equal(model.time, null);
  assert.equal(model.owner, null);
  assert.equal(model.project, null);
  assert.equal(model.eventLine, null);
  assert.deepEqual(model.progress, []);
  assert.deepEqual(model.records, []);

  const markup = renderToStaticMarkup(React.createElement(TaskDetailDrawer, defaultProps({
    task: emptyTask,
    project: null,
    eventLine: null,
    records: [],
  })));
  assert.match(markup, /未命名任务/);
  assert.match(markup, /暂无说明/);
  assert.match(markup, /未设置/);
  assert.match(markup, /低优先级/);
  assert.match(markup, /暂无协作者/);
  assert.match(markup, /暂无进展记录/);
  assert.doesNotMatch(markup, /关联内容/);
});

test('截止时间、普通优先级、成员邮箱与不同附件类型均可直接呈现', () => {
  const baseAttachment = makeTask().attachments[0];
  const task = makeTask({
    priority: 'normal',
    scheduledStartAt: null,
    scheduledEndAt: null,
    deadlineAt: '2026-07-24T18:00:00',
    ownerId: 'owner-without-name',
    ownerName: '',
    collaborators: [
      {
        userId: 'member-email',
        fullName: '',
        email: 'member@example.com',
        orderIndex: 0,
        isOwner: false,
        inboxStatus: 'accepted',
      },
    ],
    attachments: [
      { ...baseAttachment, id: 'small', title: '图片.png', kind: 'image', sizeBytes: 512, summary: null },
      { ...baseAttachment, id: 'large', title: '视频.mp4', kind: 'video', sizeBytes: 2 * 1024 * 1024, summary: null },
      { ...baseAttachment, id: 'audio', title: '录音.m4a', kind: 'audio', sizeBytes: 0, summary: null },
      { ...baseAttachment, id: 'other', title: '数据包.bin', kind: 'binary', sizeBytes: Number.NaN, summary: null },
      { ...baseAttachment, id: 'photo', title: '照片.jpg', kind: 'photo', sizeBytes: 1024, summary: null },
      { ...baseAttachment, id: 'doc', title: '说明.doc', kind: 'doc', sizeBytes: 1024, summary: null },
      { ...baseAttachment, id: 'docx', title: '说明.docx', kind: 'docx', sizeBytes: 1024, summary: null },
      { ...baseAttachment, id: 'pdf', title: '说明.pdf', kind: 'pdf', sizeBytes: 1024, summary: null },
    ],
  });

  const overview = renderToStaticMarkup(React.createElement(TaskDetailDrawer, defaultProps({ task })));
  assert.match(overview, /截止时间/);
  assert.match(overview, /2026-07-24/);
  assert.match(overview, /18:00/);
  assert.match(overview, /普通优先级/);
  assert.match(overview, /未命名成员/);
  assert.match(overview, /member@example\.com/);

  const attachments = renderToStaticMarkup(React.createElement(TaskDetailDrawer, defaultProps({
    task,
    activeTab: 'attachments',
  })));
  assert.match(attachments, /图片 · 512 B/);
  assert.match(attachments, /视频 · 2 MB/);
  assert.match(attachments, /音频 · 大小未知/);
  assert.match(attachments, /文件 · 大小未知/);
  assert.match(attachments, /照片\.jpg/);
  assert.match(attachments, /说明\.pdf/);
});

test('时间兼容字段和项目上下文只做展示归一，不产生新的业务状态', () => {
  const legacyDeadline = buildTaskDetailPresentation(makeTask({
    scheduledStartAt: null,
    scheduledEndAt: null,
    deadlineAt: null,
    dueDate: '2026-07-25',
  }), null, null);
  assert.deepEqual(legacyDeadline.time, {
    label: '截止时间',
    dateLabel: '2026-07-25',
    timeLabel: '',
  });

  const legacySchedule = buildTaskDetailPresentation(makeTask({
    scheduledStartAt: null,
    scheduledEndAt: null,
    deadlineAt: null,
    startDate: '2026-07-26',
    dueDate: null,
    durationMinutes: 30,
  }), null, null);
  assert.deepEqual(legacySchedule.time, {
    label: '计划时间',
    dateLabel: '2026-07-26',
    timeLabel: '',
  });

  const contextModel = buildTaskDetailPresentation(makeTask({
    scheduledStartAt: null,
    scheduledEndAt: null,
    startDate: null,
    dueDate: '2026-07-27T08:15:00',
    deadlineAt: null,
    currentBlocker: null,
    nextAction: null,
    note: '上下文阻碍',
    projectContext: {
      clientId: 'context-project',
      clientName: '上下文项目',
      backgroundSummary: '',
      goalSummary: '',
      riskSummary: '',
      currentBlocker: '上下文阻碍',
      nextAction: '上下文下一步',
      recentProgress: '上下文最新进展',
      infoCompleteness: 'medium',
      sourceEvidence: [],
    },
  }), { id: 'explicit-project', label: '明确项目' }, null, [
    { id: 'plain-record', title: '仅有标题的记录' },
    { id: 'invalid-time-record', title: '保留原始时间', createdAt: 'not-a-date' },
  ]);
  assert.equal(contextModel.project?.id, 'explicit-project');
  assert.equal(contextModel.project?.label, '明确项目');
  assert.equal(contextModel.businessContext?.id, 'context-project');
  assert.equal(contextModel.businessContext?.label, '上下文项目');
  assert.equal(contextModel.time?.label, '计划时间');
  assert.equal(contextModel.time?.timeLabel, '08:15-09:15');
  assert.deepEqual(contextModel.progress.map((item) => item.value), [
    '上下文最新进展',
    '上下文阻碍',
    '上下文下一步',
    '先使用审计后口径',
  ]);
  assert.deepEqual(contextModel.progress.map((item) => item.label), [
    '关联项目最新进展',
    '当前阻碍',
    '下一步',
    '关联项目近期线索',
  ]);

  const invalidTime = buildTaskDetailPresentation(makeTask({
    scheduledStartAt: '2026-07-28T99:99:00',
    scheduledEndAt: '2026-07-28T99:99:00',
    deadlineAt: 'not-a-date',
  }), null, null);
  assert.equal(invalidTime.time?.dateLabel, '2026-07-28');
});
