import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '../../../..');
const viewSource = fs.readFileSync(path.join(here, 'IntelligenceStationView.tsx'), 'utf8');
const apiSource = fs.readFileSync(path.join(repoRoot, 'src/renderer/lib/api.ts'), 'utf8');
const appSource = fs.readFileSync(path.join(repoRoot, 'src/renderer/App.tsx'), 'utf8');
const sharedTypesSource = fs.readFileSync(path.join(repoRoot, 'src/shared/types.ts'), 'utf8');
const backendMainSource = fs.readFileSync(path.join(repoRoot, 'backend/app/main.py'), 'utf8');

test('INTEL-AUTO-001 exposes one typed auto-due client for timely intelligence only', () => {
  assert.match(apiSource, /export async function autoRefreshIntelligenceDue\(payload: IntelligenceAutoRefreshDuePayload\)/);
  assert.match(apiSource, /'\/api\/v1\/intelligence\/auto-refresh-due'/);
  const payloadContract = sharedTypesSource.slice(
    sharedTypesSource.indexOf('export interface IntelligenceAutoRefreshDuePayload'),
    sharedTypesSource.indexOf('export interface IntelligenceAutoRefreshDueResultItem'),
  );
  assert.match(payloadContract, /Array<'timely_intelligence'>/);
  assert.doesNotMatch(payloadContract, /profile_completion/);
});

test('INTEL-AUTO-001 effect resets by sandbox, organization, and selected client scope', () => {
  const effectStart = viewSource.indexOf("const selectedClientId = selectedWorkObject?.type === 'client'");
  const effectEnd = viewSource.indexOf('useEffect(() => {\n    if (activeRefreshRuns.length', effectStart);
  assert.ok(effectStart > 0 && effectEnd > effectStart, 'auto-due effect must remain wired before refresh polling');
  const effectSource = viewSource.slice(effectStart, effectEnd);
  assert.match(effectSource, /workspaceSandboxId/);
  assert.match(effectSource, /workspaceOrganizationId/);
  assert.match(effectSource, /selectedClientId \|\| 'all-clients'/);
  assert.match(effectSource, /contentKinds: \['timely_intelligence'\]/);
  assert.doesNotMatch(effectSource, /profile_completion/);
  assert.match(appSource, /workspaceSandboxId=\{workspacesState\?\.activeSandboxId \|\| ''\}/);
  assert.match(appSource, /workspaceOrganizationId=\{activeWorkspaceRecord\?\.organizationId \|\| ''\}/);
});

test('INTEL-AUTO-001 keeps queued receipts distinct from completed work', () => {
  assert.match(sharedTypesSource, /receiptStatus\?: 'queued' \| 'running' \| null/);
  assert.match(sharedTypesSource, /reusedReceipt\?: boolean/);
  assert.match(sharedTypesSource, /redispatchedReceipt\?: boolean/);
  assert.match(sharedTypesSource, /scopeReceiptHash\?: string \| null/);
  assert.match(sharedTypesSource, /status: 'queued' \| 'completed' \| 'no_results' \| 'failed'/);
  assert.match(viewSource, /result\.status === 'queued'/);
});

test('INTEL-AUTO-001 discards late or cross-workspace auto-due responses', () => {
  const effectStart = viewSource.indexOf("const selectedClientId = selectedWorkObject?.type === 'client'");
  const effectEnd = viewSource.indexOf('useEffect(() => {\n    if (activeRefreshRuns.length', effectStart);
  const effectSource = viewSource.slice(effectStart, effectEnd);
  assert.match(effectSource, /autoRefreshDueRequestGenerationRef\.current === localRequestGeneration/);
  assert.match(effectSource, /mountedForThisRequest/);
  assert.match(effectSource, /result\.workspaceSandboxId === workspaceSandboxId/);
  assert.match(effectSource, /result\.workspaceOrganizationId === workspaceOrganizationId/);
  assert.match(effectSource, /item\.requestGeneration === result\.requestGeneration/);
  assert.match(effectSource, /item\.scopeReceiptHash/);
  assert.match(effectSource, /if \(!isCurrentRequest \|\| !responseMatchesFrozenScope\) return/);
  assert.match(effectSource, /mountedForThisRequest = false/);
});

test('INTEL-AUTO-002 requires request generation on every server result item', () => {
  const resultItemContract = sharedTypesSource.slice(
    sharedTypesSource.indexOf('export interface IntelligenceAutoRefreshDueResultItem'),
    sharedTypesSource.indexOf('export interface IntelligenceAutoRefreshDueResult {'),
  );
  assert.match(resultItemContract, /requestGeneration: string;/);
  assert.doesNotMatch(resultItemContract, /requestGeneration\?:/);
  assert.match(backendMainSource, /requestGeneration=request_generation/);
  assert.match(backendMainSource, /"requestGeneration": request_generation/);
});

test('INTEL-AUTO-003 workspace generation guards list loads and every delayed refresh', () => {
  const guardStart = viewSource.indexOf('const renderedViewScopeKey = [');
  const guardEnd = viewSource.indexOf('const selectedWorkObject = useMemo', guardStart);
  const guardSource = viewSource.slice(guardStart, guardEnd);
  assert.match(guardSource, /workspaceSandboxId \|\| 'no-sandbox'/);
  assert.match(guardSource, /workspaceOrganizationId \|\| 'no-organization'/);
  assert.match(guardSource, /selectedScopeKey/);
  assert.match(guardSource, /scopeLifecycleRef\.current\.transitionScope\(renderedViewScopeKey\)/);
  assert.match(guardSource, /mountedRef\.current/);

  const resetStart = viewSource.indexOf('useLayoutEffect(() => {');
  const resetEnd = viewSource.indexOf('const loadShell = useCallback', resetStart);
  const resetSource = viewSource.slice(resetStart, resetEnd);
  for (const reset of [
    'setItems([])',
    'setCandidateSamples([])',
    'setTotal(0)',
    'setRefreshRuns([])',
    'setRefreshingKind(null)',
    'setManualRefreshingKind(null)',
    'setLoading(false)',
  ]) assert.match(resetSource, new RegExp(reset.replace(/[()[\]]/g, '\\$&')));
  assert.match(resetSource, /invalidateLane\('items'\)/);
  assert.match(resetSource, /invalidateLane\('refreshRuns'\)/);
  assert.match(resetSource, /invalidateLane\('manualRefresh'\)/);
  assert.match(resetSource, /clearTimeout/);
  assert.match(resetSource, /clearInterval/);
  assert.match(resetSource, /\[renderedViewScopeKey\]/);

  const loadStart = viewSource.indexOf('const loadItems = useCallback');
  const loadEnd = viewSource.indexOf('const loadRefreshRuns = useCallback', loadStart);
  const loadSource = viewSource.slice(loadStart, loadEnd);
  assert.match(loadSource, /const scopeGuard = captureViewScopeGuard\(\)/);
  assert.match(loadSource, /beginLane\('items'\)/);
  assert.match(loadSource, /loadToken\.isCurrent\(\)/);
  assert.match(loadSource, /if \(!isCurrentLoad\(\)\) return;/);
  assert.ok(
    loadSource.indexOf('if (!isCurrentLoad()) return;') < loadSource.indexOf('setItems(response.items)'),
    'scope and latest-request guard must run before setItems',
  );

  const timerStart = viewSource.indexOf('function scheduleBackgroundRefreshChecks');
  const timerEnd = viewSource.indexOf('async function handleRefreshSupply', timerStart);
  const timerSource = viewSource.slice(timerStart, timerEnd);
  assert.match(timerSource, /\[2500, 8000, 15000\]/);
  assert.match(timerSource, /const scopeGuard = captureViewScopeGuard\(\)/);
  assert.ok(
    timerSource.indexOf('if (!scopeGuard.isCurrent()) return;') < timerSource.indexOf('loadItems({ silent: true })'),
    'workspace guard must run before delayed list reload',
  );
});

test('INTEL-AUTO-004 manual refresh cannot schedule timers or reload after scope switch', () => {
  const refreshStart = viewSource.indexOf('async function handleRefreshSupply');
  const refreshEnd = viewSource.indexOf('async function handleSaveFocus', refreshStart);
  const refreshSource = viewSource.slice(refreshStart, refreshEnd);
  assert.match(refreshSource, /const scopeGuard = captureViewScopeGuard\(\)/);
  assert.match(refreshSource, /beginLane\('manualRefresh'\)/);
  assert.match(refreshSource, /const isCurrentOperation = \(\) => scopeGuard\.isCurrent\(\) && operationToken\.isCurrent\(\)/);
  const awaitIndex = refreshSource.indexOf('await refreshIntelligenceSupply');
  const guardIndex = refreshSource.indexOf('if (!isCurrentOperation()) return;', awaitIndex);
  const scheduleIndex = refreshSource.indexOf('scheduleBackgroundRefreshChecks', awaitIndex);
  const loadIndex = refreshSource.indexOf('loadItems({ silent: true })', awaitIndex);
  assert.ok(awaitIndex >= 0 && guardIndex > awaitIndex, 'manual response must be checked after await');
  assert.ok(guardIndex < scheduleIndex, 'scope guard must precede timer scheduling');
  assert.ok(guardIndex < loadIndex, 'scope guard must precede list reload');
  assert.match(refreshSource, /if \(isCurrentOperation\(\)\) \{\s*setManualRefreshingKind\(null\);\s*scopeLifecycleRef\.current\.invalidateLane\('manualRefresh'\)/s);
});

test('INTEL-AUTO-005 refresh runs and polling are rebuilt for the exact rendered scope', () => {
  const runsStart = viewSource.indexOf('const loadRefreshRuns = useCallback');
  const runsEnd = viewSource.indexOf('useEffect(() => {\n    void loadShell()', runsStart);
  const runsSource = viewSource.slice(runsStart, runsEnd);
  assert.match(runsSource, /workObjectType: selectedWorkObject\?\.type/);
  assert.match(runsSource, /workObjectId: selectedWorkObject\?\.id/);
  assert.match(runsSource, /runs\.some\(\(run\) => run\.scopeType !== selectedWorkObject\.type \|\| run\.scopeId !== selectedWorkObject\.id\)/);
  assert.match(runsSource, /renderedViewScopeKey/);

  const pollStart = viewSource.indexOf('if (activeRefreshRuns.length === 0) return undefined;');
  const pollEnd = viewSource.indexOf('function changeScope', pollStart);
  const pollSource = viewSource.slice(pollStart, pollEnd);
  assert.match(pollSource, /activeRefreshIntervalRef\.current = timer/);
  assert.match(pollSource, /renderedViewScopeKey/);
});

test('INTEL-AUTO-006 rejects inconsistent queued and skipped counts', () => {
  const effectStart = viewSource.indexOf("const selectedClientId = selectedWorkObject?.type === 'client'");
  const effectEnd = viewSource.indexOf('useEffect(() => {\n    if (activeRefreshRuns.length', effectStart);
  const effectSource = viewSource.slice(effectStart, effectEnd);
  assert.match(effectSource, /const queuedResultCount = result\.results\.filter\(\(item\) => item\.queued\)\.length/);
  assert.match(effectSource, /result\.queuedCount === queuedResultCount/);
  assert.match(effectSource, /result\.skippedCount === result\.results\.length - queuedResultCount/);
  assert.match(effectSource, /result\.queuedCount \+ result\.skippedCount === result\.results\.length/);
  assert.match(effectSource, /&& responseCountsAreConsistent/);
});

test('INTEL-AUTO-007 persisted client selection is workspace-scoped and stale ids cannot cross the request boundary', () => {
  assert.match(
    viewSource,
    /const workObjectStorageScope = \[\s*workspaceSandboxId \|\| 'local',\s*workspaceOrganizationId \|\| 'local'/,
  );
  assert.match(viewSource, /selectedWorkObjectStorageKey/);
  assert.match(viewSource, /mruWorkObjectStorageKey/);
  assert.match(
    viewSource,
    /if \(selectedScopeKey === 'all' \|\| workObjects\.length === 0 \|\| selectedWorkObject\) return;/,
  );
  assert.match(viewSource, /localStorage\.removeItem\(selectedWorkObjectStorageKey\)/);

  const effectStart = viewSource.indexOf("const selectedClientId = selectedWorkObject?.type === 'client'");
  const effectEnd = viewSource.indexOf('useEffect(() => {\n    if (activeRefreshRuns.length', effectStart);
  const effectSource = viewSource.slice(effectStart, effectEnd);
  assert.match(effectSource, /selectedWorkObject\.id/);
  assert.doesNotMatch(effectSource, /selectedScopeKey\.slice/);
});

test('INTEL-AUTO-001 durable compatibility layer is scoped and crash-recoverable', () => {
  assert.match(backendMainSource, /pull-based durable outbox/);
  assert.match(backendMainSource, /lease_recovered/);
  assert.match(backendMainSource, /json_extract\(result_json, '\$\.dispatchReceipt\.scopeReceiptSha256'\)/);
  assert.match(backendMainSource, /copy_context\(\)/);
  assert.match(backendMainSource, /长期物理模型仍需\s*# 独立 lease\/scope\/generation 列和索引/);
});
