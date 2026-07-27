import test from 'node:test';
import assert from 'node:assert/strict';

import {
  buildKnowledgeJobProgressView,
  summarizeWorkspaceDocuments,
} from './workspaceDataTruth.js';

test('失败的客户 DNA 候选任务显示明确失败，不能伪装成运行中 0%', () => {
  const view = buildKnowledgeJobProgressView({
    knowledgeJobs: [
      {
        jobType: 'generate_client_dna_candidates',
        status: 'failed',
        totalItems: 0,
        processedItems: 0,
        lastError: '还没有可用于生成候选文档的资料',
      },
    ],
    pendingJobs: 0,
    runningJobs: 0,
  });

  assert.equal(view.visible, true);
  assert.equal(view.isFailure, true);
  assert.equal(view.phaseLabel, '候选资料生成失败');
  assert.equal(view.statusLabel, '失败');
  assert.equal(view.percent, 0);
  assert.equal(view.currentItemLabel, '还没有可用于生成候选文档的资料');
  assert.equal(/运行中|0%/.test(`${view.phaseLabel}${view.statusLabel}`), false);
});

test('客户 DNA 部分成功必须显示真实分子和百分比，不能伪装成全部失败', () => {
  const view = buildKnowledgeJobProgressView({
    knowledgeJobs: [
      {
        jobType: 'generate_client_dna_candidates',
        status: 'failed',
        totalItems: 4,
        processedItems: 1,
        lastError: '项目介绍、团队介绍、市场背景介绍生成未通过',
      },
    ],
    pendingJobs: 0,
    runningJobs: 0,
  });

  assert.equal(view.visible, true);
  assert.equal(view.isFailure, true);
  assert.equal(view.phaseLabel, '候选资料部分完成');
  assert.equal(view.statusLabel, '1/4 成功');
  assert.equal(view.processed, 1);
  assert.equal(view.total, 4);
  assert.equal(view.percent, 25);
});

test('DNA 候选 4/4 成功后必须保留可见的最终回执', () => {
  const view = buildKnowledgeJobProgressView({
    knowledgeJobs: [
      {
        jobType: 'generate_client_dna_candidates',
        status: 'completed',
        totalItems: 4,
        processedItems: 4,
        createdAt: '2026-07-20T19:34:30',
        updatedAt: '2026-07-20T19:35:42',
        lastEventMessage: '知识加工任务执行完成',
        recentEvents: [],
      },
    ],
    pendingJobs: 0,
    runningJobs: 0,
  });

  assert.equal(view.visible, true);
  assert.equal(view.phaseLabel, '候选资料生成完成');
  assert.equal(view.statusLabel, '4/4 成功');
  assert.equal(view.percent, 100);
  assert.equal(view.currentItemLabel, '四份 DNA 候选资料已更新');
});

test('有主知识任务正在执行时，较新的失败辅助任务不能遮住真实活动任务', () => {
  const view = buildKnowledgeJobProgressView({
    knowledgeJobs: [
      {
        jobType: 'generate_client_dna_candidates',
        status: 'failed',
        totalItems: 0,
        processedItems: 0,
        lastError: '候选资料不足',
      },
      {
        jobType: 'ingest_import',
        status: 'running',
        totalItems: 2,
        processedItems: 1,
        currentItemLabel: '第二份资料.docx',
      },
    ],
    pendingJobs: 0,
    runningJobs: 1,
  });

  assert.equal(view.visible, true);
  assert.equal(view.isFailure, false);
  assert.equal(view.phaseLabel, '正在处理 2/2');
  assert.equal(view.statusLabel, '1/2');
  assert.equal(view.percent, 50);
  assert.equal(view.currentItemLabel, '第二份资料.docx');
});

test('同一批次的完成任务排在前面时，失败任务仍必须优先暴露', () => {
  const view = buildKnowledgeJobProgressView({
    knowledgeJobs: [
      {
        jobType: 'ingest_import',
        status: 'completed',
        totalItems: 1,
        processedItems: 1,
        createdAt: '2026-07-20T11:04:33',
        updatedAt: '2026-07-20T11:04:33',
      },
      {
        jobType: 'generate_client_dna_candidates',
        status: 'failed',
        totalItems: 4,
        processedItems: 0,
        lastError: '还没有可用于生成候选文档的资料',
        createdAt: '2026-07-20T11:04:33',
        updatedAt: '2026-07-20T11:04:33',
      },
    ],
    pendingJobs: 0,
    runningJobs: 0,
  });

  assert.equal(view.visible, true);
  assert.equal(view.isFailure, true);
  assert.equal(view.phaseLabel, '候选资料生成失败');
  assert.equal(view.currentItemLabel, '还没有可用于生成候选文档的资料');
});

test('任务时间必须按真实时刻比较，不能让时区字符串顺序制造假的最新失败', () => {
  const view = buildKnowledgeJobProgressView({
    knowledgeJobs: [
      {
        jobType: 'generate_client_dna_candidates',
        status: 'failed',
        totalItems: 0,
        processedItems: 0,
        lastError: '这条失败实际发生在 03:00Z',
        updatedAt: '2026-07-20T11:00:00+08:00',
      },
      {
        jobType: 'ingest_import',
        status: 'completed',
        totalItems: 1,
        processedItems: 1,
        updatedAt: '2026-07-20T04:00:00+00:00',
      },
    ],
    pendingJobs: 0,
    runningJobs: 0,
  });

  assert.equal(view.visible, false);
  assert.equal(view.isFailure, false);
  assert.equal(view.status, 'completed');
});

test('同时存在多个运行中任务时展示真实时间最新的任务，而不是数组第一条', () => {
  const view = buildKnowledgeJobProgressView({
    knowledgeJobs: [
      {
        jobType: 'ingest_import',
        status: 'running',
        totalItems: 2,
        processedItems: 0,
        currentItemLabel: '较旧任务.docx',
        updatedAt: '2026-07-20T09:00:00+08:00',
      },
      {
        jobType: 'ingest_import',
        status: 'running',
        totalItems: 4,
        processedItems: 2,
        currentItemLabel: '最新任务.docx',
        updatedAt: '2026-07-20T10:00:00+08:00',
      },
    ],
    pendingJobs: 0,
    runningJobs: 2,
  });

  assert.equal(view.currentItemLabel, '最新任务.docx');
  assert.equal(view.statusLabel, '2/4');
  assert.equal(view.percent, 50);
});

test('没有任务或本地导入活动时，资料进度卡保持隐藏', () => {
  const view = buildKnowledgeJobProgressView({
    knowledgeJobs: [],
    pendingJobs: 0,
    runningJobs: 0,
  });

  assert.equal(view.visible, false);
  assert.equal(view.isFailure, false);
  assert.equal(view.percent, 0);
});

test('资料计数只采用与文件列表相同的用户可见分母，并单列系统概览', () => {
  const truth = summarizeWorkspaceDocuments([
    {
      id: 'doc_pdf',
      title: '访谈记录.pdf',
      path: '/客户资料/访谈记录.pdf',
      kind: 'pdf',
      source: 'file',
    },
    {
      id: 'doc_export',
      title: '用户导出的方案.docx',
      path: '/客户资料/用户导出的方案.docx',
      kind: 'docx',
      source: 'answer_export_doc',
    },
    {
      id: 'doc_overview',
      title: 'client_overview',
      path: '/_v2_meta/system_docs/client_overview.md',
      kind: 'md',
      source: 'workspace_native',
    },
    {
      id: 'doc_memory',
      title: '自动沉淀的问答',
      path: '/memory/answer.md',
      kind: 'md',
      source: 'answer_memory_doc',
    },
    {
      id: 'doc_import_mirror',
      title: '访谈记录镜像',
      path: '/_imports/imp_123/doc_abcdef_访谈记录.md',
      kind: 'md',
      source: 'file',
    },
    {
      id: 'doc_task_projection',
      title: '任务投影',
      path: '/客户资料/任务投影.md',
      kind: 'md',
      source: 'file',
      canonicalKind: 'task_doc',
    },
  ]);

  assert.deepEqual(truth.visibleUserDocuments.map((doc) => doc.id), ['doc_pdf', 'doc_export']);
  assert.equal(truth.visibleUserDocuments.length, 2);
  assert.equal(truth.systemOverviewCount, 1);
  assert.equal(truth.hiddenSystemDocumentCount, 4);
});

test('用户的系统风格 Markdown 文件名和 workspace_native 来源不能被猜测成隐藏资料', () => {
  const truth = summarizeWorkspaceDocuments([
    {
      id: 'user_markdown',
      title: '我的访谈',
      path: '/客户资料/doc_abcdef_我的访谈.md',
      kind: 'md',
      source: 'file',
    },
    {
      id: 'user_workspace_note',
      title: '我在工作台写的项目札记',
      path: '/客户资料/项目札记.md',
      kind: 'md',
      source: 'workspace_native',
    },
  ]);

  assert.deepEqual(
    truth.visibleUserDocuments.map((document) => document.id),
    ['user_markdown', 'user_workspace_note'],
  );
  assert.equal(truth.hiddenSystemDocumentCount, 0);
});

test('相同资料 ID 或规范化后相同路径只能进入用户可见分母一次', () => {
  const truth = summarizeWorkspaceDocuments([
    {
      id: 'original',
      title: '访谈原件',
      path: '/客户资料/访谈.md',
      kind: 'md',
      source: 'file',
    },
    {
      id: 'original',
      title: '同 ID 别名',
      path: '/客户资料/访谈别名.md',
      kind: 'md',
      source: 'file',
    },
    {
      id: 'same_path_projection',
      title: '同路径解析投影',
      path: '\\客户资料\\访谈.md',
      kind: 'md',
      source: 'file',
    },
    {
      id: 'unique',
      title: '另一份资料',
      path: '/客户资料/另一份资料.md',
      kind: 'md',
      source: 'file',
    },
  ]);

  assert.deepEqual(
    truth.visibleUserDocuments.map((document) => document.id),
    ['original', 'unique'],
  );
});
