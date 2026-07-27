import test from 'node:test';
import assert from 'node:assert/strict';

import { mergeTaskDetailWithLatestSummary } from './taskDetailHydration';
import type { Task } from './types';

function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    id: 'task-1',
    title: '任务',
    desc: '完整说明',
    status: 'todo',
    priority: 'normal',
    listId: 'list-0',
    listName: '收集箱',
    listColor: '#111111',
    ddl: '待确认',
    ownerName: '负责人',
    sourceType: 'manual',
    evidenceCount: 0,
    tags: [],
    attachments: [],
    collaborators: [],
    collaborationSummary: {},
    createdAt: '2026-07-19T08:00:00Z',
    updatedAt: '2026-07-19T08:00:00Z',
    ...overrides,
  };
}

test('newer summary metadata wins without erasing detail-only fields', () => {
  const detail = makeTask({
    title: '旧标题',
    status: 'todo',
    desc: '完整详情正文',
    attachments: [{
      id: 'att-1',
      taskId: 'task-1',
      clientId: 'client-1',
      title: '交付物',
      path: '/tmp/evidence.pdf',
      kind: 'file',
      source: 'upload',
      sizeBytes: 12,
      createdAt: '2026-07-19T08:00:00Z',
    }],
    updatedAt: '2026-07-19T08:00:00Z',
  });
  const summary = makeTask({
    title: '新标题',
    status: 'doing',
    desc: '',
    attachments: [],
    updatedAt: '2026-07-19T08:01:00Z',
  });

  const merged = mergeTaskDetailWithLatestSummary(detail, summary);

  assert.equal(merged.title, '新标题');
  assert.equal(merged.status, 'doing');
  assert.equal(merged.desc, '完整详情正文');
  assert.equal(merged.attachments.length, 1);
});

test('older summary cannot downgrade a newer detail response', () => {
  const detail = makeTask({ title: '详情新标题', status: 'doing', updatedAt: '2026-07-19T08:02:00Z' });
  const summary = makeTask({ title: '摘要旧标题', status: 'todo', updatedAt: '2026-07-19T08:01:00Z' });

  assert.equal(mergeTaskDetailWithLatestSummary(detail, summary).title, '详情新标题');
});

test('local mutation sequence takes priority over timestamp ordering', () => {
  const detail = makeTask({ status: 'todo', localMutationSeq: 4, updatedAt: '2026-07-19T08:02:00Z' });
  const summary = makeTask({ status: 'done', localMutationSeq: 5, updatedAt: '2026-07-19T08:01:00Z' });

  assert.equal(mergeTaskDetailWithLatestSummary(detail, summary).status, 'done');
});

test('a summary for another task is never merged', () => {
  const detail = makeTask({ title: '当前任务' });
  const other = makeTask({ id: 'task-2', title: '另一条任务', updatedAt: '2026-07-19T08:03:00Z' });

  assert.equal(mergeTaskDetailWithLatestSummary(detail, other).title, '当前任务');
});
