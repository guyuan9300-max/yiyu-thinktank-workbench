import fs from 'node:fs/promises';
import path from 'node:path';

const scopeManifestPath = process.env.YIYU_E2E_SCOPE_MANIFEST;
const suppliedNonce = process.env.YIYU_E2E_NONCE;
const frontendBase = process.env.YIYU_FRONTEND_BASE;
const debuggerBase = process.env.YIYU_CDP_BASE;
const backendBase = process.env.YIYU_BACKEND_BASE;
const clientId = process.env.YIYU_E2E_CLIENT_ID;
const documentId = process.env.YIYU_E2E_DOCUMENT_ID;
const fileName = process.env.YIYU_E2E_FILE_NAME;
const outputDir = process.env.YIYU_E2E_OUTPUT_DIR;

if (!scopeManifestPath) throw new Error('YIYU_E2E_SCOPE_MANIFEST is required');
if (!suppliedNonce) throw new Error('YIYU_E2E_NONCE is required');
if (!frontendBase || !backendBase || !debuggerBase) {
  throw new Error('YIYU_FRONTEND_BASE, YIYU_BACKEND_BASE and YIYU_CDP_BASE are required; shared DEV defaults are forbidden');
}
if (!outputDir) throw new Error('YIYU_E2E_OUTPUT_DIR is required');
if (!clientId || !documentId || !fileName) {
  throw new Error('YIYU_E2E_CLIENT_ID, YIYU_E2E_DOCUMENT_ID and YIYU_E2E_FILE_NAME are required; do not default to shared DEV data');
}

const scopeManifest = JSON.parse(await fs.readFile(scopeManifestPath, 'utf8'));
if (scopeManifest.authorization_state !== 'AUTHORIZED') throw new Error('Candidate scope is not AUTHORIZED');
if (scopeManifest.approval?.live_preflight_passed !== true) throw new Error('Candidate live preflight has not passed');
if (scopeManifest.nonce !== suppliedNonce) throw new Error('Candidate nonce mismatch');
if (scopeManifest.allowed_evidence_tier !== 'T1_SYNTHETIC_DISPOSABLE_ONLY') throw new Error('Only T1 synthetic fixtures are allowed');
if (scopeManifest.fixtures?.client_id !== clientId) throw new Error('Client ID is outside the authorized fixture scope');

const expectedBases = {
  frontend: `http://127.0.0.1:${scopeManifest.ports?.frontend}`,
  backend: `http://127.0.0.1:${scopeManifest.ports?.backend}`,
  cdp: `http://127.0.0.1:${scopeManifest.ports?.cdp}`,
};
if (frontendBase !== expectedBases.frontend || backendBase !== expectedBases.backend || debuggerBase !== expectedBases.cdp) {
  throw new Error('Runtime URL does not match the machine-authorized candidate ports');
}
const forbiddenUrls = new Set(scopeManifest.forbidden?.shared_dev_urls || []);
for (const runtimeUrl of [frontendBase, backendBase, debuggerBase]) {
  if (forbiddenUrls.has(runtimeUrl)) throw new Error(`Refusing shared DEV runtime URL: ${runtimeUrl}`);
}
if (clientId === 'client_e82601d965') throw new Error('Refusing known shared DEV client');

const labRoot = path.resolve(scopeManifest.lab_root || '');
const resolvedOutputDir = path.resolve(outputDir);
const outputRelative = path.relative(labRoot, resolvedOutputDir);
if (!labRoot || outputRelative.startsWith('..') || path.isAbsolute(outputRelative)) {
  throw new Error('YIYU_E2E_OUTPUT_DIR must stay inside the authorized lab root');
}

await fs.mkdir(outputDir, { recursive: true });

const targets = await fetch(`${debuggerBase}/json/list`).then((response) => response.json());
const target = targets.find((item) => item.type === 'page' && item.url.startsWith(frontendBase));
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
  const { resolve, reject } = pending.get(message.id);
  pending.delete(message.id);
  if (message.error) reject(new Error(JSON.stringify(message.error)));
  else resolve(message.result);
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

async function waitFor(expression, label, expected = true, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const value = await evaluate(expression);
    if (Boolean(value) === expected) return value;
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  throw new Error(`Timed out waiting for ${label}`);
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

async function getWorkspace() {
  const response = await fetch(`${backendBase}/api/v1/clients/${clientId}/workspace?compactPayload=true`);
  if (!response.ok) throw new Error(`workspace request failed: ${response.status}`);
  const body = await response.json();
  return {
    documentIds: (body.documents || []).map((item) => item.id),
    documentPaths: (body.documents || []).map((item) => item.path),
    documentCardIds: (body.documentCards || []).map((item) => item.id),
    documentCardTitles: (body.documentCards || []).map((item) => item.title),
  };
}

async function getRecoverable() {
  const response = await fetch(`${backendBase}/api/v1/clients/${clientId}/documents/recoverable`);
  if (!response.ok) throw new Error(`recoverable request failed: ${response.status}`);
  const body = await response.json();
  return body.items || [];
}

const results = {
  startedAt: new Date().toISOString(),
  targetUrl: target.url,
  clientId,
  documentId,
  fileName,
  checkpoints: {},
  screenshots: {},
};

try {
  await cdp('Page.enable');
  await cdp('Runtime.enable');

  const workbenchVisible = await evaluate(`Boolean(document.querySelector('button[aria-label="工作台"]'))`);
  if (!workbenchVisible) throw new Error('Workbench navigation button is absent');
  await clickExpression(`document.querySelector('button[aria-label="工作台"]')`, '工作台');

  const trashCloseButton = `document.querySelector('button[aria-label="关闭回收站"]')`;
  if (await evaluate(`Boolean(${trashCloseButton})`)) {
    await clickExpression(trashCloseButton, '关闭残留回收站窗口');
    await waitFor(`Boolean(${trashCloseButton})`, 'trash modal to close before baseline', false);
  }

  const deleteButton = `[...document.querySelectorAll('button[aria-label="删除文件"]')].find((button) => button.parentElement?.parentElement?.innerText?.trim() === ${JSON.stringify(fileName)})`;
  await waitFor(`Boolean(${deleteButton})`, 'file card before delete');
  results.checkpoints.beforeDelete = {
    workspace: await getWorkspace(),
    recoverable: await getRecoverable(),
  };
  const baselineDocumentCount = results.checkpoints.beforeDelete.workspace.documentIds.length;
  const afterDeleteDocumentCount = Math.max(0, baselineDocumentCount - 1);
  results.screenshots.beforeDelete = await screenshot('01-before-delete');

  await clickExpression(deleteButton, `${fileName} 删除文件`);
  await waitFor(`document.body.innerText.includes('确认删除') && document.body.innerText.includes(${JSON.stringify(fileName)})`, 'delete confirmation');
  results.screenshots.deleteConfirmation = await screenshot('02-delete-confirmation');

  const confirmButton = `[...document.querySelectorAll('button')].find((button) => button.innerText.trim() === '确认删除')`;
  await clickExpression(confirmButton, '确认删除');

  await waitFor(`Boolean(${deleteButton})`, 'file card to disappear', false, 20000);
  await waitFor(
    `document.body.innerText.includes(${JSON.stringify(`${baselineDocumentCount} 份文件`)})`,
    'old file count to disappear',
    false,
    20000,
  );
  await waitFor(
    `document.body.innerText.includes(${JSON.stringify(`${afterDeleteDocumentCount} 份文件`)})`,
    'new file count',
    true,
    20000,
  );
  results.checkpoints.afterDelete = {
    workspace: await getWorkspace(),
    recoverable: await getRecoverable(),
  };
  results.screenshots.afterDelete = await screenshot('03-after-delete');

  const trashButton = `document.querySelector('[data-testid="client-document-trash-open"]')`;
  await clickExpression(trashButton, '回收站');
  const restoreTestId = `client-document-trash-restore-${documentId}`;
  await waitFor(`Boolean(document.querySelector('[data-testid="${restoreTestId}"]'))`, 'recoverable document in trash');
  results.checkpoints.trashVisible = {
    bodyHasFileName: await evaluate(`document.body.innerText.includes(${JSON.stringify(fileName)})`),
    recoverable: await getRecoverable(),
  };
  results.screenshots.trashVisible = await screenshot('04-trash-visible');

  await clickExpression(`document.querySelector('[data-testid="${restoreTestId}"]')`, '恢复文件');
  await waitFor(`Boolean(document.querySelector('[data-testid="${restoreTestId}"]'))`, 'trash item to disappear', false, 20000);
  await waitFor(`Boolean(${deleteButton})`, 'restored file card', true, 20000);
  await waitFor(
    `document.body.innerText.includes(${JSON.stringify(`${baselineDocumentCount} 份文件`)})`,
    'restored file count',
    true,
    20000,
  );
  results.checkpoints.afterRestore = {
    workspace: await getWorkspace(),
    recoverable: await getRecoverable(),
  };
  results.screenshots.afterRestore = await screenshot('05-after-restore');

  if (!results.checkpoints.beforeDelete.workspace.documentIds.includes(documentId)) {
    throw new Error('Baseline workspace did not contain the stable document id');
  }
  if (results.checkpoints.afterDelete.workspace.documentIds.includes(documentId)) {
    throw new Error('Deleted document remained in workspace projection');
  }
  if (!results.checkpoints.afterDelete.recoverable.some((item) => item.documentId === documentId)) {
    throw new Error('Deleted document did not enter recoverable projection');
  }
  if (!results.checkpoints.afterRestore.workspace.documentIds.includes(documentId)) {
    throw new Error('Restore did not preserve the original stable document id');
  }
  if (results.checkpoints.afterRestore.recoverable.some((item) => item.documentId === documentId)) {
    throw new Error('Restored document remained recoverable');
  }

  results.status = 'PASS';
} catch (error) {
  results.status = 'FAIL';
  results.error = error instanceof Error ? error.stack : String(error);
  try {
    results.screenshots.failure = await screenshot('99-failure');
  } catch (screenshotError) {
    results.screenshotError = String(screenshotError);
  }
  process.exitCode = 1;
} finally {
  results.finishedAt = new Date().toISOString();
  await fs.writeFile(path.join(outputDir, 'browser-e2e-result.json'), `${JSON.stringify(results, null, 2)}\n`);
  socket.close();
  console.log(JSON.stringify(results, null, 2));
}
