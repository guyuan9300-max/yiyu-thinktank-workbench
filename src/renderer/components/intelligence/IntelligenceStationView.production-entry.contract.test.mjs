import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '../../../..');
const appSource = fs.readFileSync(path.join(repoRoot, 'src/renderer/App.tsx'), 'utf8');
const apiSource = fs.readFileSync(path.join(repoRoot, 'src/renderer/lib/api.ts'), 'utf8');
const backendSource = fs.readFileSync(path.join(repoRoot, 'backend/app/main.py'), 'utf8');
const viewSource = fs.readFileSync(path.join(here, 'IntelligenceStationView.tsx'), 'utf8');
const sharedTypesSource = fs.readFileSync(path.join(repoRoot, 'src/shared/types.ts'), 'utf8');

test('资讯情报站生产入口唯一指向真实 IntelligenceStationView', () => {
  const routeStart = appSource.indexOf('topics_management: (');
  const routeEnd = appSource.indexOf('growth_handbook:', routeStart);
  assert.ok(routeStart >= 0 && routeEnd > routeStart);
  const route = appSource.slice(routeStart, routeEnd);
  assert.match(route, /<IntelligenceStationView/);
  assert.doesNotMatch(appSource, /components\/topics\/TopicsManagementView/);
  assert.doesNotMatch(route, /TopicsManagementView/);
});

test('正常资讯读取不触发演示数据导入', () => {
  const topicsStart = backendSource.indexOf('@app.get("/api/v1/topics"');
  const profilesStart = backendSource.indexOf('@app.get("/api/v1/intelligence/profiles"');
  const runDueStart = backendSource.indexOf('@app.post("/api/v1/intelligence/profiles/run-due"');
  assert.ok(topicsStart >= 0 && profilesStart > topicsStart && runDueStart > profilesStart);
  assert.doesNotMatch(backendSource.slice(topicsStart, profilesStart), /import_sync_intelligence_demo/);
  assert.doesNotMatch(backendSource.slice(profilesStart, runDueStart), /import_sync_intelligence_demo/);
});

test('旧画像自动检查失败不会在 API 客户端伪装成零结果成功', () => {
  const start = apiSource.indexOf('export async function runDueIntelligenceProfiles');
  const end = apiSource.indexOf('export async function refreshIntelligenceProfile', start);
  assert.ok(start >= 0 && end > start);
  const implementation = apiSource.slice(start, end);
  assert.match(implementation, /return request/);
  assert.doesNotMatch(implementation, /catch/);
  assert.doesNotMatch(implementation, /triggeredCount:\s*0/);
});

test('真实资讯情报站不再跳过 TypeScript 检查', () => {
  assert.doesNotMatch(viewSource, /@ts-nocheck/);
  assert.match(viewSource, /createIntelligenceScopeLifecycle/);
});

test('客户和项目模块均由服务器真实状态构成工作对象', () => {
  const start = backendSource.indexOf('def list_intelligence_work_objects');
  const end = backendSource.indexOf('@app.get("/api/v1/intelligence/items"', start);
  assert.ok(start >= 0 && end > start);
  const endpoint = backendSource.slice(start, end);
  assert.match(endpoint, /FROM project_modules pm/);
  assert.match(endpoint, /get_search_intent_status_for_scope/);
  assert.match(endpoint, /get_candidate_supply_status_for_scope/);
  assert.match(endpoint, /type="project_module"/);
  assert.match(endpoint, /projectModuleId=module_id/);
});

test('切换工作空间会关闭旧弹窗并丢弃迟到的交互响应', () => {
  const resetStart = viewSource.indexOf('useLayoutEffect(() => {');
  const resetEnd = viewSource.indexOf('const loadShell = useCallback', resetStart);
  const reset = viewSource.slice(resetStart, resetEnd);
  for (const expected of [
    'setQuestionItem(null)',
    'setDismissTarget(null)',
    'setFollowTarget(null)',
    'setTaskDraftTarget(null)',
    'setClarificationTarget(null)',
    'setPendingItemId(\'\')',
  ]) assert.match(reset, new RegExp(expected.replace(/[()[\]']/g, '\\$&')));

  for (const handlerName of [
    'confirmClarification',
    'confirmDismiss',
    'confirmFollow',
    'handlePromoteToTask',
    'confirmCreateTask',
    'handleAskQuestion',
  ]) {
    const start = viewSource.indexOf(`function ${handlerName}`);
    assert.ok(start >= 0, `${handlerName} must exist`);
    const nextHandler = viewSource.indexOf('\n  function ', start + 12);
    const handler = viewSource.slice(start, nextHandler > start ? nextHandler : undefined);
    assert.match(handler, /captureViewScopeGuard\(\)/, `${handlerName} must freeze the rendered scope`);
    assert.match(handler, /scopeGuard\.isCurrent\(\)/, `${handlerName} must reject late responses`);
  }
});

test('不采纳多选原因与转任务幂等回执进入真实后端合同', () => {
  assert.match(viewSource, /reasonCodes: dismissReasons/);
  assert.match(sharedTypesSource, /reasonCodes\?: IntelligenceDismissReasonCode\[\]/);
  assert.match(backendSource, /"reasonCodes": reason_codes/);
  assert.match(backendSource, /@serialize_business_command\("intelligence-item-task", "item_id"\)/);
  assert.match(backendSource, /source_type = 'intelligence_item'/);
  assert.match(backendSource, /建议标签（当前标签库尚未收录）/);
  const promoteStart = viewSource.indexOf('async function handlePromoteToTask');
  const promoteEnd = viewSource.indexOf('async function confirmCreateTask', promoteStart);
  const promoteHandler = viewSource.slice(promoteStart, promoteEnd);
  assert.match(promoteHandler, /getIntelligenceTaskDraft\(item\.id\)/);
  assert.doesNotMatch(promoteHandler, /getCandidateTaskPlan|promoteCandidateTasks|topicCandidateId/);
});

test('连续追问把同一情报的最近对话传给模型', () => {
  assert.match(viewSource, /history: visibleMessages/);
  assert.match(backendSource, /raw_history = \(payload or \{\}\)\.get\("history"\)/);
  assert.match(backendSource, /同一情报的最近对话/);
  assert.match(backendSource, /raw_history\[-8:\]/);
});

test('空列表呈现真实五态且 KPI 使用服务器全量统计', () => {
  const emptyStart = viewSource.indexOf('function EmptyState');
  const emptyEnd = viewSource.indexOf('function IntelligenceField', emptyStart);
  const emptyState = viewSource.slice(emptyStart, emptyEnd);
  assert.doesNotMatch(emptyState, /return null/);
  assert.match(emptyState, /还没有可监测的客户或项目/);
  assert.match(emptyState, /正在研究/);
  assert.match(emptyState, /最近一次研究未能稳定完成/);
  assert.match(emptyState, /尚未开始研究/);
  assert.match(emptyState, /本轮没有形成可展示的正式情报/);
  assert.match(emptyState, /onRefresh\(contentKind\)/);

  assert.match(viewSource, /const kpiStats = itemStats/);
  assert.doesNotMatch(viewSource, /const kpiStats = \(\(\) =>/);
  assert.match(backendSource, /AS today_new/);
  assert.match(backendSource, /AS pending/);
  assert.match(backendSource, /AS following/);
  assert.match(backendSource, /AS converted/);
  assert.match(sharedTypesSource, /stats:\s*\{\s*todayNew: number;\s*pending: number;\s*following: number;\s*converted: number;/s);
});

test('品牌监测所有直接 ID 入口先冻结并核验工作空间归属', () => {
  const helperStart = backendSource.indexOf('def _resolve_sentiment_scope');
  const refreshStart = backendSource.indexOf('@app.post("/api/v1/intelligence/sentiment/refresh"', helperStart);
  assert.ok(helperStart >= 0 && refreshStart > helperStart);
  const helper = backendSource.slice(helperStart, refreshStart);
  assert.match(helper, /_active_workspace_context_snapshot/);
  assert.match(helper, /require_client_in_workspace/);
  assert.match(helper, /JOIN sandboxes s ON s\.id = c\.sandbox_id/);
  assert.match(helper, /explicit_client_row\["id"\].*client_row\["id"\]/s);

  for (const route of [
    'refresh_sentiment_endpoint',
    'list_sentiment_items_endpoint',
    'sentiment_profile_endpoint',
    'recompute_sentiment_themes_endpoint',
    'list_sentiment_themes_endpoint',
    'sentiment_gap_endpoint',
    'sentiment_strategy_preview_endpoint',
    'recompute_brand_audit_endpoint',
    'get_brand_audit_endpoint',
  ]) {
    const start = backendSource.indexOf(`def ${route}`);
    assert.ok(start >= 0, `${route} must exist`);
    const nextRoute = backendSource.indexOf('\n    @app.', start + 10);
    const endpoint = backendSource.slice(start, nextRoute > start ? nextRoute : undefined);
    assert.match(endpoint, /_resolve_sentiment_scope\(/, `${route} must authorize its scope`);
  }
  assert.match(backendSource, /_fetch_intelligence_item_or_404\(\s*item_id,/s);
});

test('品牌监测切换对象会清空旧状态并丢弃迟到响应', () => {
  assert.match(viewSource, /sentimentScopeGenerationRef/);
  assert.match(viewSource, /sentimentReloadGenerationRef/);
  const panelStart = viewSource.indexOf('function SentimentMonitorPanel');
  const cardStart = viewSource.indexOf('function SentimentItemCard', panelStart);
  const panel = viewSource.slice(panelStart, cardStart);
  for (const reset of [
    'setProfile(null)',
    'setItems([])',
    'setAudit(null)',
    'setLastRefresh(null)',
    'onProfileChange?.(null)',
    'onNegativeCountChange?.(0)',
  ]) {
    assert.ok(panel.includes(reset), `${reset} must run when the scope changes`);
  }
  for (const handler of [
    'handleRecomputeAudit',
    'handleRefresh',
    'handleFeedback',
  ]) {
    const start = panel.indexOf(`const ${handler}`);
    assert.ok(start >= 0, `${handler} must exist`);
    const nextHandler = panel.indexOf('\n  const ', start + 10);
    const body = panel.slice(start, nextHandler > start ? nextHandler : undefined);
    assert.match(body, /sentimentScopeGenerationRef\.current/);
    assert.match(body, /isCurrent\(\)/);
  }
  const topStart = viewSource.indexOf('const handleTopRefreshSentiment');
  const topEnd = viewSource.indexOf('const activeRefreshRuns', topStart);
  const topHandler = viewSource.slice(topStart, topEnd);
  assert.match(topHandler, /captureViewScopeGuard\(\)/);
  assert.match(topHandler, /scopeGuard\.isCurrent\(\)/);
});

test('舆情处置的确认、已处理和恢复生命周期均有真实前台入口', () => {
  assert.match(viewSource, /trigger\('confirm_negative'\)/);
  assert.match(viewSource, /trigger\('mark_resolved'\)/);
  assert.match(viewSource, /trigger\('restore'\)/);
  assert.match(viewSource, /已处理负面/);
  assert.match(viewSource, /item\.userStatus === 'resolved'/);
  assert.match(viewSource, /item\.userStatus === 'confirmed_negative'/);
});
