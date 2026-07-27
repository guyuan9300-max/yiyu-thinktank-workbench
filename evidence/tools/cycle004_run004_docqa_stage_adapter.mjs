import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  RUN004_CHAIN_ID,
  RUN004_LOCATOR_TEMPLATES,
  RUN004_STAGES,
  createRun004EvidenceLedger,
  passRun004Stage,
  startRun004Stage,
} from './cycle004_run004_frontend_driver.mjs';

export const FROZEN_CHAIN_MANIFEST_SHA256 = 'a36390ace9e4fbd6f2e7a604fad97f223f5973e1dc2b816b31bb5dcb84301bff';
export const FROZEN_FRONTEND_DRIVER_SHA256 = '9e99307aad713699e49af085593c0dd9289d93a69a3c73020da8df94de8908bd';
export const FROZEN_SYNTHETIC_FIXTURE_MANIFEST_SHA256 = '27615a732ba16ded7d2045106c6eeb87d8046f1085a43d832aaa6f534d31ee4e';
export const FROZEN_SYNTHETIC_FIXTURE_CONTRACT_SHA256 = 'b532bb0b2b56b09892b7cea603d0b4107a6acab7d114224a9d0bc19db8171ef4';
export const FROZEN_SYNTHETIC_FIXTURE_TOOL_SHA256 = '42da33feb5bb7aea19a80983f15c1c1747b462c0ea9fc0d766f55f824264c2dc';
export const DOCQA_STAGE_ADAPTER_KIND = 'yiyu.cycle004-run004-docqa-stage-adapter.v2';

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_MANIFEST_PATH = path.join(THIS_DIR, 'cycle004_run004_frontend_chain_manifest.json');
const DEFAULT_DRIVER_PATH = path.join(THIS_DIR, 'cycle004_run004_frontend_driver.mjs');
const DEFAULT_FIXTURE_ROOT = path.resolve(THIS_DIR, '../fixtures/cycle004-run004-docqa-001');
const DEFAULT_FIXTURE_MANIFEST_PATH = path.join(DEFAULT_FIXTURE_ROOT, 'manifest.json');
const DEFAULT_FIXTURE_CONTRACT_PATH = path.join(THIS_DIR, 'cycle004_run004_docqa_fixture_contract.json');
const DEFAULT_FIXTURE_TOOL_PATH = path.join(THIS_DIR, 'cycle004_run004_docqa_fixture.mjs');
const SHA256_PATTERN = /^[a-f0-9]{64}$/;
const EXACT_OBSERVATION_KEYS = Object.freeze([
  'actionExchange',
  'apiExchange',
  'assertions',
  'authorityReceipt',
  'databaseSnapshots',
  'domResultSnapshot',
  'locatorReceipts',
  'screenshotBytes',
  'screenshotMetadata',
  'stageId',
  'trace',
]);

function validateDatabaseSnapshotPair(config, definition, requestId, value) {
  const pair = plainObject(value, `${definition.stageId}.databaseSnapshots`);
  exactKeys(pair, ['after', 'before'], `${definition.stageId}.databaseSnapshots`);
  const validateOne = (phase) => {
    const snapshot = plainObject(pair[phase], `${definition.stageId}.databaseSnapshots.${phase}`);
    if (snapshot.kind !== 'yiyu.run004-stage-database-snapshot.v1'
      || snapshot.schemaVersion !== 1
      || snapshot.runId !== config.runId
      || snapshot.scopeId !== config.scopeId
      || snapshot.stageId !== definition.stageId
      || snapshot.phase !== phase
      || snapshot.requestId !== requestId
      || path.resolve(snapshot.databasePath || '') !== config.databasePath
      || snapshot.queryOnly !== true
      || snapshot.mutationProbeDenied !== true
      || !SHA256_PATTERN.test(snapshot.logicalDigest || '')
      || snapshot.sqlite?.quickCheck?.length !== 1
      || snapshot.sqlite.quickCheck[0] !== 'ok'
      || snapshot.sqlite.foreignKeyViolations !== 0
      || !Array.isArray(snapshot.consistencyChecks)
      || snapshot.consistencyChecks.length < 14
      || snapshot.consistencyChecks.some((check) => check?.passed !== true || check?.violationCount !== 0)) {
      refuse(`${definition.stageId} ${phase} 数据库快照未绑定同一请求或一致性查询失败`);
    }
    return snapshot;
  };
  return { before: validateOne('before'), after: validateOne('after') };
}

const sha256 = (value) => createHash('sha256').update(value).digest('hex');

function refuse(message) {
  throw new Error(`run004 stage adapter v2 拒绝：${message}`);
}

function plainObject(value, label) {
  if (!value || Array.isArray(value) || typeof value !== 'object') refuse(`${label}必须是对象`);
  return value;
}

function nonempty(value, label) {
  if (typeof value !== 'string' || !value.trim()) refuse(`${label}必须是非空字符串`);
  return value;
}

function exactKeys(value, keys, label) {
  const actual = Object.keys(plainObject(value, label)).sort();
  const expected = [...keys].sort();
  if (JSON.stringify(actual) !== JSON.stringify(expected)) refuse(`${label}字段集合不属于冻结合同`);
}

function assertHash(value, label) {
  if (!SHA256_PATTERN.test(value || '')) refuse(`${label}必须是 64 位小写 SHA-256`);
  return value;
}

function canonicalJson(value, label) {
  const visit = (item, pointer) => {
    if (item === null || typeof item === 'string' || typeof item === 'boolean') return item;
    if (typeof item === 'number' && Number.isFinite(item)) return item;
    if (Array.isArray(item)) {
      if (Object.keys(item).length !== item.length) refuse(`${pointer}不能包含稀疏数组或附加字段`);
      return item.map((entry, index) => visit(entry, `${pointer}[${index}]`));
    }
    if (!item || typeof item !== 'object' || Object.getPrototypeOf(item) !== Object.prototype) {
      refuse(`${pointer}必须是可确定性解析的 JSON 值`);
    }
    return Object.fromEntries(Object.keys(item).sort().map((key) => {
      if (item[key] === undefined) refuse(`${pointer}.${key}不能是 undefined`);
      return [key, visit(item[key], `${pointer}.${key}`)];
    }));
  };
  return JSON.stringify(visit(value, label));
}

function positiveInteger(value, label) {
  if (!Number.isInteger(value) || value <= 0) refuse(`${label}必须是正整数`);
  return value;
}

function readFrozenFile(filePath, expectedHash, label) {
  const absolute = path.resolve(filePath);
  const stat = fs.lstatSync(absolute);
  if (!stat.isFile() || stat.isSymbolicLink()) refuse(`${label}必须是普通文件且不能是软链接`);
  const actual = sha256(fs.readFileSync(absolute));
  if (actual !== expectedHash) refuse(`${label}摘要漂移：期望 ${expectedHash}，实际 ${actual}`);
  return Object.freeze({ path: absolute, sha256: actual });
}

export function verifyRun004FrozenAdapterContracts({
  manifestPath = DEFAULT_MANIFEST_PATH,
  driverPath = DEFAULT_DRIVER_PATH,
} = {}) {
  const manifestReceipt = readFrozenFile(manifestPath, FROZEN_CHAIN_MANIFEST_SHA256, 'CHAIN-P0-DOC-QA-001 manifest');
  const driverReceipt = readFrozenFile(driverPath, FROZEN_FRONTEND_DRIVER_SHA256, 'run004 frontend driver');
  const manifest = JSON.parse(fs.readFileSync(manifestReceipt.path, 'utf8'));
  if (manifest.schemaVersion !== 2 || manifest.chainId !== RUN004_CHAIN_ID
    || manifest.executionPolicy?.externalModels !== false || manifest.executionPolicy?.remoteWrites !== false) {
    refuse('冻结 manifest 的版本、链编号或隔离策略不一致');
  }
  if (JSON.stringify(manifest.locatorTemplates) !== JSON.stringify(RUN004_LOCATOR_TEMPLATES)) {
    refuse('冻结 manifest 与 driver 的 locator 模板不一致');
  }
  const selectStageContract = ({ stageId, timeoutMs, requiredLocatorFields, documentRole, receiptKind }) => ({
    stageId, timeoutMs, requiredLocatorFields, documentRole, receiptKind,
  });
  if (JSON.stringify(manifest.stages.map(selectStageContract)) !== JSON.stringify(RUN004_STAGES.map(selectStageContract))) {
    refuse('冻结 manifest 与 driver 的 26 阶段、文档角色或权威回执种类不一致');
  }
  return Object.freeze({ manifest: manifestReceipt, driver: driverReceipt });
}

export function verifyRun004FrozenSyntheticFixture({
  fixtureRoot = DEFAULT_FIXTURE_ROOT,
  fixtureManifestPath = DEFAULT_FIXTURE_MANIFEST_PATH,
  fixtureContractPath = DEFAULT_FIXTURE_CONTRACT_PATH,
  fixtureToolPath = DEFAULT_FIXTURE_TOOL_PATH,
} = {}) {
  const manifestReceipt = readFrozenFile(fixtureManifestPath, FROZEN_SYNTHETIC_FIXTURE_MANIFEST_SHA256, 'run004 合成夹具 manifest');
  const contractReceipt = readFrozenFile(fixtureContractPath, FROZEN_SYNTHETIC_FIXTURE_CONTRACT_SHA256, 'run004 合成夹具合同');
  const toolReceipt = readFrozenFile(fixtureToolPath, FROZEN_SYNTHETIC_FIXTURE_TOOL_SHA256, 'run004 合成夹具校验工具');
  const manifest = JSON.parse(fs.readFileSync(manifestReceipt.path, 'utf8'));
  const contract = JSON.parse(fs.readFileSync(contractReceipt.path, 'utf8'));
  if (manifest.kind !== 'yiyu.synthetic-fixture-manifest.v1' || manifest.schemaVersion !== 1 || manifest.files?.length !== 2) {
    refuse('合成夹具 manifest 类型、版本或文件数量不一致');
  }
  if (contract.kind !== 'yiyu.cycle004-run004-docqa-fixture-contract.v1' || contract.schemaVersion !== 1
    || contract.runId !== 'cycle004-run004' || contract.chainId !== RUN004_CHAIN_ID
    || contract.evidenceTier !== 'T1_SYNTHETIC_DISPOSABLE_ONLY' || contract.containsRealUserData !== false
    || contract.externalModelUsed !== false || contract.documents?.length !== 2
    || contract.runtimeIdentityRules?.fixtureKeysAreNotAuthorityIds !== true
    || contract.runtimeIdentityRules?.captureFromServerReceiptOnly !== true) {
    refuse('合成夹具合同没有绑定本次纯合成隔离链或仍允许预填权威编号');
  }
  const root = path.resolve(fixtureRoot);
  const files = manifest.files.map((item, index) => {
    const document = contract.documents[index];
    if (item.relativePath !== document.relativeStoragePath || item.sha256 !== document.sha256 || item.size !== document.size) {
      refuse(`合成夹具 V${index + 1} manifest 与合同不一致`);
    }
    const absolute = path.resolve(root, item.relativePath);
    const relative = path.relative(root, absolute);
    if (!relative || relative.startsWith('..') || path.isAbsolute(relative)) refuse(`合成夹具 V${index + 1} 路径越界`);
    const stat = fs.lstatSync(absolute);
    if (!stat.isFile() || stat.isSymbolicLink() || stat.size !== item.size || sha256(fs.readFileSync(absolute)) !== item.sha256) {
      refuse(`合成夹具 V${index + 1} 文件摘要、大小或文件类型漂移`);
    }
    return Object.freeze({ path: absolute, sha256: item.sha256, size: item.size });
  });
  return Object.freeze({ manifest: manifestReceipt, contract: contractReceipt, tool: toolReceipt, contractPayload: contract, files: Object.freeze(files) });
}

function validateAdapterConfig(config, fixtureContract) {
  const item = plainObject(config, 'config');
  if (item.runId !== 'cycle004-run004' || item.chainId !== RUN004_CHAIN_ID) refuse('config 未绑定冻结运行和黄金链');
  if (item.permit?.payload?.externalModelsEnabled !== false || item.permit?.payload?.remoteWritesEnabled !== false) {
    refuse('adapter 只允许 external model off / remote writes off');
  }
  nonempty(item.backendBase, 'config.backendBase');
  nonempty(item.evidenceDir, 'config.evidenceDir');
  const fixture = plainObject(item.fixture, 'config.fixture');
  nonempty(fixture.clientId, 'config.fixture.clientId');
  nonempty(fixture.sandboxId, 'config.fixture.sandboxId');
  exactKeys(fixture.documents, ['v1', 'v2'], 'config.fixture.documents');
  for (const [key, contractDocument] of [['v1', fixtureContract.documents[0]], ['v2', fixtureContract.documents[1]]]) {
    const document = plainObject(fixture.documents[key], `config.fixture.documents.${key}`);
    exactKeys(document, ['contentSha256', 'fileName'], `config.fixture.documents.${key}`);
    if (document.fileName !== fixtureContract.importPath || assertHash(document.contentSha256, `${key}.contentSha256`) !== contractDocument.sha256) {
      refuse(`${key} 运行夹具文件名或内容摘要未绑定冻结合成文件`);
    }
  }
  return item;
}

function frozenDefinition(definition) {
  const item = plainObject(definition, 'definition');
  const expected = RUN004_STAGES.find((stage) => stage.stageId === item.stageId);
  if (!expected) refuse('运行阶段不在冻结 manifest 中');
  for (const field of ['nameZh', 'timeoutMs', 'documentRole', 'receiptKind']) {
    if (item[field] !== expected[field]) refuse(`${item.stageId}.${field} 与冻结阶段定义不一致`);
  }
  if (JSON.stringify(item.requiredLocatorFields) !== JSON.stringify(expected.requiredLocatorFields)) {
    refuse(`${item.stageId}.requiredLocatorFields 与冻结阶段定义不一致`);
  }
  return expected;
}

function interpolate(template, values, label) {
  const rendered = template.replace(/\$\{([^}]+)\}/g, (_, key) => nonempty(values[key], `${label}.${key}`));
  if (rendered.includes('${')) refuse(`${label}仍含未解析变量`);
  return rendered;
}

function validateLocators(config, definition, authorityReceipt, locatorReceipts) {
  const records = plainObject(locatorReceipts, `${definition.stageId}.locatorReceipts`);
  const actualFields = Object.keys(records).sort();
  const expectedFields = [...definition.requiredLocatorFields].sort();
  if (JSON.stringify(actualFields) !== JSON.stringify(expectedFields)) refuse(`${definition.stageId} locator 回执字段必须精确覆盖冻结阶段`);
  const authority = plainObject(authorityReceipt, `${definition.stageId}.authorityReceipt`);
  const document = authority.document === null ? {} : plainObject(authority.document, `${definition.stageId}.authorityReceipt.document`);
  const values = {
    clientId: config.fixture.clientId,
    documentId: document.documentId,
    evidenceId: document.evidenceId,
    messageId: authority.answerMessageId,
  };
  for (const field of definition.requiredLocatorFields) {
    const receipt = plainObject(records[field], `${definition.stageId}.${field}`);
    exactKeys(receipt, ['count', 'testId'], `${definition.stageId}.${field}`);
    const template = RUN004_LOCATOR_TEMPLATES[field];
    if (!template) refuse(`${definition.stageId} 使用了未冻结 locator 字段 ${field}`);
    const expected = interpolate(template, values, `${definition.stageId}.${field}`);
    if (receipt.testId !== expected) refuse(`${definition.stageId}.${field} 未使用服务器回执动态生成的唯一 testid`);
    if (receipt.count !== 1) refuse(`${definition.stageId}.${field} 必须精确命中 1 个元素，实际 ${receipt.count}`);
  }
}

function validateApi(config, definition, apiExchange, reportedAuthorityReceipt) {
  const api = plainObject(apiExchange, `${definition.stageId}.apiExchange`);
  exactKeys(api, ['method', 'requestId', 'responseBody', 'responseBodyRaw', 'status', 'url'], `${definition.stageId}.apiExchange`);
  const method = nonempty(api.method, `${definition.stageId}.apiExchange.method`).toUpperCase();
  const url = nonempty(api.url, `${definition.stageId}.apiExchange.url`);
  if (!url.startsWith(`${config.backendBase}/`)) refuse(`${definition.stageId} API 越过隔离后端`);
  if (!Number.isInteger(api.status)) refuse(`${definition.stageId} API 缺少 HTTP 状态`);
  const body = plainObject(api.responseBody, `${definition.stageId}.apiExchange.responseBody`);
  if (api.status === 200 && Object.keys(body).length === 0) refuse(`${definition.stageId} HTTP 200 不能单独作为成功依据`);
  const requestId = nonempty(api.requestId, `${definition.stageId}.apiExchange.requestId`);
  const responseBodyRaw = nonempty(api.responseBodyRaw, `${definition.stageId}.apiExchange.responseBodyRaw`);
  let parsedBody;
  try {
    parsedBody = JSON.parse(responseBodyRaw);
  } catch {
    refuse(`${definition.stageId} API 原始响应不是有效 JSON`);
  }
  plainObject(parsedBody, `${definition.stageId}.apiExchange.responseBodyRaw(parsed)`);
  if (canonicalJson(parsedBody, `${definition.stageId}.apiExchange.responseBodyRaw(parsed)`)
    !== canonicalJson(body, `${definition.stageId}.apiExchange.responseBody`)) {
    refuse(`${definition.stageId} responseBody 与原始 API 响应不一致`);
  }
  const responseAuthority = plainObject(parsedBody.authorityReceipt, `${definition.stageId}.apiExchange.responseBodyRaw.authorityReceipt`);
  if (canonicalJson(responseAuthority, `${definition.stageId}.apiExchange.responseBodyRaw.authorityReceipt`)
    !== canonicalJson(reportedAuthorityReceipt, `${definition.stageId}.authorityReceipt`)) {
    refuse(`${definition.stageId} runtime 自报 authorityReceipt 与原始 API 响应不一致`);
  }
  const responseBytes = Buffer.from(responseBodyRaw, 'utf8');
  return {
    ...api,
    method,
    url,
    requestId,
    responseBody: parsedBody,
    responseBodyRaw,
    responseBytes,
    responseSha256: sha256(responseBytes),
    authorityReceipt: responseAuthority,
  };
}

function validateTrace(definition, trace, apiExchange) {
  const item = plainObject(trace, `${definition.stageId}.trace`);
  exactKeys(item, ['events', 'requestId', 'responseSha256', 'stageId'], `${definition.stageId}.trace`);
  if (item.stageId !== definition.stageId || !Array.isArray(item.events) || item.events.length === 0) {
    refuse(`${definition.stageId} trace 必须绑定阶段且至少包含一个事件`);
  }
  if (nonempty(item.requestId, `${definition.stageId}.trace.requestId`) !== apiExchange.requestId) {
    refuse(`${definition.stageId} trace requestId 与 API 请求不一致`);
  }
  if (assertHash(item.responseSha256, `${definition.stageId}.trace.responseSha256`) !== apiExchange.responseSha256) {
    refuse(`${definition.stageId} trace 响应摘要与原始 API 响应不一致`);
  }
  item.events.forEach((event, index) => plainObject(event, `${definition.stageId}.trace.events[${index}]`));
  return {
    stageId: item.stageId,
    requestId: item.requestId,
    responseSha256: item.responseSha256,
    events: item.events.map((event) => ({ ...event })),
  };
}

function requireAuthorityDocument(authority, definition) {
  if (definition.documentRole === 'NONE') {
    if (authority.document !== null) refuse(`${definition.stageId} 在服务器产生编号前不得预填 document`);
    return null;
  }
  return plainObject(authority.document, `${definition.stageId}.authorityReceipt.document`);
}

function validateStrongStageFacts(config, definition, authorityReceipt) {
  const authority = plainObject(authorityReceipt, `${definition.stageId}.authorityReceipt`);
  const facts = plainObject(authority.facts, `${definition.stageId}.authorityReceipt.facts`);
  const document = requireAuthorityDocument(authority, definition);
  if (facts.receiptKind !== definition.receiptKind) refuse(`${definition.stageId} receiptKind 与冻结阶段不一致`);
  const requireImportFacts = (expectedHash) => {
    if (facts.commandAccepted !== true || facts.fixturePayloadSha256 !== expectedHash || facts.dedupSkipped !== false
      || facts.importedCountClaimedAsFinal !== false || facts.processedCountClaimedAsFinal !== false) {
      refuse(`${definition.stageId} 导入必须由内容摘要、非去重跳过和非计数型最终回执共同证明`);
    }
  };
  const requireActivationFacts = () => {
    if (facts.activationState !== 'committed' || facts.vectorProjectionState !== 'ready_nonempty'
      || positiveInteger(facts.projectionCount, `${definition.stageId}.projectionCount`) < 1
      || facts.readyEmpty !== false || facts.jobCompletedOnly !== false) {
      refuse(`${definition.stageId} 必须证明 active、非空向量投影，不能只证明任务完成`);
    }
  };
  const requireCitationFacts = () => {
    if (facts.opened !== true || facts.openedDocumentId !== document.documentId
      || facts.openedEvidenceId !== document.evidenceId || facts.openedSourceId !== document.sourceId
      || facts.openedContentSha256 !== document.contentSha256) {
      refuse(`${definition.stageId} 引用打开未绑定服务器文档、证据、来源和内容摘要`);
    }
  };
  switch (definition.receiptKind) {
    case 'CLIENT_OPEN':
      if (facts.scopeResolved !== true || facts.clientVisible !== true) refuse('客户打开未证明隔离范围与可见性');
      break;
    case 'IMPORT_V1_COMMAND':
      requireImportFacts(config.fixture.documents.v1.contentSha256);
      break;
    case 'IMPORT_V2_COMMAND':
      requireImportFacts(config.fixture.documents.v2.contentSha256);
      nonempty(facts.predecessorDocumentId, `${definition.stageId}.predecessorDocumentId`);
      break;
    case 'V1_ACTIVATION':
    case 'V1_RESTORED_ACTIVATION':
    case 'V2_ACTIVATION':
      requireActivationFacts();
      break;
    case 'V1_ORIGINAL_OPEN':
    case 'V1_RESTORED_ORIGINAL_OPEN':
    case 'V2_ORIGINAL_OPEN':
      if (facts.opened !== true || facts.openedDocumentId !== document.documentId || facts.openedContentSha256 !== document.contentSha256) {
        refuse(`${definition.stageId} 原文打开未绑定服务器文档和内容摘要`);
      }
      break;
    case 'V1_ATTACH':
    case 'V1_RESTORED_ATTACH':
    case 'V2_ATTACH':
      if (facts.workingDocumentAccepted !== true || facts.acceptedDocumentId !== document.documentId) refuse(`${definition.stageId} 附件选择未绑定权威文档`);
      break;
    case 'V1_QUESTION':
    case 'V1_RESTORED_QUESTION':
    case 'V2_QUESTION':
      if (facts.chatRequestAccepted !== true || facts.workingDocumentAccepted !== true || facts.externalModelUsed !== false) {
        refuse(`${definition.stageId} 问题提交未证明引用资料有效或隔离模型关闭`);
      }
      break;
    case 'V1_ANSWER':
    case 'V1_RESTORED_ANSWER':
    case 'V2_ANSWER':
      if (facts.answerState !== 'final' || facts.answerMessageId !== authority.answerMessageId
        || facts.citedDocumentId !== document.documentId || facts.citedEvidenceId !== document.evidenceId
        || facts.citedSourceId !== document.sourceId) {
        refuse(`${definition.stageId} 回答未绑定动态消息编号和精确来源三重身份`);
      }
      break;
    case 'V1_CITATION_OPEN':
    case 'V1_RESTORED_CITATION_OPEN':
    case 'V2_CITATION_OPEN':
      requireCitationFacts();
      if (definition.receiptKind === 'V2_CITATION_OPEN' && facts.predecessorMatched !== false) refuse('V2 引用仍可能命中 V1 前身');
      break;
    case 'V1_REVOKE_REQUEST':
      if (facts.preflightEligible !== true || facts.targetSourceId !== document.sourceId) refuse('撤销请求未绑定同一来源资格预检');
      break;
    case 'V1_REVOKE_COMMAND':
      if (!authority.commandId || facts.lifecycleCommandId !== authority.commandId
        || facts.sourceQueryable !== false || facts.documentsQueryable !== false || facts.v2Queryable !== false
        || facts.knowledgeQueryable !== false || facts.vectorQueryable !== false) {
        refuse('撤销未证明命令回执及 source/doc/v2/knowledge/vector 全部不可查询');
      }
      break;
    case 'V1_REVOKED_CITATION':
      if (facts.citationDisabled !== true || !facts.disabledReason || facts.sourceQueryable !== false
        || facts.documentsQueryable !== false || facts.v2Queryable !== false
        || facts.knowledgeQueryable !== false || facts.vectorQueryable !== false) {
        refuse('旧引用未由撤销权威及全投影 fail-closed 证明禁用');
      }
      break;
    case 'V1_TRASH_LOCATE':
      if (facts.trashedDocumentLocated !== true || facts.trashLifecycle !== 'REVOKED') refuse('垃圾箱未精确定位撤销文档');
      break;
    case 'V1_RESTORE_COMMAND':
      if (!authority.commandId || facts.restoreSubmitted !== true || facts.commandAccepted !== true
        || facts.targetDocumentId !== document.documentId) refuse('恢复命令未绑定撤销文档和服务器命令回执');
      break;
    default:
      refuse(`${definition.stageId} 没有 adapter v2 强证据规则`);
  }
}

function artifactReceipt(config, definition, kind, value, artifactSink) {
  const bytes = Buffer.isBuffer(value) ? value : Buffer.from(JSON.stringify(value, null, 2));
  if (!bytes.length) refuse(`${definition.stageId} ${kind} 证据为空`);
  const expectedHash = sha256(bytes);
  const receipt = plainObject(artifactSink.writeArtifact({ bytes, kind, stageId: definition.stageId }), `${definition.stageId}.${kind} artifact sink 回执`);
  exactKeys(receipt, ['path', 'sha256'], `${definition.stageId}.${kind} artifact sink 回执`);
  const receiptPath = path.resolve(nonempty(receipt.path, `${definition.stageId}.${kind}.path`));
  const relative = path.relative(config.evidenceDir, receiptPath);
  if (!relative || relative.startsWith('..') || path.isAbsolute(relative)) refuse(`${definition.stageId}.${kind} 越过证据目录`);
  if (assertHash(receipt.sha256, `${definition.stageId}.${kind}.sha256`) !== expectedHash) refuse(`${definition.stageId}.${kind} sink 摘要与内容不一致`);
  return { stageId: definition.stageId, path: receiptPath, sha256: expectedHash };
}

function authorityStateSnapshot(ledger) {
  return structuredClone(ledger?.authorityBindings || {
    v1: null, v1Revoked: null, v1Restored: null, v2: null,
    answers: { v1: null, v1Restored: null, v2: null },
    commands: { importV1: null, revokeV1: null, restoreV1: null, importV2: null },
  });
}

export function createRun004DocqaStageAdapter({
  runtime,
  artifactSink,
  manifestPath = DEFAULT_MANIFEST_PATH,
  driverPath = DEFAULT_DRIVER_PATH,
  fixtureRoot = DEFAULT_FIXTURE_ROOT,
  fixtureManifestPath = DEFAULT_FIXTURE_MANIFEST_PATH,
  fixtureContractPath = DEFAULT_FIXTURE_CONTRACT_PATH,
  fixtureToolPath = DEFAULT_FIXTURE_TOOL_PATH,
} = {}) {
  verifyRun004FrozenAdapterContracts({ manifestPath, driverPath });
  const fixtureReceipt = verifyRun004FrozenSyntheticFixture({ fixtureRoot, fixtureManifestPath, fixtureContractPath, fixtureToolPath });
  if (!runtime || typeof runtime.observeStage !== 'function') refuse('缺少可注入的前台/CDP runtime.observeStage');
  if (!artifactSink || typeof artifactSink.writeArtifact !== 'function') refuse('缺少证据 artifact sink');

  let boundConfig = null;
  let shadowLedger = null;
  let poisoned = false;

  const runStage = async ({ config, definition, signal }) => {
    if (poisoned) refuse('本 adapter 已因前序证据失败锁死，必须创建新实例重试');
    const frozen = frozenDefinition(definition);
    validateAdapterConfig(config, fixtureReceipt.contractPayload);
    if (boundConfig && boundConfig !== config) refuse('同一 adapter 运行期间禁止切换 config 或隔离范围');
    if (!boundConfig) {
      boundConfig = config;
      shadowLedger = createRun004EvidenceLedger(config);
    }
    const next = shadowLedger.stages.find((stage) => stage.status !== 'PASS');
    if (!next || next.stageId !== frozen.stageId) refuse(`${frozen.stageId} 不是当前顺序中的下一阶段`);

    const observation = await runtime.observeStage({
      chainId: RUN004_CHAIN_ID,
      config,
      definition: frozen,
      knownAuthorityBindings: authorityStateSnapshot(shadowLedger),
      requiredLocatorFields: [...frozen.requiredLocatorFields],
      signal,
    });
    try {
      exactKeys(observation, EXACT_OBSERVATION_KEYS, `${frozen.stageId}.observation`);
      if (observation.stageId !== frozen.stageId) refuse(`${frozen.stageId} observation 阶段错配`);
      const apiExchange = validateApi(config, frozen, observation.apiExchange, observation.authorityReceipt);
      const authorityReceipt = apiExchange.authorityReceipt;
      const databaseSnapshots = validateDatabaseSnapshotPair(
        config,
        frozen,
        nonempty(apiExchange.responseBody.requestId, `${frozen.stageId}.authorityResponse.requestId`),
        observation.databaseSnapshots,
      );
      validateLocators(config, frozen, authorityReceipt, observation.locatorReceipts);
      const trace = validateTrace(frozen, observation.trace, apiExchange);
      validateStrongStageFacts(config, frozen, authorityReceipt);
      const assertions = plainObject(observation.assertions, `${frozen.stageId}.assertions`);
      const screenshotMetadata = plainObject(observation.screenshotMetadata, `${frozen.stageId}.screenshotMetadata`);
      exactKeys(screenshotMetadata, ['height', 'width'], `${frozen.stageId}.screenshotMetadata`);
      if (!Number.isInteger(screenshotMetadata.width) || screenshotMetadata.width <= 0
        || !Number.isInteger(screenshotMetadata.height) || screenshotMetadata.height <= 0) {
        refuse(`${frozen.stageId} 截图尺寸必须是非零整数`);
      }
      plainObject(observation.domResultSnapshot, `${frozen.stageId}.domResultSnapshot`);

      const screenshotReceipt = artifactReceipt(config, frozen, 'screenshot', observation.screenshotBytes, artifactSink);
      const domResultReceipt = artifactReceipt(config, frozen, 'dom-result-snapshot', observation.domResultSnapshot, artifactSink);
      const traceReceipt = artifactReceipt(config, frozen, 'trace', trace, artifactSink);
      const databaseBeforeReceipt = {
        ...artifactReceipt(config, frozen, 'database-before', databaseSnapshots.before, artifactSink),
        logicalDigest: databaseSnapshots.before.logicalDigest,
        phase: 'before',
        queryOnly: true,
        requestId: databaseSnapshots.before.requestId,
      };
      const databaseAfterReceipt = {
        ...artifactReceipt(config, frozen, 'database-after', databaseSnapshots.after, artifactSink),
        logicalDigest: databaseSnapshots.after.logicalDigest,
        phase: 'after',
        queryOnly: true,
        requestId: databaseSnapshots.after.requestId,
      };
      const apiReceipt = {
        ...artifactReceipt(config, frozen, 'api-response', apiExchange.responseBytes, artifactSink),
        method: apiExchange.method,
        url: apiExchange.url,
        status: apiExchange.status,
        requestId: apiExchange.requestId,
        responseSha256: apiExchange.responseSha256,
      };
      const receipt = {
        screenshotReceipt,
        domResultReceipt,
        traceReceipt,
        apiReceipt,
        authorityReceipt,
        databaseBeforeReceipt,
        databaseAfterReceipt,
        assertions: {
          ...assertions,
          domResultSnapshotSha256: domResultReceipt.sha256,
          screenshotWidth: observation.screenshotMetadata.width,
          screenshotHeight: observation.screenshotMetadata.height,
        },
      };
      startRun004Stage(shadowLedger, frozen.stageId);
      passRun004Stage(shadowLedger, config, frozen.stageId, receipt);
      return receipt;
    } catch (error) {
      poisoned = true;
      if (error instanceof Error && error.message.startsWith('run004 stage adapter v2 拒绝：')) throw error;
      refuse(error instanceof Error ? error.message : String(error));
    }
  };
  runStage.getAuthorityBindings = () => authorityStateSnapshot(shadowLedger);
  runStage.getEvidenceLedger = () => (shadowLedger ? structuredClone(shadowLedger) : null);
  return runStage;
}

export const RUN004_CURRENT_AUTHORITY_BLOCKERS = Object.freeze([
  Object.freeze({
    id: 'DOCQA-BLOCK-P0-SERVER-RECEIPT-V2',
    stages: RUN004_STAGES.map((item) => item.stageId),
    reasonZh: '26 阶段证据 adapter 已能动态消费统一服务器权威回执，但尚无真实运行证据证明候选后端会为每一阶段签发 yiyu.docqa-stage-authority-receipt.v2；没有该回执就必须拒绝通过。',
  }),
  Object.freeze({
    id: 'DOCQA-BLOCK-P0-REAL-BROWSER-RUN',
    stages: RUN004_STAGES.map((item) => item.stageId),
    reasonZh: '尚未在一次性隔离实验室中用真实前台、真实 API 和真实候选数据库完整执行 26 阶段；合成 adapter 测试不能替代前台闭环。',
  }),
  Object.freeze({
    id: 'DOCQA-BLOCK-P0-TRUSTED-LAUNCH',
    stages: [],
    reasonZh: '尚未获得并消费本轮一次性隔离实验室的可信 permit、scope、运行进程哈希和数据库快照；因此不能启动服务、写入候选库或宣称真实运行。',
  }),
]);

export function createRun004DocqaAdapterStaticReport() {
  const contracts = verifyRun004FrozenAdapterContracts();
  const fixture = verifyRun004FrozenSyntheticFixture();
  return Object.freeze({
    schemaVersion: 2,
    kind: DOCQA_STAGE_ADAPTER_KIND,
    chainId: RUN004_CHAIN_ID,
    status: 'CANDIDATE_NOT_EXECUTED',
    runtimeClaims: false,
    contracts,
    fixture: { manifest: fixture.manifest, contract: fixture.contract, tool: fixture.tool, files: fixture.files },
    stages: RUN004_STAGES.map((item) => ({ stageId: item.stageId, status: 'NOT_EVALUATED' })),
    blockers: RUN004_CURRENT_AUTHORITY_BLOCKERS,
  });
}
