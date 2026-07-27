import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const appSource = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('工作台资料状态由可测试的真值映射生成，并为失败态提供独立展示', () => {
  assert.ok(/buildKnowledgeJobProgressView/.test(appSource), 'App 应调用统一的知识任务真值映射');
  assert.ok(/knowledgeJobProgressView\.visible/.test(appSource), 'App 应以 visible 决定任务卡是否展示');
  assert.ok(/knowledgeJobProgressView\.isFailure/.test(appSource), 'App 应为失败态提供独立视觉语义');
});

test('文件摘要计数与非搜索态文件列表共用同一个用户可见资料集合', () => {
  assert.ok(/summarizeWorkspaceDocuments/.test(appSource), 'App 应调用统一的资料可见性汇总');
  assert.ok(/workspaceDocumentTruth\.visibleUserDocuments\.length}\s*份文件/.test(appSource), '顶部文件数应使用可见集合');
  assert.ok(/workspaceDocumentTruth\.systemOverviewCount/.test(appSource), '系统概览应单独计数');
  assert.ok(/const allDocs = workspaceDocumentTruth\.visibleUserDocuments/.test(appSource), '文件列表应复用同一可见集合');
});
