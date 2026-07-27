import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';

const source = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

function assertSourceMatch(pattern, message) {
  assert.ok(pattern.test(source), message);
}

test('legacy knowledge-search hits cannot execute the attach action and explain why', () => {
  assertSourceMatch(/const citationAttachable = Boolean\(referencedDocId\)/, '引用可用性必须由稳定资料 ID 决定');
  assertSourceMatch(/disabled=\{!citationAttachable\}/, '缺少资料 ID 时必须禁用引用按钮');
  assertSourceMatch(/缺少资料标识，暂时无法加入对话/, '必须给用户明确的不可用原因');
});

test('knowledge-search evidence uses the shared lossless projection', () => {
  assertSourceMatch(
    /projectKnowledgeSearchHitToEvidence\(hit, filesTabSearchResult\.searchId, idx\)/,
    '资料搜索结果必须通过共享的无损投影进入证据卡',
  );
});

test('attached citation document ids remain the exact ids sent with the next chat request', () => {
  assertSourceMatch(
    /const workingDocumentIds = activeWorkingDocuments[\s\S]*?document\.status === 'ready'[\s\S]*?\.map\(\(document\) => document\.documentId\)/,
    '对话请求只能从服务器已核验的可见引用状态提取稳定资料 ID',
  );
  assertSourceMatch(/startClientMessage\([\s\S]*?workingDocumentIds,/, '下一次对话必须携带选中的资料 ID');
  assertSourceMatch(/activeWorkingDocuments\.map\(\(document\) =>/, '加入成功后必须展示可见引用 chip');
});

test('citation selection is pending until the server returns an authorization receipt', () => {
  assertSourceMatch(/status: 'pending_authorization'/, '点击引用只能进入待服务器核验状态');
  assertSourceMatch(
    /documentsAwaitingAuthorization[\s\S]*?引用资料仍在由服务器核验，请核验完成后再发送[\s\S]*?return;/,
    '服务器核验未完成时必须在创建乐观消息之前停止发送',
  );
  assertSourceMatch(/「\$\{fileLabel\}」已选择，发送时由服务器核验/, '不能在服务器回执前显示已成功加入');
  assertSourceMatch(/workingDocumentReceipt/, '对话开始响应必须消费服务器资料回执');
});

test('a rejected receipt keeps the failed reference visible with the server reason', () => {
  assertSourceMatch(/extractWorkingDocumentReceiptFromApiError\(error\)/, '必须从 409 错误中读取结构化回执');
  assertSourceMatch(/status: rejectedById\.has\(document\.documentId\) \? 'failed'/, '被拒绝的资料必须在前台标记失败');
  assertSourceMatch(/rejectedById\.get\(document\.documentId\)/, '必须显示服务器返回的中文原因');
});
