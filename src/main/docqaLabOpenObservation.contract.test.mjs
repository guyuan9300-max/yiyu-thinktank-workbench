import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const mainSource = fs.readFileSync(new URL('./main.ts', import.meta.url), 'utf8');
const preloadSource = fs.readFileSync(new URL('./preload.ts', import.meta.url), 'utf8');
const typesSource = fs.readFileSync(new URL('../shared/types.ts', import.meta.url), 'utf8');
const appSource = fs.readFileSync(new URL('../renderer/App.tsx', import.meta.url), 'utf8');
const authorityOpenSource = fs.readFileSync(
  new URL('../renderer/lib/documentAuthorityOpen.ts', import.meta.url),
  'utf8',
);

const armHandlerStart = mainSource.indexOf("'yiyu-workbench:armDocqaLabObservation'");
const openHandlerStart = mainSource.indexOf("ipcMain.handle('yiyu-workbench:openPathWithReceipt'");
const openHandlerEnd = mainSource.indexOf(
  "ipcMain.handle('yiyu-workbench:openPath'",
  openHandlerStart + 1,
);
const openHandler = mainSource.slice(openHandlerStart, openHandlerEnd);

test('观察桥只在 LAB 注册并通过 preload 暴露严格类型接口', () => {
  assert.match(
    mainSource,
    /if \(LAB_MODE\) \{\s*ipcMain\.handle\(\s*'yiyu-workbench:armDocqaLabObservation'/s,
  );
  assert.notEqual(armHandlerStart, -1);
  assert.match(preloadSource, /armDocqaLabObservation:[\s\S]*armDocqaLabObservation/);
  assert.match(typesSource, /DOCQA-LAB-ELECTRON-OPEN-OBSERVATION-v1/);
  assert.match(typesSource, /labObservationRequestId\?: string \| null/);
  assert.match(typesSource, /labActionResponseSha256\?: string \| null/);
  assert.match(typesSource, /labActionCanonicalPath\?: string \| null/);
  assert.match(typesSource, /labActionStatus\?: number \| null/);
  assert.match(typesSource, /labUiActionId\?: string \| null/);
});

test('仅冻结的六个原文或引用阶段可以 arm，字段、期限和重放均失败关闭', () => {
  const stageMapStart = mainSource.indexOf('const DOCQA_LAB_OPEN_STAGE_PURPOSE');
  const stageMapEnd = mainSource.indexOf(']);', stageMapStart);
  const stageMap = mainSource.slice(stageMapStart, stageMapEnd);
  for (const stageId of [
    'DOCQA-LC-S04-OPEN-V1-ORIGINAL',
    'DOCQA-LC-S08-OPEN-V1-CITATION',
    'DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION',
    'DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL',
    'DOCQA-LC-S25-OPEN-V2-CITATION',
    'DOCQA-LC-S26-OPEN-V2-ORIGINAL',
  ]) {
    assert.match(stageMap, new RegExp(stageId));
  }
  assert.equal((stageMap.match(/DOCQA-LC-S/g) || []).length, 6);
  assert.match(mainSource, /Object\.keys\(raw\)\.sort\(\)/);
  assert.match(mainSource, /typeof raw\.observationPermit !== 'string'/);
  assert.match(mainSource, /expiresAtMs > nowMs \+ 300_000/);
  assert.match(mainSource, /consumedDocqaLabObservationPermits\.has/);
  assert.match(mainSource, /consumedDocqaLabObservationRequestIds\.has/);
  assert.match(mainSource, /consumedDocqaLabUiActionIds\.has/);
  assert.match(mainSource, /已有尚未消费的 LAB 原文观察许可，禁止覆盖/);
});

test('打开尝试一次性消费许可并校验页面、期限、阶段用途和真实点击编号', () => {
  const consumeStart = mainSource.indexOf('function consumeArmedDocqaLabObservation(');
  const consumeEnd = mainSource.indexOf('\n}\n\nfunction exactNodeResponseHeader', consumeStart);
  const consumeSource = mainSource.slice(consumeStart, consumeEnd);
  assert.match(consumeSource, /armedDocqaLabObservation = null/);
  assert.match(consumeSource, /armed\.senderId !== senderId/);
  assert.match(consumeSource, /armed\.expiresAtMs <= nowMs/);
  assert.match(consumeSource, /DOCQA_LAB_OPEN_STAGE_PURPOSE\.get\(armed\.stageId\) !== purpose/);
  assert.match(
    consumeSource,
    /requireExactDocqaLabClickBinding\(armed\.uiActionId, clickedUiActionId\)/,
  );
  assert.match(
    openHandler,
    /LAB_MODE\s*\?\s*consumeArmedDocqaLabObservation\(event\.sender\.id, purpose, request\?\.labUiActionId\)\s*:\s*null/,
  );
});

test('渲染层只把捕获阶段一次性点击编号交给 Electron 打开请求', () => {
  assert.match(
    appSource,
    /const labAction = consumeDocqaLabUiActionBinding\(DOCQA_LAB_ELECTRON_OPEN_STAGE_IDS\)/,
  );
  assert.match(appSource, /\{ \.\.\.request, labUiActionId: labAction\.uiActionId \}/);
  assert.match(
    authorityOpenSource,
    /const labAction = consumeDocqaLabUiActionBinding\(DOCQA_LAB_ELECTRON_OPEN_STAGE_IDS\)/,
  );
  assert.match(
    authorityOpenSource,
    /\.\.\.\(labAction \? \{ labUiActionId: labAction\.uiActionId \} : \{\}\)/,
  );
  assert.equal(
    (authorityOpenSource.match(/consumeDocqaLabUiActionBinding\(/g) || []).length,
    1,
    '同一打开请求不得二次消费一次性点击编号',
  );
});

test('主进程 Node HTTP 附加三请求头并绑定唯一服务端响应编号和原始正文摘要', () => {
  const requestStart = mainSource.indexOf('function requestBackendJsonWithLabObservation');
  const requestEnd = mainSource.indexOf('\n}\n\nfunction postBackendJson', requestStart);
  const requestSource = mainSource.slice(requestStart, requestEnd);
  assert.match(requestSource, /DOCQA_LAB_OBSERVATION_HEADERS\.permit/);
  assert.match(requestSource, /DOCQA_LAB_OBSERVATION_HEADERS\.stage/);
  assert.match(requestSource, /DOCQA_LAB_OBSERVATION_HEADERS\.uiAction/);
  assert.match(requestSource, /exactNodeResponseHeader\(/);
  assert.match(
    requestSource,
    /responseRequestId !== observation\.observationRequestId/,
  );
  assert.match(
    requestSource,
    /createHash\('sha256'\)\.update\(bodyBytes\)\.digest\('hex'\)/,
  );
  assert.match(openHandler, /labObservationRequestId: labActionResponse\.observationRequestId/);
  assert.match(openHandler, /labActionResponseSha256: labActionResponse\.responseSha256/);
  assert.match(openHandler, /labActionCanonicalPath: labActionResponse\.canonicalPath/);
  assert.match(openHandler, /labActionStatus: labActionResponse\.status/);
});

test('非 LAB 仍走原有无观察头的 authorized-content 读取', () => {
  assert.match(
    openHandler,
    /labActionResponse\s*\?\s*labActionResponse\.payload\s*:\s*await requestBackendJson<unknown>\(authorizedContentEndpoint\)/s,
  );
  assert.doesNotMatch(
    mainSource.slice(0, armHandlerStart),
    /armDocqaLabObservation/,
  );
});
