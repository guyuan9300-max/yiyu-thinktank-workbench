import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '../../../..');
const view = fs.readFileSync(
  path.join(here, 'StrategicClarificationView.tsx'),
  'utf8',
);
const brain = fs.readFileSync(path.join(here, 'StrategicBrainView.tsx'), 'utf8');
const api = fs.readFileSync(path.join(repoRoot, 'src/renderer/lib/api.ts'), 'utf8');
const backend = fs.readFileSync(path.join(repoRoot, 'backend/app/main.py'), 'utf8');
const db = fs.readFileSync(path.join(repoRoot, 'backend/app/db.py'), 'utf8');
const app = fs.readFileSync(path.join(repoRoot, 'src/renderer/App.tsx'), 'utf8');
const smartImport = fs.readFileSync(
  path.join(
    repoRoot,
    'src/renderer/components/smart_file_import/SmartFileImportModal.tsx',
  ),
  'utf8',
);

test('客户档案生产入口真实渲染六维故事网，而不是废弃澄清队列', () => {
  assert.match(brain, /\{ id: 'contradictions', label: '客户档案' \}/);
  const routeStart = brain.indexOf("activeTab === 'contradictions'");
  const routeEnd = brain.indexOf('</div>', routeStart);
  assert.ok(routeStart >= 0 && routeEnd > routeStart);
  assert.match(brain.slice(routeStart, routeEnd), /<StrategicClarificationView/);
  assert.match(view, /function NarrativePanel/);
  assert.match(view, /DIMENSION_ORDER\.map/);
  assert.doesNotMatch(brain.slice(routeStart, routeEnd), /ClarificationQueue/);
});

test('前台澄清等待规范回执，失败保留输入且成功携带当前故事网版本', () => {
  const parentStart = view.indexOf('const handleClarify = async');
  const parentEnd = view.indexOf('const handleRegenerateDimension', parentStart);
  const parent = view.slice(parentStart, parentEnd);
  assert.match(parent, /Promise<boolean>/);
  assert.match(parent, /const created = await submitClientNarrativeClarification/);
  assert.match(parent, /basedOnRev: Math\.max\(0, narrative\?\.rev \?\? 0\)/);
  assert.match(parent, /return true/);
  assert.match(parent, /return false/);
  assert.match(parent, /filter\(\(item\) => item\.id !== created\.id\)/);

  const cardStart = view.indexOf('function NarrativeDimensionCard');
  const cardEnd = view.indexOf('const KIND_META', cardStart);
  const card = view.slice(cardStart, cardEnd);
  assert.match(card, /clarifySubmitting/);
  assert.match(card, /const saved = await onClarify/);
  assert.match(card, /if \(!saved\) return/);
  assert.ok(
    card.indexOf('if (!saved) return') < card.indexOf("setClarifyText('')"),
    '失败时必须在清空输入前返回',
  );
  assert.match(card, /disabled=\{!clarifyText\.trim\(\) \|\| clarifySubmitting\}/);
  assert.match(card, /提交中…/);
});

test('切客户会重置运行态、隔离卡片草稿并拒绝迟到响应', () => {
  assert.match(view, /operationScopeRef/);
  assert.match(view, /generation: operationScopeRef\.current\.generation \+ 1/);
  assert.match(view, /regeneratingOperationRef/);
  assert.match(view, /regeneratingDimensionOperationsRef/);
  assert.match(view, /setRegenerating\(false\)/);
  assert.match(view, /setRegeneratingDimensions\(new Set\(\)\)/);
  assert.match(view, /operationScopeRef\.current\.generation === capturedGeneration/);
  assert.match(view, /key=\{`\$\{narrative\.clientId\}:\$\{key\}`\}/);
  assert.match(view, /用当前资料重新生成/);
  assert.match(view, /重新加载/);
});

test('旧叙事失效后重新生成成功会清除旧错误，不能同时展示成功内容和失败出口', () => {
  const start = view.indexOf('const handleRegenerate = async');
  const end = view.indexOf('return (', start);
  const handler = view.slice(start, end);
  const receipt = handler.indexOf('setNarrative(fresh)');
  const clearError = handler.indexOf('setError(null)', receipt);
  const loadClarifications = handler.indexOf(
    'listClientNarrativeClarifications(capturedClientId)',
    receipt,
  );
  assert.ok(receipt >= 0, '必须先采用权威重生回执');
  assert.ok(clearError > receipt, '采用新叙事后必须清除旧失效错误');
  assert.ok(
    loadClarifications < 0 || clearError < loadClarifications,
    '旧错误清理不能依赖后续澄清列表刷新成功',
  );
});

test('API 与新库镜像承载澄清生命周期，不另搭前台本地状态旁路', () => {
  assert.match(api, /export async function submitClientNarrativeClarification/);
  assert.match(api, /narrative\/clarifications/);
  assert.match(api, /basedOnRev\?: number/);
  assert.match(db, /clarifications_json TEXT NOT NULL DEFAULT '\[\]'/);
  assert.match(db, /clarifications_synced_at TEXT NOT NULL DEFAULT ''/);
  assert.match(backend, /business_command_lock\("narrative-clarifications", client_id\)/);
  assert.match(backend, /create_local_clarification/);
  assert.match(backend, /mark_pending_clarifications_applied/);
});

test('组织故事网先同步精确云端澄清再封印输入，失败不会用旧缓存冒充新生成', () => {
  const routeStart = backend.indexOf(
    '@app.post("/api/v1/clients/{client_id}/narrative/regenerate")',
  );
  const routeEnd = backend.indexOf(
    '# ── 数据中心加工层 Phase 1',
    routeStart,
  );
  assert.ok(routeStart >= 0 && routeEnd > routeStart);
  const route = backend.slice(routeStart, routeEnd);
  const cloudRead = route.indexOf(
    'f"/api/v1/clients/{client_id}/narrative/clarifications"',
  );
  const attach = route.indexOf('attach_mirrored_clarifications(');
  const manifest = route.indexOf('mirror_input_manifest = narrative_input_manifest');
  const model = route.indexOf('generate_narrative_dimensions(');
  assert.ok(cloudRead >= 0 && attach > cloudRead);
  assert.ok(manifest > attach && model > manifest);
  assert.match(route, /assert_narrative_input_manifest_current/);
  assert.match(route, /_finalize_consumed_clarifications\(record\)/);
  assert.doesNotMatch(
    route.slice(cloudRead, model),
    /except HTTPException:[\s\S]*attach_mirrored_clarifications/,
  );
});

test('每个故事网板块的上传按钮进入真实智能导入链，不再弹下一版占位提示', () => {
  assert.match(view, /import \{ SmartFileImportModal \}/);
  assert.match(view, /onUploadMaterial=\{\(\) => onUploadMaterial\(key\)\}/);
  assert.match(view, /<SmartFileImportModal/);
  assert.match(view, /clientId=\{selectedClientId \|\| undefined\}/);
  assert.match(view, /客户故事网 · \$\{DIMENSION_META\[importDimension\]\.label\}资料导入/);
  assert.match(view, /stats\.documents_created/);
  assert.doesNotMatch(view, /TODO\(post-M1\)/);
  assert.doesNotMatch(view, /下一版会直接在这里上传/);
  assert.doesNotMatch(view, /alert\(\s*`📤 上传/);
  assert.match(smartImport, /sessionTitle\?: string/);
  assert.match(smartImport, /title: sessionTitle \|\|/);
  assert.match(smartImport, /uploadSmartImportFile/);
  assert.match(smartImport, /commitSmartImportSession/);
});

test('下一步和推荐历史失败时诚实可重试，成功回执前不提前改前台状态', () => {
  const nextStart = view.indexOf('function MeetingActionItemsCard');
  const nextEnd = view.indexOf('function ActionRow', nextStart);
  const next = view.slice(nextStart, nextEnd);
  assert.match(next, /getNextSteps\(clientId\)/);
  assert.match(next, /\.catch\(\(error\) =>/);
  assert.match(next, /setLoadError/);
  assert.match(next, /下一步加载失败/);
  assert.match(next, /setReloadKey\(\(key\) => key \+ 1\)/);
  assert.match(next, /await logSuggestionAction/);
  assert.ok(
    next.indexOf('await logSuggestionAction') < next.indexOf('setItems((prev)'),
    '只有权威日志回执成功后才能移除前台建议',
  );
  assert.match(next, /flash\?\.\(\s*'error'/);
  assert.match(next, /busyFingerprintsRef/);

  const historyStart = view.indexOf('function SuggestionLogCard');
  const history = view.slice(historyStart);
  assert.match(history, /推荐历史加载失败/);
  assert.match(history, /await removeSuggestionLogEntry/);
  assert.ok(
    history.indexOf('await removeSuggestionLogEntry') < history.indexOf('setLog((prev)'),
    '找回权威回执成功前不能删除历史项',
  );
  assert.match(history, /找回失败，请重试/);
  assert.match(view, /refreshKey=\{refreshTodoKey \+ localRefreshKey\}/);
});

test('制定任务只有正式保存后才消费候选，取消草稿不会伪造已分配', () => {
  const nextStart = view.indexOf('function MeetingActionItemsCard');
  const nextEnd = view.indexOf('function ActionRow', nextStart);
  const next = view.slice(nextStart, nextEnd);
  const promoteStart = next.indexOf('const handlePromote');
  const promoteEnd = next.indexOf('if (loading)', promoteStart);
  const promote = next.slice(promoteStart, promoteEnd);
  assert.match(promote, /onPromote\(fakeTodo\)/);
  assert.doesNotMatch(promote, /writeLog\(/);
  assert.match(promote, /source: it\.kind === 'meeting' \? 'meeting_action' : it\.kind/);
  assert.match(promote, /raw_id: it\.rawId \|\| it\.fingerprint/);
  assert.match(promote, /suggestionFingerprint: it\.fingerprint/);
  assert.match(api, /kind:[^;]*'narrative_candidate'/);
  assert.match(app, /queuedUnifiedTodoPromotionRef\.current = todo/);
  assert.match(app, /const queuedTodo = queuedUnifiedTodoPromotionRef\.current/);
  assert.match(app, /queuedUnifiedTodoPromotionRef\.current = null/);
  assert.match(app, /promoteHandler\(queuedTodo\)/);
  assert.doesNotMatch(
    app,
    /setActiveTab\('tasks'\);\s*window\.setTimeout\(\(\) => promoteUnifiedTodoRef/,
  );
  assert.match(app, /pendingUnifiedTodoPromotionRef/);
  assert.match(app, /sourceType:\s*todo\.source === 'event_line'[\s\S]*:\s*todo\.source/);
  assert.match(app, /sourceId:\s*todo\.raw_id/);
  assert.match(app, /suggestionFingerprint: todo\.suggestionFingerprint \|\| todo\.raw_id/);
  const saveStart = app.indexOf('const savedTask = draftSnapshot.id');
  const saveEnd = app.indexOf('const saveWorkspaceStillVisible', saveStart);
  const save = app.slice(saveStart, saveEnd);
  assert.ok(saveStart >= 0 && saveEnd > saveStart);
  assert.match(save, /await createTask/);
  assert.match(save, /await logSuggestionAction/);
  assert.ok(
    save.indexOf('await createTask') < save.indexOf('await logSuggestionAction'),
    '只有正式任务创建回执成功后才能把建议记为已分配',
  );
  assert.match(app, /任务已创建，但(?:推荐历史|来源)回执未保存/);
  assert.match(backend, /_serialize_narrative_candidate_task_create/);
  assert.match(backend, /narrative-candidate-terminal/);
  assert.match(backend, /source_type = 'narrative_candidate'/);
  assert.match(backend, /action="promoted"/);
});

test('同一候选的首终态、任务创建和找回共享原子边界', () => {
  assert.match(backend, /business_command_locks: dict\[str, RLock\]/);
  assert.match(
    backend,
    /with business_command_lock\("narrative-candidate-terminal", lock_id\)/,
  );
  assert.match(backend, /recorded_action != action/);
  assert.match(backend, /对应的正式任务仍然存在/);
  assert.match(
    backend,
    /DELETE FROM narrative_suggestion_log[\s\S]*WHERE client_id = \? AND fingerprint = \?[\s\S]*c\.sandbox_id = \?/,
  );
});
