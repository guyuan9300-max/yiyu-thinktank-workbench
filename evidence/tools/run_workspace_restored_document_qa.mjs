import fs from 'node:fs/promises';
import path from 'node:path';

const debuggerBase = process.env.YIYU_CDP_BASE || 'http://127.0.0.1:9231';
const backendBase = process.env.YIYU_BACKEND_BASE || 'http://127.0.0.1:47831';
const clientId = process.env.YIYU_E2E_CLIENT_ID;
const documentId = process.env.YIYU_E2E_DOCUMENT_ID;
const fileName = process.env.YIYU_E2E_FILE_NAME;
const outputDir = process.env.YIYU_E2E_OUTPUT_DIR;
const verificationId = process.env.YIYU_E2E_VERIFICATION_ID || `QA-${Date.now()}`;
const allowSharedDevWrite = process.env.YIYU_E2E_ALLOW_SHARED_DEV_WRITE === 'true';
const questionBase = process.env.YIYU_E2E_QUESTION
  || '只根据当前工作资料回答：明远基金会试点方向的时间长度、预算上限口径、下周三需要准备的两项材料分别是什么？未写的不要补充。';
const question = `${questionBase}【前台复验编号：${verificationId}】`;

if (!outputDir) throw new Error('YIYU_E2E_OUTPUT_DIR is required');
if (!clientId || !documentId || !fileName) {
  throw new Error('YIYU_E2E_CLIENT_ID, YIYU_E2E_DOCUMENT_ID and YIYU_E2E_FILE_NAME are required; do not default to shared DEV data');
}
if (clientId === 'client_e82601d965' && !allowSharedDevWrite) {
  throw new Error('Refusing to write chat evidence into shared DEV client without YIYU_E2E_ALLOW_SHARED_DEV_WRITE=true');
}
await fs.mkdir(outputDir, { recursive: true });

const targets = await fetch(`${debuggerBase}/json/list`).then((response) => response.json());
const target = targets.find((item) => item.type === 'page' && item.url.includes('127.0.0.1:4174'));
if (!target) throw new Error('No Yiyu frontend page target found');

const socket = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((resolve, reject) => {
  socket.addEventListener('open', resolve, { once: true });
  socket.addEventListener('error', reject, { once: true });
});

let sequence = 0;
const pending = new Map();
socket.addEventListener('message', (event) => {
  const message = JSON.parse(event.data);
  if (!message.id || !pending.has(message.id)) return;
  const handlers = pending.get(message.id);
  pending.delete(message.id);
  if (message.error) handlers.reject(new Error(JSON.stringify(message.error)));
  else handlers.resolve(message.result);
});

function cdp(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++sequence;
    pending.set(id, { resolve, reject });
    socket.send(JSON.stringify({ id, method, params }));
  });
}

async function evaluate(expression) {
  const result = await cdp('Runtime.evaluate', {
    expression,
    awaitPromise: true,
    returnByValue: true,
  });
  if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
  return result.result.value;
}

async function waitFor(expression, label, timeoutMs = 180000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const value = await evaluate(expression);
    if (value) return value;
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error(`Timed out waiting for ${label}`);
}

async function waitForApi(check, label, timeoutMs = 180000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const value = await check();
    if (value) return value;
    await new Promise((resolve) => setTimeout(resolve, 750));
  }
  throw new Error(`Timed out waiting for ${label}`);
}

async function fetchJson(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`${response.status} ${response.statusText}: ${url}`);
  return response.json();
}

async function clickExpression(expression, label) {
  const point = await evaluate(`(() => {
    const element = (${expression});
    if (!element) return null;
    element.scrollIntoView({ block: 'center', inline: 'center' });
    const rect = element.getBoundingClientRect();
    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  })()`);
  if (!point) throw new Error(`Element not found: ${label}`);
  await cdp('Input.dispatchMouseEvent', { type: 'mouseMoved', x: point.x, y: point.y });
  await cdp('Input.dispatchMouseEvent', { type: 'mousePressed', x: point.x, y: point.y, button: 'left', clickCount: 1 });
  await cdp('Input.dispatchMouseEvent', { type: 'mouseReleased', x: point.x, y: point.y, button: 'left', clickCount: 1 });
}

async function screenshot(name) {
  const result = await cdp('Page.captureScreenshot', {
    format: 'png',
    captureBeyondViewport: true,
    fromSurface: true,
  });
  const targetPath = path.join(outputDir, `${name}.png`);
  await fs.writeFile(targetPath, Buffer.from(result.data, 'base64'));
  return targetPath;
}

const result = {
  startedAt: new Date().toISOString(),
  targetUrl: target.url,
  backendBase,
  clientId,
  documentId,
  verificationId,
  question,
  screenshots: {},
};

try {
  await cdp('Page.enable');
  await cdp('Runtime.enable');

  const closeTrash = `document.querySelector('button[aria-label="关闭回收站"]')`;
  if (await evaluate(`Boolean(${closeTrash})`)) {
    await clickExpression(closeTrash, '关闭回收站');
    await waitFor(`!(${closeTrash})`, 'trash modal to close', 15000);
  }

  const workspace = await fetchJson(`${backendBase}/api/v1/clients/${clientId}/workspace?compactPayload=true`);
  result.workspaceDocumentIds = (workspace.documents || []).map((item) => item.id);
  if (!result.workspaceDocumentIds.includes(documentId)) {
    throw new Error('Restored document is absent from the workspace API before asking');
  }

  const documentCard = `[...document.querySelectorAll('button[aria-label="删除文件"]')].find((button) => button.parentElement?.parentElement?.innerText?.trim() === ${JSON.stringify(fileName)})?.parentElement?.parentElement`;
  await waitFor(`Boolean(${documentCard})`, 'restored document card', 30000);
  const referenceButton = `(${documentCard})?.querySelector('button[title="把这份文件加入对话引用"]')`;
  const selectedReferenceButton = `(${documentCard})?.querySelector('button[title="已加入对话引用"]')`;
  while (await evaluate(`Boolean(document.querySelector('button[title="已加入对话引用"]'))`)) {
    await clickExpression(`document.querySelector('button[title="已加入对话引用"]')`, '清除旧的资料引用');
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  await clickExpression(referenceButton, '把恢复文件加入对话引用');
  await waitFor(`Boolean(${selectedReferenceButton}) && document.querySelectorAll('button[title="已加入对话引用"]').length === 1`, 'exclusive restored document reference selection', 15000);
  result.restoredDocumentSelected = await evaluate(`Boolean(${selectedReferenceButton})`);
  result.selectedReferenceCount = await evaluate(`document.querySelectorAll('button[title="已加入对话引用"]').length`);

  const textarea = `document.querySelector('textarea:not([disabled])')`;
  const sendButton = `document.querySelector('button[aria-label="发送问题"]')`;
  await waitFor(`Boolean(${textarea}) && Boolean(${sendButton})`, 'workspace composer', 30000);
  result.modeLabel = await evaluate(`(() => {
    const send = ${sendButton};
    const container = send?.parentElement?.parentElement;
    return [...(container?.querySelectorAll('button') || [])].map((button) => button.innerText.trim()).find((text) => ['创意优先','兼顾资料','严格依据'].includes(text)) || '';
  })()`);
  if (result.modeLabel !== '兼顾资料' && result.modeLabel !== '严格依据') {
    throw new Error(`Question mode is not evidence-aware: ${result.modeLabel || 'unknown'}`);
  }

  await clickExpression(textarea, '工作台提问框');
  await cdp('Input.insertText', { text: question });
  await waitFor(`(${sendButton}) && !(${sendButton}).disabled`, 'send button to enable', 15000);
  result.screenshots.beforeSend = await screenshot('06-restored-document-question-ready');
  await clickExpression(sendButton, '发送问题');
  await waitFor(`document.body.innerText.includes(${JSON.stringify(verificationId)})`, 'new uniquely identified question to enter chat', 30000);

  const completed = await waitForApi(async () => {
    const currentWorkspace = await fetchJson(`${backendBase}/api/v1/clients/${clientId}/workspace?compactPayload=true`);
    for (const thread of currentWorkspace.threads || []) {
      const detail = await fetchJson(`${backendBase}/api/v1/clients/${clientId}/workspace/chat/threads/${thread.id}`);
      const userIndex = (detail.messages || []).findIndex((message) => message.role === 'user' && message.content === question);
      if (userIndex < 0) continue;
      const userMessage = detail.messages[userIndex];
      const assistant = (detail.messages || []).find((message) => message.role === 'assistant'
        && message.status !== 'loading'
        && message.createdAt >= userMessage.createdAt
        && message.retrievalSummary?.strictSourceScope?.status === 'resolved'
        && message.retrievalSummary.strictSourceScope.documentIds?.includes(documentId));
      if (!assistant || assistant.status === 'loading') continue;
      return { threadId: thread.id, userMessage, assistant };
    }
    return null;
  }, 'new assistant response receipt');

  result.apiReceipt = {
    threadId: completed.threadId,
    userMessageId: completed.userMessage.id,
    assistantMessageId: completed.assistant.id,
    assistantStatus: completed.assistant.status,
    answerMode: completed.assistant.answerMode,
    evidenceStatus: completed.assistant.evidenceStatus,
    failureReason: completed.assistant.failureReason,
    llmInvoked: completed.assistant.llmInvoked,
    strictSourceScope: completed.assistant.retrievalSummary?.strictSourceScope || null,
    answerTruthContract: completed.assistant.retrievalSummary?.answerTruthContract || null,
    sourceLabels: completed.assistant.retrievalSummary?.sourceLabels || [],
  };
  result.answerSection = completed.assistant.content || '';
  await evaluate(`(() => {
    const candidates = [...document.querySelectorAll('*')].filter((element) => element.textContent?.includes(${JSON.stringify(verificationId)}));
    const marker = candidates.at(-1);
    marker?.scrollIntoView({ block: 'center' });
    window.scrollTo(0, document.body.scrollHeight);
    return true;
  })()`);
  await new Promise((resolve) => setTimeout(resolve, 1000));
  result.screenshots.afterAnswer = await screenshot('07-restored-document-answer');

  const expectedEvidence = {
    sixMonths: result.answerSection.includes('6个月') || result.answerSection.includes('6 个月') || result.answerSection.includes('六个月'),
    budgetCeiling: result.answerSection.includes('30 万') || result.answerSection.includes('30万'),
    meetingOutline: result.answerSection.includes('会谈提纲'),
    boardMaterial: result.answerSection.includes('理事会汇报材料'),
  };
  result.expectedEvidence = expectedEvidence;
  if (!Object.values(expectedEvidence).every(Boolean)) {
    throw new Error(`Answer omitted expected restored-document evidence: ${JSON.stringify(expectedEvidence)}`);
  }
  if (result.apiReceipt.answerMode !== 'grounded_answer'
    || result.apiReceipt.evidenceStatus !== 'sufficient'
    || result.apiReceipt.failureReason
    || result.apiReceipt.answerTruthContract?.verdict !== 'accepted'
    || result.apiReceipt.strictSourceScope?.status !== 'resolved'
    || !result.apiReceipt.strictSourceScope?.documentIds?.includes(documentId)) {
    throw new Error(`Runtime receipt did not prove a grounded answer from the restored document: ${JSON.stringify(result.apiReceipt)}`);
  }
  result.status = 'PASS';
} catch (error) {
  result.status = 'FAIL';
  result.error = error instanceof Error ? error.stack : String(error);
  try {
    result.screenshots.failure = await screenshot('98-restored-document-qa-failure');
  } catch (screenshotError) {
    result.screenshotError = String(screenshotError);
  }
  process.exitCode = 1;
} finally {
  result.finishedAt = new Date().toISOString();
  await fs.writeFile(path.join(outputDir, 'restored-document-qa-result.json'), `${JSON.stringify(result, null, 2)}\n`);
  socket.close();
  console.log(JSON.stringify(result, null, 2));
}
