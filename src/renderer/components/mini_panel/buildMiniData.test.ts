import assert from 'node:assert/strict';
import test from 'node:test';

import type { Task } from '../../../shared/types.js';
import { buildMiniData } from './buildMiniData.js';

function task(overrides: Partial<Task> & Pick<Task, 'id' | 'title'>): Task {
  return {
    desc: '',
    status: 'todo',
    priority: 'normal',
    listId: 'list-0',
    listName: '收集箱',
    listColor: '#5B7BFE',
    ddl: '待确认',
    ownerName: '',
    sourceType: 'manual',
    evidenceCount: 0,
    tags: [],
    attachments: [],
    collaborators: [],
    collaborationSummary: {},
    viewerSurfaces: {
      inboxInbound: false,
      inboxOutbound: false,
      delegationHistory: false,
      taskList: true,
      calendar: true,
    },
    viewerCapabilities: ['readDetail', 'edit', 'updateProgress'],
    createdAt: '2026-07-24T00:00:00+08:00',
    updatedAt: '2026-07-24T00:00:00+08:00',
    ...overrides,
  };
}

test('只投影服务器明确允许进入日历的任务', () => {
  const visible = task({ id: 'visible', title: '可见', dueDate: '2026-07-24' });
  const denied = task({
    id: 'denied',
    title: '不应泄露',
    dueDate: '2026-07-24',
    viewerSurfaces: {
      ...visible.viewerSurfaces!,
      calendar: false,
    },
  });

  const result = buildMiniData([visible, denied], '2026-07-24');

  assert.deepEqual(result.today.tasks.map((item) => item.id), ['visible']);
  assert.deepEqual(result.markedDates, ['2026-07-24']);
});

test('今天、逾期和定时任务形成同一真实日历投影', () => {
  const result = buildMiniData([
    task({ id: 'today', title: '今天待办', dueDate: '2026-07-24' }),
    task({ id: 'late', title: '逾期待办', dueDate: '2026-07-23' }),
    task({
      id: 'meeting',
      title: '真实日程',
      dueDate: '2026-07-24',
      scheduledStartAt: '2026-07-24T09:30:00+08:00',
    }),
  ], '2026-07-24');

  assert.deepEqual(result.today.events.map((item) => item.id), ['meeting']);
  assert.deepEqual(result.today.tasks.map((item) => item.id), ['late', 'today']);
  assert.equal(result.today.tasks[0]?.overdue, true);
  assert.equal(result.today.tasks[1]?.dueLabel, '今天');
  assert.equal(result.getDay('2026-07-23').tasks[0]?.id, 'late');
});

test('无更新权限的任务可查看但不能在迷你面板修改', () => {
  const result = buildMiniData([
    task({
      id: 'readonly',
      title: '只读任务',
      dueDate: '2026-07-24',
      viewerCapabilities: ['readDetail'],
    }),
  ], '2026-07-24');

  assert.equal(result.today.tasks[0]?.canToggle, false);
  assert.equal(result.today.tasks[0]?.canReschedule, false);
});
