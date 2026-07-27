#!/usr/bin/env node

import { spawnSync } from 'node:child_process';
import { createHash, randomBytes } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const projectRoot = path.resolve(scriptDir, '..');
const snapshotTool = path.join(
  projectRoot,
  'evidence',
  'tools',
  'cycle004_run004_database_snapshot.py',
);
const pythonPath = '/usr/bin/python3';
const HEX64 = /^[a-f0-9]{64}$/;
const MUTATION_PROMPT = 'RUN004_OPPOSITION_REVOKE_DURING_MODEL_BOUNDARY';

export class Run004MutationOppositionError extends Error {
  constructor(code, message) {
    super(message);
    this.name = 'Run004MutationOppositionError';
    this.code = code;
  }
}

const fail = (code, message) => {
  throw new Run004MutationOppositionError(code, message);
};
const sha256 = (raw) => createHash('sha256').update(raw).digest('hex');
const canonicalJson = (value) => `${JSON.stringify(value, null, 2)}\n`;

function writeImmutable(target, raw) {
  const bytes = Buffer.isBuffer(raw) ? raw : Buffer.from(raw);
  const descriptor = fs.openSync(target, 'wx', 0o400);
  try {
    fs.writeFileSync(descriptor, bytes);
    fs.fsyncSync(descriptor);
  } finally {
    fs.closeSync(descriptor);
  }
  fs.chmodSync(target, 0o444);
  return { path: fs.realpathSync(target), sha256: sha256(bytes), size: bytes.length };
}

function readImmutableJson(target, expectedKind) {
  const metadata = fs.lstatSync(target);
  if (!metadata.isFile() || metadata.isSymbolicLink() || (metadata.mode & 0o222) !== 0) {
    fail('MUTATION_MARKER_INVALID', `${path.basename(target)} 不是只读普通文件`);
  }
  const raw = fs.readFileSync(target);
  let payload;
  try {
    payload = JSON.parse(raw);
  } catch {
    fail('MUTATION_MARKER_INVALID', `${path.basename(target)} 不是有效JSON`);
  }
  if (payload?.kind !== expectedKind || payload?.schemaVersion !== 1) {
    fail('MUTATION_MARKER_INVALID', `${path.basename(target)} 合同类型无效`);
  }
  return { payload, raw, sha256: sha256(raw), path: fs.realpathSync(target) };
}

async function waitFor(predicate, label, timeoutMs = 60_000) {
  const deadline = Date.now() + timeoutMs;
  let lastError;
  while (Date.now() < deadline) {
    try {
      const result = await predicate();
      if (result) return result;
    } catch (error) {
      lastError = error;
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  fail(
    'MUTATION_WAIT_TIMEOUT',
    `${label} 超时${lastError ? `：${lastError.message || String(lastError)}` : ''}`,
  );
}

function databaseSnapshot({
  databasePath,
  phase,
  requestId,
  clientId,
  sandboxId,
  scopeId,
}) {
  const result = spawnSync(pythonPath, [
    snapshotTool,
    '--database', databasePath,
    '--stage-id', 'DOCQA-LC-S26-OPEN-V2-ORIGINAL',
    '--phase', phase,
    '--request-id', requestId,
    '--client-id', clientId,
    '--sandbox-id', sandboxId,
    '--run-id', 'cycle004-run004',
    '--scope-id', scopeId,
  ], {
    encoding: 'utf8',
    maxBuffer: 48 * 1024 * 1024,
    timeout: 25_000,
  });
  if (result.error || result.status !== 0 || result.signal) {
    fail(
      'MUTATION_DATABASE_SNAPSHOT_FAILED',
      result.error?.message || result.stderr?.trim()
        || `status=${result.status},signal=${result.signal}`,
    );
  }
  try {
    return JSON.parse(result.stdout);
  } catch {
    fail('MUTATION_DATABASE_SNAPSHOT_FAILED', '生命周期反对验证快照不是有效JSON');
  }
}

class CdpClient {
  constructor(socket) {
    this.socket = socket;
    this.nextId = 1;
    this.pending = new Map();
    socket.addEventListener('message', (event) => {
      const payload = JSON.parse(String(event.data));
      if (!payload.id || !this.pending.has(payload.id)) return;
      const pending = this.pending.get(payload.id);
      this.pending.delete(payload.id);
      if (payload.error) pending.reject(new Error(payload.error.message || 'CDP error'));
      else pending.resolve(payload.result || {});
    });
  }

  send(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }

  async evaluate(expression) {
    const result = await this.send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (result.exceptionDetails) {
      fail('MUTATION_CDP_EVALUATION_FAILED', result.exceptionDetails.text || '页面执行失败');
    }
    return result.result?.value;
  }

  close() {
    this.socket.close();
  }
}

async function connectCdp(cdpBase, frontendBase, expectedTargetId) {
  const response = await fetch(`${cdpBase}/json/list`, {
    cache: 'no-store',
    signal: AbortSignal.timeout(5_000),
  });
  if (!response.ok) fail('MUTATION_CDP_FAILED', `CDP target清单 status=${response.status}`);
  const targets = await response.json();
  const target = Array.isArray(targets) ? targets.find((item) => (
    item?.id === expectedTargetId
    && item?.type === 'page'
    && typeof item.url === 'string'
    && item.url.startsWith(frontendBase)
    && typeof item.webSocketDebuggerUrl === 'string'
  )) : null;
  if (!target) fail('MUTATION_CDP_FAILED', '生命周期反对验证没有命中同一Electron前台');
  const socket = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('CDP WebSocket连接超时')), 5_000);
    socket.addEventListener('open', () => {
      clearTimeout(timer);
      resolve();
    }, { once: true });
    socket.addEventListener('error', (error) => {
      clearTimeout(timer);
      reject(error);
    }, { once: true });
  });
  const client = new CdpClient(socket);
  await Promise.all([client.send('Runtime.enable'), client.send('Page.enable')]);
  return client;
}

async function browserFetch(cdp, requests) {
  return cdp.evaluate(`Promise.all(${JSON.stringify(requests)}.map(async item=>{const options={method:item.method||"GET",cache:"no-store",headers:{accept:"application/json",...(item.headers||{})}};if(item.body!==undefined){options.headers["content-type"]="application/json";options.body=JSON.stringify(item.body);}const response=await fetch(item.url,options);const body=await response.text();return{name:item.name,status:response.status,body,contentType:response.headers.get("content-type")||"",requestId:response.headers.get("x-yiyu-lab-api-request-id")||""};}))`);
}

function parsedBody(response, label) {
  try {
    return JSON.parse(response.body);
  } catch {
    fail('MUTATION_RESPONSE_INVALID', `${label} 响应不是有效JSON`);
  }
}

function boundedResponse(response) {
  const raw = Buffer.from(String(response?.body ?? ''), 'utf8');
  if (!response?.name || !Number.isInteger(response.status)
    || raw.length === 0 || raw.length > 256 * 1024) {
    fail('MUTATION_RESPONSE_INVALID', '生命周期反对验证响应无界或字段缺失');
  }
  return {
    name: response.name,
    status: response.status,
    contentType: String(response.contentType || ''),
    requestId: String(response.requestId || ''),
    bodySha256: sha256(raw),
    bodyBytes: raw.length,
  };
}

function exactSameLifecycle(first, second, operation) {
  const flag = operation === 'revoke' ? 'deleted' : 'restored';
  if (
    first?.[flag] !== true
    || second?.[flag] !== true
    || first.documentId !== second.documentId
    || first.lifecycleCommandId !== second.lifecycleCommandId
    || JSON.stringify(first.sourceIds) !== JSON.stringify(second.sourceIds)
    || JSON.stringify(first.lifecycleVersions) !== JSON.stringify(second.lifecycleVersions)
  ) {
    fail('MUTATION_IDEMPOTENCY_FAILED', `${operation} 重放产生了不同权威结果`);
  }
}

function assertLifecycleIncreased(beforeVersion, receipt, label) {
  const versions = Object.values(receipt?.lifecycleVersions || {});
  if (
    versions.length === 0
    || versions.some((value) => !Number.isInteger(value) || value <= beforeVersion)
  ) {
    fail('MUTATION_LIFECYCLE_VERSION_INVALID', `${label} 没有递增全部来源生命周期版本`);
  }
  return Math.min(...versions);
}

function tableCount(snapshot, table) {
  const count = snapshot?.tables?.[table]?.count;
  if (!Number.isInteger(count)) {
    fail('MUTATION_DATABASE_SNAPSHOT_FAILED', `快照缺少 ${table}`);
  }
  return count;
}

function sourceDependencyCount(snapshot, projectionId) {
  const table = snapshot?.tables?.derived_projection_source_dependencies;
  if (!table || !Array.isArray(table.rows)) {
    fail('MUTATION_DATABASE_SNAPSHOT_FAILED', '快照缺少派生投影依赖行');
  }
  return table.rows.filter((row) => (
    row.projection_id === projectionId
    && row.dependency_type === 'source_registry'
  )).length;
}

export function validateMutationOppositionForTest(summary) {
  if (
    summary?.startStatus !== 200
    || summary?.modelEntered !== true
    || summary?.modelReleasedAfterRevoke !== true
    || summary?.revokeStatuses?.length !== 2
    || summary.revokeStatuses.some((status) => status !== 200)
    || summary?.revokeCommandStable !== true
    || summary?.revokedAuthorityDenied !== true
    || summary?.lateAnswerStatus !== 'failed'
    || summary?.lateAnswerFailureReason !== 'working_document_authority_changed'
    || summary?.lateAnswerLlmInvoked !== true
    || summary?.lateAnswerGenerationDiscarded !== true
    || summary?.lateAnswerEvidenceCount !== 0
    || summary?.lateAnswerSourceDependencyCount !== 0
    || summary?.answerRunCountUnchanged !== true
    || summary?.answerCitationCountUnchanged !== true
    || summary?.restoreStatuses?.length !== 2
    || summary.restoreStatuses.some((status) => status !== 200)
    || summary?.restoreCommandStable !== true
    || summary?.stableDocumentIdPreserved !== true
    || summary?.stableSourceIdsPreserved !== true
    || summary?.restoredAuthorityAllowed !== true
    || summary?.oldCitationStillDeniedAfterRestore !== true
    || summary?.lifecycleCommandDelta !== 2
  ) {
    fail('MUTATION_OPPOSITION_ASSERTION_FAILED', '生命周期运行期反对验证断言不完整');
  }
  return true;
}

function validatePassedInputs(ledger, restartEvidence, readonlyEvidence) {
  if (
    ledger?.status !== 'PASS'
    || !Array.isArray(ledger.stages)
    || ledger.stages.length !== 26
    || ledger.stages.some((stage) => stage?.status !== 'PASS')
    || restartEvidence?.receipt?.authorityStatePreserved !== true
    || readonlyEvidence?.receipt?.databaseUnchanged !== true
  ) {
    fail('MUTATION_PRECONDITION_FAILED', '生命周期反对验证前序证据未全部通过');
  }
  const v2 = ledger.authorityBindings?.v2;
  const answerMessageId = ledger.authorityBindings?.answers?.v2;
  const citationStage = ledger.stages.find(
    (item) => item.stageId === 'DOCQA-LC-S25-OPEN-V2-CITATION',
  );
  const citationId = citationStage?.authorityReceipt?.facts?.citationId;
  if (
    !ledger.runtime?.clientId
    || !ledger.runtime?.sandboxId
    || !v2?.documentId
    || !v2?.sourceId
    || !v2?.evidenceId
    || !Number.isInteger(v2.lifecycleVersion)
    || !answerMessageId
    || !citationId
  ) {
    fail('MUTATION_PRECONDITION_FAILED', '生命周期反对验证缺少V2回答/引用动态编号');
  }
  return {
    clientId: ledger.runtime.clientId,
    sandboxId: ledger.runtime.sandboxId,
    v2,
    answerMessageId,
    citationId,
  };
}

export async function executeRun004MutationOppositionProbe({
  loadedPermit,
  runtimeEvidence,
  ledger,
  restartEvidence,
  readonlyEvidence,
}) {
  const { permit, permitSha256 } = loadedPermit;
  const {
    clientId, sandboxId, v2, answerMessageId, citationId,
  } = validatePassedInputs(ledger, restartEvidence, readonlyEvidence);
  const runtimeIdentity = JSON.parse(
    fs.readFileSync(runtimeEvidence.runtimeIdentity.path, 'utf8'),
  );
  const runtimeBindingRaw = fs.readFileSync(runtimeIdentity.runtimeBindingPath);
  if (sha256(runtimeBindingRaw) !== runtimeIdentity.runtimeBindingSha256) {
    fail('MUTATION_PRECONDITION_FAILED', '运行绑定在生命周期反对验证前发生漂移');
  }
  const runtimeBinding = JSON.parse(runtimeBindingRaw);
  const runtimeRunId = String(runtimeBinding.runtimeRunId || '');
  if (!runtimeRunId) {
    fail('MUTATION_PRECONDITION_FAILED', '运行绑定缺少底层运行编号');
  }
  const evidenceDir = fs.realpathSync(permit.evidenceDir);
  const databasePath = path.join(fs.realpathSync(permit.workbenchDataDir), 'app.db');
  const probeId = `mutation-opposition-${randomBytes(12).toString('hex')}`;
  const before = databaseSnapshot({
    databasePath,
    phase: 'before',
    requestId: probeId,
    clientId,
    sandboxId,
    scopeId: runtimeIdentity.scopeId,
  });
  const beforeReceipt = writeImmutable(
    path.join(evidenceDir, 'run004-mutation-opposition-database-before.json'),
    canonicalJson(before),
  );
  const backendBase = `http://127.0.0.1:${permit.backendPort}`;
  const frontendBase = `http://127.0.0.1:${permit.rendererPort}`;
  const cdpBase = `http://127.0.0.1:${permit.cloudBackendPort}`;
  const documentBase = `${backendBase}/api/v1/clients/${encodeURIComponent(clientId)}/documents/${encodeURIComponent(v2.documentId)}`;
  const citationUrl = `${documentBase}/authority-receipt?purpose=citation&representation=evidence_chunk&evidenceId=${encodeURIComponent(v2.evidenceId)}&answerMessageId=${encodeURIComponent(answerMessageId)}&citationId=${encodeURIComponent(citationId)}&expectedVersionNumber=2`;
  const cdp = await connectCdp(cdpBase, frontendBase, runtimeIdentity.cdpTargetId);
  const rawResponses = [];
  let releaseWritten = false;
  let releasePath = null;
  let screenshot;
  try {
    const citationControl = (await browserFetch(cdp, [{
      name: 'old-v2-citation-control-before-mutation',
      url: citationUrl,
    }]))[0];
    rawResponses.push(citationControl);
    if (citationControl.status !== 200) {
      fail('MUTATION_CITATION_CONTROL_FAILED', 'V2旧引用在反对验证前不是有效控制样本');
    }

    const startResponse = (await browserFetch(cdp, [{
      name: 'start-inflight-v2-answer',
      url: `${backendBase}/api/v1/clients/${encodeURIComponent(clientId)}/workspace/chat/start`,
      method: 'POST',
      body: {
        prompt: MUTATION_PROMPT,
        workingDocumentIds: [v2.documentId],
        deepThinking: false,
        activeSkillId: null,
        creativityMode: 'balanced',
      },
    }]))[0];
    rawResponses.push(startResponse);
    if (startResponse.status !== 200) {
      fail('MUTATION_CHAT_START_FAILED', `并发问答启动失败 status=${startResponse.status}`);
    }
    const start = parsedBody(startResponse, 'start-inflight-v2-answer');
    const assistantId = String(start?.assistantMessage?.id || '');
    const analysisRunId = String(start?.analysisRun?.id || '');
    if (!assistantId || !analysisRunId || start?.workingDocumentReceipt?.executionAllowed !== true) {
      fail('MUTATION_CHAT_START_FAILED', '并发问答没有返回权威消息/运行编号');
    }

    const enteredPath = path.join(
      evidenceDir,
      `run004-mutation-model-entered-${assistantId}.json`,
    );
    await waitFor(() => fs.existsSync(enteredPath), '等待真实模型候选生成边界', 60_000);
    const entered = readImmutableJson(
      enteredPath,
      'yiyu.run004-mutation-model-entered.v1',
    );
    releasePath = path.join(
      evidenceDir,
      `run004-mutation-model-release-${assistantId}.json`,
    );
    if (
      entered.payload.runtimeRunId !== runtimeRunId
      || entered.payload.projectionId !== assistantId
      || !HEX64.test(entered.payload.exactRequestSha256 || '')
      || !HEX64.test(entered.payload.generatedAnswerSha256 || '')
    ) {
      fail('MUTATION_MARKER_INVALID', '模型候选生成标记与当前运行不一致');
    }

    const revokeKey = `run004-mutation-revoke-${sha256(Buffer.from(probeId))}`;
    const revokeResponses = await browserFetch(cdp, [1, 2].map((ordinal) => ({
      name: `concurrent-revoke-${ordinal}`,
      url: documentBase,
      method: 'DELETE',
      headers: { 'Idempotency-Key': revokeKey },
    })));
    rawResponses.push(...revokeResponses);
    if (revokeResponses.some((item) => item.status !== 200)) {
      fail(
        'MUTATION_REVOKE_FAILED',
        `并发撤销未全部成功：${revokeResponses.map((item) => item.status).join(',')}`,
      );
    }
    const revokeFirst = parsedBody(revokeResponses[0], 'concurrent-revoke-1');
    const revokeSecond = parsedBody(revokeResponses[1], 'concurrent-revoke-2');
    exactSameLifecycle(revokeFirst, revokeSecond, 'revoke');
    const revokedMinimumVersion = assertLifecycleIncreased(
      v2.lifecycleVersion,
      revokeFirst,
      '撤销',
    );

    const revokedProbes = await browserFetch(cdp, [
      {
        name: 'revoked-working-document-denied',
        url: `${backendBase}/api/v1/clients/${encodeURIComponent(clientId)}/workspace/working-documents/authorize`,
        method: 'POST',
        body: { workingDocumentIds: [v2.documentId] },
      },
      {
        name: 'revoked-document-qa-denied',
        url: `${documentBase}/authority-receipt?purpose=document_qa&representation=machine_text&expectedVersionNumber=2`,
      },
      {
        name: 'revoked-old-citation-denied',
        url: citationUrl,
      },
    ]);
    rawResponses.push(...revokedProbes);
    if (
      revokedProbes[0].status !== 409
      || revokedProbes.slice(1).some((item) => ![404, 409].includes(item.status))
    ) {
      fail('MUTATION_REVOKED_AUTHORITY_LEAK', '撤销后正文/检索/引用仍可获权');
    }

    const releasePayload = {
      schemaVersion: 1,
      kind: 'yiyu.run004-mutation-model-release.v1',
      runtimeRunId,
      projectionId: assistantId,
      enteredMarkerSha256: entered.sha256,
    };
    writeImmutable(releasePath, canonicalJson(releasePayload));
    releaseWritten = true;

    const terminal = await waitFor(async () => {
      const pair = await browserFetch(cdp, [
        {
          name: 'late-answer-terminal',
          url: `${backendBase}/api/v1/clients/${encodeURIComponent(clientId)}/workspace/chat/messages/${encodeURIComponent(assistantId)}`,
        },
        {
          name: 'late-analysis-run-terminal',
          url: `${backendBase}/api/v1/clients/${encodeURIComponent(clientId)}/analysis-runs/${encodeURIComponent(analysisRunId)}`,
        },
      ]);
      const message = pair[0].status === 200 ? parsedBody(pair[0], pair[0].name) : null;
      const run = pair[1].status === 200 ? parsedBody(pair[1], pair[1].name) : null;
      if (!message || !run || !['success', 'failed'].includes(message.status)
        || !['completed', 'failed', 'canceled'].includes(run.status)) {
        return null;
      }
      return { pair, message, run };
    }, '等待迟到回答收口', 90_000);
    rawResponses.push(...terminal.pair);
    const summaryData = terminal.message.retrievalSummary || {};
    if (
      terminal.message.status !== 'failed'
      || terminal.message.failureReason !== 'working_document_authority_changed'
      || terminal.message.llmInvoked !== true
      || !Array.isArray(terminal.message.evidence)
      || terminal.message.evidence.length !== 0
      || summaryData.generationDiscarded !== true
      || summaryData.authorityChangedPhase !== 'before_publish'
      || terminal.run.status !== 'failed'
      || terminal.run.failureReason !== 'working_document_authority_changed'
    ) {
      fail('MUTATION_LATE_ANSWER_LEAK', '迟到模型候选没有按撤权边界失败关闭');
    }

    const restoreKey = `run004-mutation-restore-${sha256(Buffer.from(probeId))}`;
    const restoreRequest = (name) => ({
      name,
      url: `${documentBase}/restore`,
      method: 'POST',
      headers: { 'Idempotency-Key': restoreKey },
      body: { revokeCommandId: revokeFirst.lifecycleCommandId },
    });
    const restoreFirstResponse = (await browserFetch(cdp, [
      restoreRequest('restore-after-inflight-revoke'),
    ]))[0];
    const restoreSecondResponse = (await browserFetch(cdp, [
      restoreRequest('restore-idempotent-replay'),
    ]))[0];
    rawResponses.push(restoreFirstResponse, restoreSecondResponse);
    if (restoreFirstResponse.status !== 200 || restoreSecondResponse.status !== 200) {
      fail(
        'MUTATION_RESTORE_FAILED',
        `恢复/重放失败：${restoreFirstResponse.status},${restoreSecondResponse.status}`,
      );
    }
    const restoreFirst = parsedBody(restoreFirstResponse, restoreFirstResponse.name);
    const restoreSecond = parsedBody(restoreSecondResponse, restoreSecondResponse.name);
    exactSameLifecycle(restoreFirst, restoreSecond, 'restore');
    assertLifecycleIncreased(revokedMinimumVersion, restoreFirst, '恢复');
    if (
      restoreFirst.documentId !== v2.documentId
      || JSON.stringify(restoreFirst.sourceIds) !== JSON.stringify(revokeFirst.sourceIds)
      || !restoreFirst.sourceIds.includes(v2.sourceId)
    ) {
      fail('MUTATION_STABLE_ID_DRIFT', '恢复没有复用V2稳定文档/来源编号');
    }

    const restoredControl = await waitFor(async () => {
      const pair = await browserFetch(cdp, [
        {
          name: 'restored-v2-authority-control',
          url: `${documentBase}/authority-receipt?purpose=document_qa&representation=machine_text&expectedVersionNumber=2`,
        },
        {
          name: 'old-citation-after-restore-still-denied',
          url: citationUrl,
        },
      ]);
      if (pair[0].status === 200 && [404, 409].includes(pair[1].status)) return pair;
      return null;
    }, '等待恢复后权威投影激活且旧引用保持失效', 120_000);
    rawResponses.push(...restoredControl);

    const captured = await cdp.send('Page.captureScreenshot', {
      format: 'png',
      fromSurface: true,
    });
    screenshot = Buffer.from(captured.data || '', 'base64');
    if (
      screenshot.length < 45
      || screenshot.subarray(0, 8).toString('hex') !== '89504e470d0a1a0a'
    ) {
      fail('MUTATION_SCREENSHOT_FAILED', '生命周期反对验证没有取得真实PNG');
    }

    const after = databaseSnapshot({
      databasePath,
      phase: 'after',
      requestId: probeId,
      clientId,
      sandboxId,
      scopeId: runtimeIdentity.scopeId,
    });
    const afterReceipt = writeImmutable(
      path.join(evidenceDir, 'run004-mutation-opposition-database-after.json'),
      canonicalJson(after),
    );
    const summary = {
      startStatus: startResponse.status,
      modelEntered: true,
      modelReleasedAfterRevoke: true,
      revokeStatuses: revokeResponses.map((item) => item.status),
      revokeCommandStable:
        revokeFirst.lifecycleCommandId === revokeSecond.lifecycleCommandId,
      revokedAuthorityDenied: true,
      lateAnswerStatus: terminal.message.status,
      lateAnswerFailureReason: terminal.message.failureReason,
      lateAnswerLlmInvoked: terminal.message.llmInvoked,
      lateAnswerGenerationDiscarded: summaryData.generationDiscarded,
      lateAnswerEvidenceCount: terminal.message.evidence.length,
      lateAnswerSourceDependencyCount: sourceDependencyCount(after, assistantId),
      answerRunCountUnchanged:
        tableCount(after, 'answer_runs') === tableCount(before, 'answer_runs'),
      answerCitationCountUnchanged:
        tableCount(after, 'answer_citations') === tableCount(before, 'answer_citations'),
      restoreStatuses: [restoreFirstResponse.status, restoreSecondResponse.status],
      restoreCommandStable:
        restoreFirst.lifecycleCommandId === restoreSecond.lifecycleCommandId,
      stableDocumentIdPreserved: restoreFirst.documentId === v2.documentId,
      stableSourceIdsPreserved:
        JSON.stringify(restoreFirst.sourceIds) === JSON.stringify(revokeFirst.sourceIds),
      restoredAuthorityAllowed: restoredControl[0].status === 200,
      oldCitationStillDeniedAfterRestore: [404, 409].includes(restoredControl[1].status),
      lifecycleCommandDelta:
        tableCount(after, 'source_lifecycle_commands')
        - tableCount(before, 'source_lifecycle_commands'),
    };
    validateMutationOppositionForTest(summary);
    const rawResponsesReceipt = writeImmutable(
      path.join(evidenceDir, 'run004-mutation-opposition-raw-responses.json'),
      canonicalJson(rawResponses),
    );
    const screenshotReceipt = writeImmutable(
      path.join(evidenceDir, 'run004-mutation-opposition-ui.png'),
      screenshot,
    );
    const receipt = {
      schemaVersion: 1,
      kind: 'yiyu.run004-mutation-opposition-evidence.v1',
      runId: 'cycle004-run004',
      permitSha256,
      runtimeBindingSha256: runtimeIdentity.runtimeBindingSha256,
      probeId,
      dynamicIds: {
        clientId,
        documentId: v2.documentId,
        sourceIds: restoreFirst.sourceIds,
        oldAnswerMessageId: answerMessageId,
        oldCitationId: citationId,
        oppositionAssistantMessageId: assistantId,
        oppositionAnalysisRunId: analysisRunId,
        revokeCommandId: revokeFirst.lifecycleCommandId,
        restoreCommandId: restoreFirst.lifecycleCommandId,
      },
      summary,
      modelEnteredMarker: {
        path: entered.path,
        sha256: entered.sha256,
      },
      modelReleaseMarker: {
        path: fs.realpathSync(releasePath),
        sha256: sha256(fs.readFileSync(releasePath)),
      },
      rawResponsesReceipt,
      screenshotReceipt,
      databaseBeforeReceipt: beforeReceipt,
      databaseAfterReceipt: afterReceipt,
      externalModelsUsed: false,
      remoteWritesUsed: false,
      completedAt: new Date().toISOString(),
    };
    const written = writeImmutable(
      path.join(evidenceDir, 'run004-mutation-opposition-evidence.json'),
      canonicalJson(receipt),
    );
    return Object.freeze({ receipt: Object.freeze(receipt), written });
  } finally {
    if (releasePath && !releaseWritten && !fs.existsSync(releasePath)) {
      try {
        const enteredName = path.basename(releasePath).replace(
          'run004-mutation-model-release-',
          'run004-mutation-model-entered-',
        );
        const enteredPath = path.join(evidenceDir, enteredName);
        if (fs.existsSync(enteredPath)) {
          const entered = readImmutableJson(
            enteredPath,
            'yiyu.run004-mutation-model-entered.v1',
          );
          writeImmutable(releasePath, canonicalJson({
            schemaVersion: 1,
            kind: 'yiyu.run004-mutation-model-release.v1',
            runtimeRunId,
            projectionId: entered.payload.projectionId,
            enteredMarkerSha256: entered.sha256,
          }));
        }
      } catch {
        // The launcher will stop the whole lab; do not hide the original failure.
      }
    }
    cdp.close();
  }
}
