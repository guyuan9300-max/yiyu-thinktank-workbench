import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const appSource = await fs.readFile(path.join(here, 'App.tsx'), 'utf8');
const mainSource = await fs.readFile(path.join(here, '../main/main.ts'), 'utf8');
const apiSource = await fs.readFile(path.join(here, 'lib/api.ts'), 'utf8');
const contradictionSource = await fs.readFile(
  path.join(here, 'components/client_workspace/ContradictionAlertPanel.tsx'),
  'utf8',
);
const glossarySource = await fs.readFile(
  path.join(here, 'components/strategic_accompaniment/GlossaryAttributeReviewSection.tsx'),
  'utf8',
);
const strategicBrainSource = await fs.readFile(
  path.join(here, 'components/strategic_accompaniment/StrategicBrainView.tsx'),
  'utf8',
);
const fileSearchPanelSource = await fs.readFile(
  path.join(here, 'components/data_center/FileSearchResultPanel.tsx'),
  'utf8',
);
const fileSearchPresentationSource = await fs.readFile(
  path.join(here, '../shared/workspaceFileSearchPresentation.ts'),
  'utf8',
);

test('数据中心正文读取只能消费一次原子授权内容信封', () => {
  const helperStart = appSource.indexOf('async function getAuthoritativeDocumentText(');
  const helperEnd = appSource.indexOf('\nfunction saveFileAsBridge(', helperStart);
  assert.notEqual(helperStart, -1, '缺少统一的权威正文读取门');
  assert.notEqual(helperEnd, -1, '无法定位权威正文读取门边界');
  const helper = appSource.slice(helperStart, helperEnd);

  assert.equal((appSource.match(/\bgetDocumentText\s*\(/g) || []).length, 0,
    'App.tsx 仍有绕过原子授权内容门的 getDocumentText');
  assert.equal((appSource.match(/\bgetDocumentAuthorityReceipt\s*\(/g) || []).length, 0,
    'App.tsx 仍在用两张回执夹一次正文读取的伪原子流程');
  assert.equal((helper.match(/getAuthorizedDocumentText\s*\(/g) || []).length, 1,
    '统一正文门必须且只能消费一次 authorized-content');
  assert.match(helper, /return getAuthorizedDocumentText\(clientId, documentId, purpose\)/);
  assert.match(apiSource, /@deprecated[\s\S]{0,260}getDocumentAuthorityReceipt/,
    '旧回执导出必须清楚标注只允许兼容显示或预检');
  assert.match(apiSource, /@deprecated[\s\S]{0,260}getDocumentText/,
    '旧正文导出必须清楚标注禁止数据中心新代码调用');
});

test('资料链接、工作台和搜索结果不得退回裸路径打开或定位', () => {
  const forbidden = [
    /openPathBridge\(\s*run\.documentPath/,
    /openPathBridge\(\s*clientLinkMaterialRun\.documentPath/,
    /revealInFinderBridge\(\s*openPath\s*\)/,
    /revealInFinderBridge\(\s*path\s*\)\.then\(\(opened\)/,
    /openPathBridge\(\s*chip\.path/,
    /window\.yiyuWorkbench\.openPath\(\s*att\.path/,
    /openPathBridge\(\s*result\.path/,
    /revealInFinderBridge\(\s*result\.path/,
    /readTextFile\(\s*card\.surrogateMdPath/,
  ];
  for (const pattern of forbidden) {
    assert.doesNotMatch(appSource, pattern);
  }
  assert.doesNotMatch(appSource, /onOpenOriginal[\s\S]{0,900}purpose:\s*'semantic_search'/,
    '用户明确点击“打开原文”不得冒充后台语义检索读取');
  assert.match(appSource, /权威文件定位接口尚未接通，已禁止按旧路径定位/,
    'Finder 权威接口缺失时必须向用户明确失败关闭');
  assert.match(appSource, /handleOpenAttachmentChip[\s\S]{0,900}openAuthoritativeDocumentById\s*\(/,
    '任务附件必须通过稳定文档编号进入 DQA 打开入口');
  assert.match(appSource, /attachmentClientId[\s\S]{0,700}openAuthoritativeDocumentById\s*\(/,
    '任务列表附件必须通过稳定文档编号进入 DQA 打开入口');
  assert.match(appSource, /handleOpenMemoryCard[\s\S]{0,900}openAuthoritativeDocumentById\s*\(/,
    '记忆卡片必须通过服务端返回的稳定文档编号进入 DQA 打开入口');
  assert.match(appSource, /原文身份待修复/,
    '旧记忆缺少稳定文档编号时必须明确失败关闭');
  assert.doesNotMatch(appSource, /readTextFile\(\s*card\.surrogateMdPath/,
    '记忆卡片不得退回按 surrogate 路径读取');
});

test('冲突、事实澄清和重复资料页面不得用数据中心路径调用 generic openPath', () => {
  for (const [label, source] of [
    ['冲突面板', contradictionSource],
    ['事实澄清', glossarySource],
    ['重复资料', strategicBrainSource],
  ]) {
    assert.doesNotMatch(source, /window\.yiyuWorkbench\.openPath\s*\(/,
      `${label} 仍在用裸路径打开数据中心资料`);
  }
  assert.match(glossarySource, /openAuthoritativeDocumentById\s*\(/,
    '事实澄清的稳定文档编号必须进入 DQA 打开入口');
  assert.match(strategicBrainSource, /openAuthoritativeDocumentById\s*\(/,
    '重复资料的稳定文档编号必须进入 DQA 打开入口');
  assert.match(contradictionSource, /没有文档稳定编号；权威打开暂不可用/,
    '只有旧路径的冲突记录必须明确停用打开动作');
});

test('资料卡片打开和加入对话只依赖稳定编号，不得把服务器路径带入草稿', () => {
  assert.match(appSource, /const canOpen = Boolean\(documentId\)/,
    '合法资料能否发起打开必须由稳定文档编号决定，不能继续依赖 path');
  assert.doesNotMatch(appSource, /const canOpen = Boolean\(path\) && hasOpenableFile\(path\)/,
    '清空服务器路径后，合法资料不得因此被前台禁用');
  assert.doesNotMatch(appSource, /const canOpen = Boolean\(openPath\) && hasOpenableFile\(openPath\)/,
    '检索结果也不得用 renderer 可见路径判断是否可打开');

  const attachStart = appSource.indexOf('const attachDocumentReferenceToComposer =');
  const attachEnd = appSource.indexOf('\n    const handleAttachCitationToComposer', attachStart);
  assert.notEqual(attachStart, -1, '缺少资料加入对话入口');
  assert.notEqual(attachEnd, -1, '无法定位资料加入对话入口边界');
  const attachSection = appSource.slice(attachStart, attachEnd);
  assert.doesNotMatch(attachSection, /params:\s*\{[^}]*path:/,
    '已入库资料的加入对话参数不得再接收服务器路径');
  assert.match(attachSection, /path:\s*''/,
    '兼容旧前台状态时也必须把路径固定清空');
  assert.match(appSource, /attachDocumentReferenceToComposer\(\{ documentId, fileLabel \}\)/,
    '资料卡片加入对话只能传稳定文档编号与展示名称');
});

test('文件检索的展示、分组和打开不得以服务器路径充当身份或能力', () => {
  assert.doesNotMatch(fileSearchPresentationSource, /firstNonMarkdownPath|firstPath\(/,
    '搜索结果不得再通过服务器路径证明原件存在');
  assert.doesNotMatch(fileSearchPresentationSource, /return `path:|return `title:/,
    '搜索分组不得用路径或标题冒充权威身份');
  assert.match(fileSearchPresentationSource, /if \(!cleanText\(hit\.documentId\)\) return false/,
    '缺少稳定文档编号的搜索结果必须失败关闭');
  assert.doesNotMatch(fileSearchPanelSource, /machineReadableFallback|hit\.markdownPath/,
    '打开按钮不得因机读稿路径存在而绕过原件能力裁决');
  assert.match(fileSearchPanelSource, /openDisabled = !String\(hit\.documentId \|\| ''\)\.trim\(\)/,
    '打开按钮必须以稳定文档编号为最低门槛');
  assert.doesNotMatch(appSource, /originalCandidates|hit\.originalPath, hit\.managedPath, hit\.path/,
    '前台点击打开原件不得再次解析服务器路径');
  assert.match(appSource, /当前结果缺少稳定文档编号，已禁止按旧路径打开/);
  assert.doesNotMatch(appSource, /const lowered = \(path \|\| ''\)\.toLowerCase\(\)/,
    '受管路径清空后，智能编辑入口不得退化');
  assert.match(appSource, /const declaredKind = \(kind \|\| ''\)\.toLowerCase\(\)/,
    '智能编辑入口只能用服务端类型和展示名称识别 Word 能力');
});

test('主进程只消费一次原子授权内容且把引用与原件分成两种表示', () => {
  const handlerStart = mainSource.indexOf("ipcMain.handle('yiyu-workbench:openPathWithReceipt'");
  const handlerEnd = mainSource.indexOf("ipcMain.handle('yiyu-workbench:openPath'", handlerStart + 1);
  assert.notEqual(handlerStart, -1, '缺少主进程权威打开入口');
  assert.notEqual(handlerEnd, -1, '无法定位主进程权威打开入口边界');
  const handler = mainSource.slice(handlerStart, handlerEnd);

  assert.equal((handler.match(/requestBackendJson<unknown>\(authorizedContentEndpoint\)/g) || []).length, 1,
    '系统打开只能消费一次原子裁决并捕获内容的服务器信封');
  assert.doesNotMatch(handler, /authorityEndpoint|revalidateBeforeOpen/,
    '不得用两张生命周期回执夹一次路径读取来冒充原子授权');
  assert.match(handler, /purpose === 'citation' \? 'evidence_chunk'/,
    '引用必须读取精确证据片段');
  assert.match(handler, /: 'original_bytes'/,
    '明确打开原件才允许读取原始字节');
  assert.match(handler, /parseAuthorizedContentEnvelope\(rawEnvelope/);
  assert.match(handler, /knowledgeDocumentId,/);
  assert.match(handler, /v2DocumentId,/);
  assert.match(handler, /openAuthorizedContentSnapshot\(/);
  assert.doesNotMatch(handler, /targetPath:\s*request\./,
    '主进程不得信任 renderer 自报的资料路径');
  assert.doesNotMatch(handler, /expectedContentSha256:\s*request\./,
    '主进程不得信任 renderer 自报的内容指纹');
  assert.match(handler,
    /answerMessageId,\s*citationId,\s*evidenceId,\s*knowledgeDocumentId,\s*v2DocumentId,\s*representation/s,
    '解析原子信封时必须绑定回答、引用、证据、知识版本、二代文档和内容表示');
  assert.match(handler, /requestedPath:\s*''/,
    '主进程不得把受管源路径回传 renderer');
  assert.match(handler, /openedPath:\s*''/,
    '主进程不得把只读快照路径回传 renderer');
});

test('权威打开缓存具备失败清理和受控过期清扫', () => {
  assert.match(mainSource, /cleanupExpiredAuthorityOpenSnapshots\(/,
    '桌面启动时必须清理过期权威快照');
  assert.match(mainSource, /authority-open-cache/);
  const genericHandlerStart = mainSource.indexOf("ipcMain.handle('yiyu-workbench:openPath'");
  const genericHandlerEnd = mainSource.indexOf("// --- File watcher", genericHandlerStart);
  const genericHandler = mainSource.slice(genericHandlerStart, genericHandlerEnd);
  assert.match(genericHandler, /openGenericUserFile\s*\(/,
    'generic openPath 必须经过受管根拦截器');
});

test('所有通用文件 IPC 必须共享同一组受管根拦截器', () => {
  const managedRootsStart = mainSource.indexOf('const MANAGED_AUTHORITY_FILE_ROOTS = [');
  const managedRootsEnd = mainSource.indexOf('\n];', managedRootsStart);
  assert.notEqual(managedRootsStart, -1, '缺少统一受管根清单');
  assert.notEqual(managedRootsEnd, -1, '无法定位统一受管根清单边界');
  const managedRoots = mainSource.slice(managedRootsStart, managedRootsEnd);
  for (const managedRoot of [
    'authority-open-cache',
    'client_workspace',
    'blob_storage',
    'cloud-data',
    'vector_store',
    '.trash',
    '.yiyu_restore_stage',
  ]) {
    assert.match(managedRoots, new RegExp(managedRoot.replace('.', '\\.')),
      `统一受管根清单缺少 ${managedRoot}`);
  }

  const handlerBody = (channel) => {
    const start = mainSource.indexOf(`ipcMain.handle('${channel}'`);
    const end = mainSource.indexOf('\nipcMain.handle(', start + 1);
    assert.notEqual(start, -1, `缺少 ${channel} 处理器`);
    return mainSource.slice(start, end < 0 ? mainSource.length : end);
  };

  const openPathHandler = handlerBody('yiyu-workbench:openPath');
  assert.match(openPathHandler, /openGenericUserFile\s*\(/);
  assert.match(openPathHandler, /MANAGED_AUTHORITY_FILE_ROOTS/);

  for (const channel of [
    'yiyu-workbench:readTextFile',
    'yiyu-workbench:watchFile',
    'yiyu-workbench:unwatchFile',
    'yiyu-workbench:revealInFinder',
    'yiyu-workbench:saveFileAs',
  ]) {
    const handler = handlerBody(channel);
    assert.match(handler, /resolveGenericUserFilePath\s*\(/,
      `${channel} 必须先解析并拦截受管路径`);
    assert.match(handler, /MANAGED_AUTHORITY_FILE_ROOTS/,
      `${channel} 必须复用统一受管根清单`);
  }
});
