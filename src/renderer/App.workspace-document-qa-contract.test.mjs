import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const componentUrl = new URL('./App.tsx', import.meta.url);
const sourceText = readFileSync(componentUrl, 'utf8');
const mainProcessSourceText = readFileSync(new URL('../main/main.ts', import.meta.url), 'utf8');
const exactOpenPolicySourceText = readFileSync(new URL('../main/exactFileOpenPolicy.ts', import.meta.url), 'utf8');
const preloadSourceText = readFileSync(new URL('../main/preload.ts', import.meta.url), 'utf8');
const apiSourceText = readFileSync(new URL('./lib/api.ts', import.meta.url), 'utf8');
const observerSourceText = readFileSync(
  new URL('../../evidence/tools/cycle004_run004_browser_observer.mjs', import.meta.url),
  'utf8',
);
const setupPageSourceText = readFileSync(
  new URL('./components/client_workspace/ClientProjectSetupPage.tsx', import.meta.url),
  'utf8',
);

test('客户工作台关键操作只用现有稳定编号生成验收定位点', () => {
  const expectedLocators = [
    'workspace-client-row-${client.id}',
    'workspace-tab-tools-${currentClientId}',
    'workspace-document-import-trigger-${currentClientId}',
    'workspace-document-card-${documentId}',
    'workspace-document-attach-${documentId}',
    'workspace-document-open-original-${documentId}',
    'workspace-document-delete-${documentId}',
    'workspace-delete-confirm-${pendingDeleteDocument.documentId}',
    'client-document-trash-open',
    'client-document-trash-restore-${item.documentId}',
    'workspace-chat-input-${currentClientId}',
    'workspace-chat-send-${currentClientId}',
    'workspace-candidate-generate-${currentClientId}',
    'workspace-message-${msg.id}',
  ];

  for (const locator of expectedLocators) {
    assert.ok(sourceText.includes(locator), `缺少稳定前台定位点：${locator}`);
  }

  assert.match(sourceText, /client\.id \? `workspace-client-row-\$\{client\.id\}` : undefined/);
  assert.match(sourceText, /documentId \? `workspace-document-card-\$\{documentId\}` : undefined/);
  assert.match(sourceText, /currentClientId \? `workspace-chat-send-\$\{currentClientId\}` : undefined/);
  assert.match(sourceText, /msg\.id \? `workspace-message-\$\{msg\.id\}` : undefined/);
});

test('文件导入触发使用唯一语义定位点且快捷收藏按钮不得复制同一编号', () => {
  const mainImportLocator = 'workspace-document-import-trigger-${currentClientId}';
  const setupImportLocator = 'workspace-setup-document-import-trigger-${clientId}';
  assert.equal(sourceText.split(mainImportLocator).length - 1, 1, '主工作台只允许一个规范导入触发定位点');
  assert.equal(setupPageSourceText.split(setupImportLocator).length - 1, 1, '首次设置页只允许一个规范导入触发定位点');
  assert.equal(setupPageSourceText.split('workspace-setup-continue-${clientId}').length - 1, 1, '首次导入后只允许一个进入工作台定位点');
  assert.notEqual(mainImportLocator, setupImportLocator, '首次设置页与主工作台不得共享同一 testid 模板');
  assert.match(sourceText, /tool\.key === 'import' && currentClientId/);
  assert.match(sourceText, /tab\.key === 'tools' && currentClientId/);
  assert.match(
    sourceText,
    /consumeDocqaLabUiActionBinding\(\[\s*'DOCQA-LC-S02-IMPORT-V1',?\s*\]\)[\s\S]{0,180}handleSelectImportFiles\(labUiAction\)/,
    '首次导入按钮必须在同步点击处理器中 claim，随后显式传入文件选择异步链',
  );
  assert.match(
    sourceText,
    /consumeDocqaLabUiActionBinding\(\[\s*'DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2',?\s*\]\)[\s\S]{0,180}handleSelectImportFiles\(labUiAction\)/,
    'V2 导入按钮必须在同步点击处理器中 claim，随后显式传入文件选择异步链',
  );
  assert.match(
    sourceText,
    /importPaths\(currentClientId, mode, paths, \{\s*labUiAction: options\?\.labUiAction/,
    '异步导入只能消费调用链显式携带的点击绑定',
  );
  assert.match(sourceText, /selectFilesBridge\(labUiAction\)/, '文件选择 IPC 必须携带同一点击绑定');
  assert.match(
    sourceText,
    /if \(labUiAction\) return window\.yiyuWorkbench\.selectFiles\(labUiAction\);[\s\S]{0,180}__YIYU_TEST_DIALOGS__/,
    'LAB 点击绑定存在时必须先进入主进程，页面测试钩子不得返回任意本机路径',
  );
  assert.match(preloadSourceText, /armDocqaLabImportSelection/, 'preload 必须暴露严格 LAB 导入武装入口');
  assert.match(mainProcessSourceText, /resolveAuthorizedDocqaLabImportFixture/, '主进程必须只解析签名合成夹具');
  assert.match(observerSourceText, /armDocqaLabImportSelection/, '观察器必须先武装主进程再点击导入');
  assert.doesNotMatch(
    observerSourceText,
    /Page\.setInterceptFileChooserDialog|DOM\.setFileInputFiles|Page\.fileChooserOpened/,
    'Electron 原生系统对话框不得伪装成 HTML 文件选择器证据',
  );

  const favoriteToolsSection = sourceText.slice(
    sourceText.indexOf('validFavorites.map'),
    sourceText.indexOf('{isLinkMaterialInlineExpanded'),
  );
  assert.doesNotMatch(
    favoriteToolsSection,
    /workspace-document-import-trigger-/,
    '快捷收藏区可能与规范工具按钮同时存在，不得制造重复 testid',
  );
});

test('选择工作资料先取得服务器只读授权回执，发送时仍会再次核验', () => {
  assert.match(
    apiSourceText,
    /workspace\/working-documents\/authorize/,
    '资料选择必须调用独立的服务端只读授权端点',
  );
  for (const stageId of [
    'DOCQA-LC-S05-ATTACH-V1',
    'DOCQA-LC-S15-ATTACH-RESTORED-V1',
    'DOCQA-LC-S22-ATTACH-V2',
  ]) {
    assert.match(apiSourceText, new RegExp(stageId), `资料选择端点缺少阶段 ${stageId}`);
  }
  assert.match(sourceText, /await authorizeClientWorkingDocuments\(clientId, \[docId\]\)/);
  assert.match(sourceText, /receipt\.decision === 'accepted'/);
  assert.match(sourceText, /receipt\.executionAllowed === true/);
  assert.match(sourceText, /status: 'ready'/);
  assert.match(sourceText, /const started = await startClientMessage\(/);
  assert.match(sourceText, /receiptAcceptedExactly/);
});

test('普通问答引用通过精确证据回执打开且撤销时保持关闭', () => {
  const citationStart = sourceText.indexOf('resolveWorkspaceAnswerEvidenceBinding(chip, msg.evidence || [])');
  assert.notEqual(citationStart, -1, '未找到普通问答引用绑定区');
  const citationSection = sourceText.slice(citationStart, citationStart + 5_000);

  assert.match(
    citationSection,
    /resolveWorkspaceAnswerEvidenceBinding\(chip, msg\.evidence \|\| \[\]\)/,
    '回答引用必须绑定本条回答携带的证据回执',
  );
  assert.match(citationSection, /disabled=\{Boolean\(binding\.disabledReason \|\| !binding\.canOpen \|\| !msg\.id\)\}/);
  assert.match(citationSection, /openAuthoritativeDocument\(\{/);
  assert.match(citationSection, /answerMessageId: msg\.id/);
  assert.match(citationSection, /citationId: binding\.citationId/);
  assert.match(citationSection, /evidenceId: binding\.evidenceId/);
  assert.match(citationSection, /knowledgeDocumentId: binding\.knowledgeDocumentId/);
  assert.match(citationSection, /v2DocumentId: binding\.v2DocumentId/);
  assert.match(citationSection, /purpose: 'citation'/);
  assert.match(citationSection, /binding\.disabledReason/);
  assert.match(citationSection, /data-document-id=\{binding\.documentId \|\| undefined\}/);
  assert.match(citationSection, /data-document-family-id=\{binding\.documentFamilyId \|\| undefined\}/);
  assert.match(citationSection, /data-origin-id=\{binding\.originId \|\| undefined\}/);
  assert.doesNotMatch(citationSection, /binding\.openPath|openPathWithReceiptBridge\(chip\.path\)/,
    '引用按钮不得依赖 renderer 可见路径绕开证据回执');
});

test('原件与引用必须各自消费一次原子授权内容且不得按同名文件兜底', () => {
  assert.match(preloadSourceText, /openPathWithReceipt/);
  assert.match(sourceText, /yiyu:exact-file-open-receipt/);
  assert.match(sourceText, /getAuthorizedDocumentText/);
  assert.doesNotMatch(sourceText, /getDocumentAuthorityReceipt/,
    '前台不得用两张回执夹一次正文读取冒充原子读取');
  assert.doesNotMatch(
    sourceText,
    /expectedContentSha256:\s*authority\.contentSha256/,
    '渲染层不得自报内容指纹；路径和指纹必须由主进程重新向服务器裁决',
  );
  const authorityHandlerStart = mainProcessSourceText.indexOf("ipcMain.handle('yiyu-workbench:openPathWithReceipt'");
  const authorityHandlerEnd = mainProcessSourceText.indexOf("ipcMain.handle('yiyu-workbench:openPath'", authorityHandlerStart + 1);
  assert.notEqual(authorityHandlerStart, -1, '缺少主进程权威打开入口');
  assert.notEqual(authorityHandlerEnd, -1, '无法定位主进程权威打开入口边界');
  const authorityHandler = mainProcessSourceText.slice(authorityHandlerStart, authorityHandlerEnd);
  assert.match(authorityHandler, /params\.set\('answerMessageId', answerMessageId\)/);
  assert.match(authorityHandler, /params\.set\('citationId', citationId\)/);
  assert.match(authorityHandler, /knowledgeDocumentId/);
  assert.match(authorityHandler, /v2DocumentId/);
  assert.equal(
    (authorityHandler.match(/requestBackendJson<unknown>\(authorizedContentEndpoint\)/g) || []).length,
    1,
    '主进程必须只消费一次同时完成授权与内容捕获的服务器信封',
  );
  assert.doesNotMatch(authorityHandler, /expectedContentSha256:\s*request\./,
    '主进程不得信任渲染层自报的内容指纹');
  assert.match(authorityHandler, /purpose === 'citation' \? 'evidence_chunk'/,
    '引用只能展示证据切块');
  assert.match(authorityHandler, /: 'original_bytes'/,
    '明确打开原件才读取原始字节');
  assert.match(mainProcessSourceText, /openAuthorizedContentSnapshot/);
  assert.match(exactOpenPolicySourceText, /exact-file-open-receipt-v1/);
  assert.match(exactOpenPolicySourceText, /createHash\('sha256'\)/);
  assert.match(exactOpenPolicySourceText, /assertAuthorizedContentBytes/);
  assert.match(exactOpenPolicySourceText, /isCitationView/);
  assert.match(exactOpenPolicySourceText, /content_hash_mismatch/);
  assert.match(exactOpenPolicySourceText, /symlink_rejected/);
  assert.doesNotMatch(mainProcessSourceText, /findSameNamedWorkspaceFile/);
  assert.doesNotMatch(mainProcessSourceText, /recovered stale path/);
});

test('撤销和恢复把完整持久化回执写入同一前台验收轨迹', () => {
  const receiptSourceText = readFileSync(new URL('./lib/documentLifecycleReceipt.ts', import.meta.url), 'utf8');
  assert.match(receiptSourceText, /export type DocumentLifecycleMutationReceipt/);
  assert.match(receiptSourceText, /vectorProjectionJobId: string/);
  assert.match(receiptSourceText, /sourceIds: string\[\]/);
  assert.match(receiptSourceText, /lifecycleVersions: Record<string, number>/);
  assert.match(receiptSourceText, /effectReceipts: DocumentLifecycleEffectReceipt\[\]/);
  assert.match(apiSourceText, /operation: 'revoke'/);
  assert.match(apiSourceText, /operation: 'restore'/);
  assert.match(receiptSourceText, /文件移动的持久化回执/);
  assert.match(sourceText, /yiyu:document-lifecycle-receipt/);
  assert.match(sourceText, /DQA-DOCUMENT-LIFECYCLE-UI-RECEIPT-v1/);
  assert.match(sourceText, /operation: 'restore'/);
  assert.match(sourceText, /operation: 'revoke'/);
});

test('普通成功正文分支也挂载同一安全引用列表', () => {
  const plainAnswerStart = sourceText.indexOf('if (shouldRenderPlainWorkspaceAnswer)');
  assert.notEqual(plainAnswerStart, -1, '未找到普通成功正文分支');
  const plainAnswerSection = sourceText.slice(plainAnswerStart, plainAnswerStart + 2_500);
  assert.match(plainAnswerSection, /<StreamingAnswerDocument/);
  assert.match(plainAnswerSection, /<WorkspaceAnswerEvidenceList/);
  assert.match(plainAnswerSection, /chips=\{answerExperienceEvidenceChips\}/);
  assert.match(plainAnswerSection, /evidence=\{msg\.evidence \|\| \[\]\}/);
});

test('引用定位点缺少回答或证据稳定编号时不生成伪编号', () => {
  assert.match(sourceText, /const stableCitationSuffix = msg\.id && chip\.id \? `\$\{msg\.id\}-\$\{chip\.id\}` : null/);
  assert.match(
    sourceText,
    /stableCitationSuffix \? `workspace-citation-open-\$\{stableCitationSuffix\}` : undefined/,
  );
});
