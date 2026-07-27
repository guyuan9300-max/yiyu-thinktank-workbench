import assert from 'node:assert/strict';
import test from 'node:test';

import {
  TASK_PROJECT_FILTER_UNLINKED,
  TASK_PROJECT_FILTER_UNMATCHED,
  buildTaskListCardModel,
  filterTasksByProjectSelection,
  filterTasksForStatus,
  getTaskListPresentationStatus,
  groupTasksByTime,
  normalizeTaskListPriority,
} from './taskListPresentation.js';
import type { Task } from './types.js';

const NOW = new Date(2026, 6, 15, 12, 0, 0);

type PresentationTask = Task & {
  viewerCapabilities?: readonly string[] | null;
};

function task(id: string, overrides: Partial<PresentationTask> = {}): PresentationTask {
  return {
    id,
    title: `Task ${id}`,
    desc: '',
    status: 'todo',
    priority: 'normal',
    listId: 'list-1',
    listName: 'Legacy inbox',
    listColor: '#5B7BFE',
    ddl: '待确认',
    ownerName: 'Owner',
    sourceType: 'manual',
    evidenceCount: 0,
    tags: [],
    attachments: [],
    collaborators: [],
    collaborationSummary: {},
    createdAt: '2026-07-01T00:00:00',
    updatedAt: '2026-07-01T00:00:00',
    ...overrides,
  };
}

function ids(tasks: readonly Task[]) {
  return tasks.map((item) => item.id);
}

test('status filters expose mutually exclusive all, active, overdue, and completed views', () => {
  const records = [
    task('active', { status: 'doing', deadlineAt: '2026-07-16' }),
    task('overdue', { status: 'todo', deadlineAt: '2026-07-14' }),
    task('completed', { status: 'done', deadlineAt: '2026-07-14' }),
    task('inbox', { status: 'inbox' }),
    task('rejected', { status: 'rejected' }),
  ];

  assert.deepEqual(ids(filterTasksForStatus(records, { status: 'all', now: NOW })), ['active', 'overdue', 'completed']);
  assert.deepEqual(ids(filterTasksForStatus(records, { status: 'active', now: NOW })), ['active']);
  assert.deepEqual(ids(filterTasksForStatus(records, { status: 'overdue', now: NOW })), ['overdue']);
  assert.deepEqual(ids(filterTasksForStatus(records, { status: 'completed', now: NOW })), ['completed']);
});

test('hide completed only changes the all view', () => {
  const records = [
    task('active', { deadlineAt: '2026-07-16' }),
    task('overdue', { deadlineAt: '2026-07-14' }),
    task('completed', { status: 'done', deadlineAt: '2026-07-14' }),
  ];

  assert.deepEqual(
    ids(filterTasksForStatus(records, { status: 'all', hideCompleted: true, now: NOW })),
    ['active', 'overdue'],
  );
  assert.deepEqual(
    ids(filterTasksForStatus(records, { status: 'completed', hideCompleted: true, now: NOW })),
    ['completed'],
  );
});

test('time groups are fixed to earlier, thisWeek, later, and undated without a completed group', () => {
  const records = [
    task('scheduled-earlier', {
      scheduledStartAt: '2026-07-12T10:00',
      deadlineAt: '2026-07-30',
    }),
    task('completed-earlier', { status: 'done', deadlineAt: '2026-07-10' }),
    task('this-week', { deadlineAt: '2026-07-15' }),
    task('later', { deadlineAt: '2026-07-20' }),
    task('undated', { deadlineAt: null, dueDate: null, scheduledStartAt: null }),
  ];

  const groups = groupTasksByTime(records, NOW);

  assert.deepEqual(groups.map((group) => group.key), ['earlier', 'thisWeek', 'later', 'undated']);
  assert.deepEqual(ids(groups[0].tasks), ['scheduled-earlier', 'completed-earlier']);
  assert.deepEqual(ids(groups[1].tasks), ['this-week']);
  assert.deepEqual(ids(groups[2].tasks), ['later']);
  assert.deepEqual(ids(groups[3].tasks), ['undated']);
});

test('project selection supports all, multiple projects, unlinked, and one anonymous unmatched bucket', () => {
  const records = [
    task('project-one', { clientId: 'project-1', clientName: 'Project One' }),
    task('project-two', { clientId: 'project-2', clientName: 'Project Two' }),
    task('project-context-only', {
      clientId: null,
      projectContext: {
        clientId: 'project-1',
        clientName: 'Project One',
        backgroundSummary: '',
        goalSummary: '',
        riskSummary: '',
        infoCompleteness: 'low',
        sourceEvidence: [],
      },
    }),
    task('unlinked', { clientId: null, clientName: null }),
    task('historical', { clientId: 'legacy-project', clientName: 'Historical Project' }),
  ];
  const availableProjectIds = ['project-1', 'project-2'];

  assert.deepEqual(ids(filterTasksByProjectSelection(records, [], availableProjectIds)), ids(records));
  assert.deepEqual(
    ids(filterTasksByProjectSelection(records, ['project-1', 'project-2'], availableProjectIds)),
    ['project-one', 'project-two', 'project-context-only'],
  );
  assert.deepEqual(
    ids(filterTasksByProjectSelection(records, [TASK_PROJECT_FILTER_UNLINKED], availableProjectIds)),
    ['unlinked'],
  );
  assert.deepEqual(
    ids(filterTasksByProjectSelection(records, [TASK_PROJECT_FILTER_UNMATCHED], availableProjectIds)),
    ['historical'],
  );
  assert.deepEqual(
    ids(filterTasksByProjectSelection(
      records,
      ['project-1', TASK_PROJECT_FILTER_UNLINKED, TASK_PROJECT_FILTER_UNMATCHED],
      availableProjectIds,
    )),
    ['project-one', 'project-context-only', 'unlinked', 'historical'],
  );
});

test('legacy medium and unknown priority values render as normal', () => {
  assert.equal(normalizeTaskListPriority('medium'), 'normal');
  assert.equal(normalizeTaskListPriority('unexpected'), 'normal');
  assert.equal(normalizeTaskListPriority(undefined), 'normal');
  assert.equal(normalizeTaskListPriority('normal'), 'normal');
  assert.equal(normalizeTaskListPriority('high'), 'high');
  assert.equal(normalizeTaskListPriority('low'), 'low');
});

test('status and project helpers keep safe defaults for undated and historical records', () => {
  const undated = task('undated-default');
  const historical = task('historical-direct', { clientId: ' legacy-project ' });

  assert.equal(getTaskListPresentationStatus(undated), 'active');
  assert.deepEqual(
    ids(filterTasksByProjectSelection([historical], ['legacy-project'])),
    ['historical-direct'],
  );
  assert.deepEqual(
    ids(filterTasksByProjectSelection([historical], [TASK_PROJECT_FILTER_UNMATCHED])),
    ['historical-direct'],
  );
});

test('card model contains only human-facing task fields and a single completion state', () => {
  const record = task('card', {
    title: 'Prepare board report',
    status: 'done',
    priority: 'medium' as Task['priority'],
    deadlineAt: '2026-07-14',
    ownerId: 'owner-1',
    ownerName: 'Owner One',
    clientId: 'project-1',
    clientName: 'Project One',
    eventLineId: 'event-1',
    eventLineName: 'Stale event line name',
    viewerCapabilities: ['readDetail'],
    sourceType: 'batch_import',
    listId: 'legacy-list',
    listName: 'Batch Import',
    listColor: '#FF0000',
    collaborators: [
      { userId: 'owner-1', fullName: 'Owner One', email: 'owner@example.test', orderIndex: 0, isOwner: true, inboxStatus: 'accepted' },
      { userId: 'user-2', fullName: 'Collaborator Two', email: 'two@example.test', orderIndex: 1, isOwner: false, inboxStatus: 'accepted' },
    ],
  });

  const card = buildTaskListCardModel(record, NOW, undefined, [
    { id: 'event-1', name: 'Board preparation', status: 'active' },
  ]);

  assert.deepEqual(card, {
    id: 'card',
    title: 'Prepare board report',
    time: { kind: 'deadline', dateLabel: '2026-07-14', timeLabel: '' },
    owner: { id: 'owner-1', name: 'Owner One' },
    collaborators: [{ id: 'user-2', name: 'Collaborator Two' }],
    project: { id: 'project-1', name: 'Project One' },
    eventLine: { id: 'event-1', name: 'Board preparation' },
    priority: 'normal',
    completion: 'completed',
    isOverdue: false,
    canReadDetail: true,
    attachmentCount: 0,
  });
  assert.equal(Object.hasOwn(card, 'sourceType'), false);
  assert.equal(Object.hasOwn(card, 'listId'), false);
  assert.equal(Object.hasOwn(card, 'listName'), false);
  assert.equal(Object.hasOwn(card, 'listColor'), false);
  assert.equal(Object.hasOwn(card, 'statusLabel'), false);
  assert.equal(Object.hasOwn(card, 'dueLabel'), false);
});

test('card model supplies human-readable fallbacks without exposing an unavailable event line', () => {
  const record = task('fallback-card', {
    title: '   ',
    ownerId: null,
    ownerName: '',
    clientId: 'legacy-project',
    clientName: '',
    eventLineId: 'legacy-event',
    eventLineName: '',
    priority: 'high',
    deadlineAt: '2026-07-14',
    collaborators: [
      { userId: '', fullName: '', email: 'fallback@example.test', orderIndex: 0, isOwner: false, inboxStatus: 'pending' },
      { userId: 'member-2', fullName: '', email: '', orderIndex: 1, isOwner: false, inboxStatus: 'pending' },
    ],
  });

  const card = buildTaskListCardModel(record, NOW);

  assert.equal(card.title, '未命名任务');
  assert.equal(card.owner, null);
  assert.deepEqual(card.collaborators, [
    { id: null, name: 'fallback@example.test' },
    { id: 'member-2', name: '未命名成员' },
  ]);
  assert.deepEqual(card.project, { id: 'legacy-project', name: '历史项目' });
  assert.equal(card.eventLine, null);
  assert.equal(card.completion, 'open');
  assert.equal(card.isOverdue, true);
  assert.equal(card.canReadDetail, false);
  assert.equal(card.attachmentCount, 0);
});

test('card model only exposes project names from the current workspace option set', () => {
  const current = task('current-project-card', {
    clientId: 'project-1',
    clientName: 'Stale Project Name',
  });
  const historical = task('historical-project-card', {
    clientId: 'legacy-project',
    clientName: 'Another Workspace Secret',
  });

  const currentCard = buildTaskListCardModel(current, NOW, [
    { id: 'project-1', name: 'Current Workspace Project' },
  ]);
  const historicalCard = buildTaskListCardModel(historical, NOW, [
    { id: 'project-1', name: 'Current Workspace Project' },
  ]);

  assert.deepEqual(currentCard.project, {
    id: 'project-1',
    name: 'Current Workspace Project',
  });
  assert.deepEqual(historicalCard.project, {
    id: 'legacy-project',
    name: '历史／未匹配项目',
  });
  assert.equal(JSON.stringify(historicalCard).includes('Another Workspace Secret'), false);
});

test('card model resolves an event line only from an exact current available match', () => {
  const record = task('available-event-line', {
    eventLineId: ' event-1 ',
    eventLineName: 'Stale task-side name',
  });

  const card = buildTaskListCardModel(record, NOW, undefined, [
    { id: 'event-2', name: 'Another line', status: 'active' },
    { id: ' event-1 ', name: 'Current readable name', status: 'blocked' },
  ]);

  assert.deepEqual(card.eventLine, { id: 'event-1', name: 'Current readable name' });
  assert.equal(JSON.stringify(card).includes('Stale task-side name'), false);
});

test('card model hides missing, disabled, and archived event lines', () => {
  const cases = [
    {
      label: 'no relation',
      record: task('no-event-line', { eventLineId: null, eventLineName: null }),
      available: [{ id: 'event-1', name: 'Current line', status: 'active' }],
    },
    {
      label: 'missing from current set',
      record: task('missing-event-line', { eventLineId: 'event-secret', eventLineName: 'Secret line' }),
      available: [{ id: 'event-1', name: 'Current line', status: 'active' }],
    },
    {
      label: 'explicitly unavailable',
      record: task('disabled-event-line', { eventLineId: 'event-disabled', eventLineName: 'Disabled line' }),
      available: [{ id: 'event-disabled', name: 'Disabled line', status: 'active', isAvailable: false }],
    },
    {
      label: 'archived',
      record: task('archived-event-line', { eventLineId: 'event-archived', eventLineName: 'Archived line' }),
      available: [{ id: 'event-archived', name: 'Archived line', status: 'archived' }],
    },
  ] as const;

  for (const item of cases) {
    const card = buildTaskListCardModel(item.record, NOW, undefined, item.available);
    assert.equal(card.eventLine, null, item.label);
  }
});

test('card detail and attachment presentation fail closed without explicit readDetail', () => {
  const attachments = [
    {
      id: 'attachment-1',
      taskId: 'detail-task',
      clientId: 'project-1',
      title: 'Evidence.pdf',
      path: '/tmp/evidence.pdf',
      kind: 'pdf',
      source: 'upload',
      sizeBytes: 42,
      createdAt: '2026-07-15T10:00:00',
    },
  ];
  const absent = buildTaskListCardModel(task('capability-absent', { attachments }), NOW);
  const denied = buildTaskListCardModel(task('capability-denied', {
    attachments,
    viewerCapabilities: ['updateProgress', 'uploadArtifact'],
  }), NOW);
  const allowed = buildTaskListCardModel(task('capability-allowed', {
    attachments,
    viewerCapabilities: ['readDetail'],
  }), NOW);

  assert.deepEqual(
    [absent.canReadDetail, absent.attachmentCount, denied.canReadDetail, denied.attachmentCount],
    [false, 0, false, 0],
  );
  assert.deepEqual([allowed.canReadDetail, allowed.attachmentCount], [true, 1]);
});
