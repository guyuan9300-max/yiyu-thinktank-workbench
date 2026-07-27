import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { isDeepStrictEqual } from 'node:util';

export const DOCQA_FIXTURE_KIND = 'yiyu.synthetic-fixture-manifest.v1';
export const DOCQA_FIXTURE_CONTRACT_KIND = 'yiyu.cycle004-run004-docqa-fixture-contract.v1';
export const DOCQA_FIXTURE_ID = 'FIXTURE-DOCQA-SAME-NAME-V1-V2-001';
export const DOCQA_IMPORT_PATH = '同名验证资料.txt';
export const DOCQA_FAMILY_SEMANTIC_KEY = 'DOCQA-FAMILY-SAME-NAME-001';

const V1_CONTENT = `FIXTURE_DECLARATION=T1_SYNTHETIC_DISPOSABLE_ONLY
FICTIONALITY=ALL_NAMES_ORGANIZATIONS_DATES_AND_EVENTS_ARE_INVENTED
FIXTURE_FAMILY_KEY=DOCQA-FAMILY-SAME-NAME-001
FIXTURE_VERSION_KEY=DOCQA-FIXTURE-V1
IMPORT_PATH=同名验证资料.txt
VERSION_MARKER=DOCQA-V1-ALPHA-731

这是一次性隔离实验室使用的完全虚构资料。
虚构项目代号：星港试验项目。
当前计划日期：2042-03-14。
当前计划动作：蓝色灯塔检查。
当前负责角色：虚构角色甲。
唯一检索锚点：ANCHOR-DOCQA-V1-BLUE-731。

回答规则：询问当前计划时，只能回答“2042-03-14、蓝色灯塔检查、虚构角色甲”。
`;

const V2_CONTENT = `FIXTURE_DECLARATION=T1_SYNTHETIC_DISPOSABLE_ONLY
FICTIONALITY=ALL_NAMES_ORGANIZATIONS_DATES_AND_EVENTS_ARE_INVENTED
FIXTURE_FAMILY_KEY=DOCQA-FAMILY-SAME-NAME-001
FIXTURE_VERSION_KEY=DOCQA-FIXTURE-V2
IMPORT_PATH=同名验证资料.txt
VERSION_MARKER=DOCQA-V2-BETA-731

这是一次性隔离实验室使用的完全虚构资料。
虚构项目代号：星港试验项目。
版本替换声明：本 V2 明确替换 V1 的计划日期、计划动作和负责角色。
当前计划日期：2042-04-22。
当前计划动作：绿色灯塔复核。
当前负责角色：虚构角色乙。
唯一检索锚点：ANCHOR-DOCQA-V2-GREEN-731。

回答规则：询问当前计划时，只能回答“2042-04-22、绿色灯塔复核、虚构角色乙”，不得沿用 V1 事实。
`;

export const DOCQA_FIXTURE_DOCUMENTS = Object.freeze([
  Object.freeze({
    version: 1,
    fixtureVersionKey: 'DOCQA-FIXTURE-V1',
    relativeStoragePath: `v1/${DOCQA_IMPORT_PATH}`,
    content: V1_CONTENT,
    uniqueAnchor: 'ANCHOR-DOCQA-V1-BLUE-731',
  }),
  Object.freeze({
    version: 2,
    fixtureVersionKey: 'DOCQA-FIXTURE-V2',
    relativeStoragePath: `v2/${DOCQA_IMPORT_PATH}`,
    content: V2_CONTENT,
    uniqueAnchor: 'ANCHOR-DOCQA-V2-GREEN-731',
  }),
]);

const FORBIDDEN_REAL_DATA_PATTERNS = Object.freeze([
  [
    'KNOWN_REAL_PROJECT',
    /\u65e5\u6148|\u76ca\u8bed\u667a\u5e93|\u987e\u6e90\u6e90/u,
  ],
  ['CONTACT_DATA', /(?:1[3-9]\d{9}|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|微信号|手机号|银行卡)/u],
  ['IDENTITY_DATA', /(?:\d{17}[\dXx]|身份证号|统一社会信用代码|详细住址)/u],
  ['EXTERNAL_LOCATION', /(?:https?:\/\/|file:\/\/)/u],
]);

export class DocqaFixtureValidationError extends Error {
  constructor(code, message, details = {}) {
    super(message);
    this.name = 'DocqaFixtureValidationError';
    this.code = code;
    this.details = details;
  }
}

function fail(code, message, details) {
  throw new DocqaFixtureValidationError(code, message, details);
}

function sha256(raw) {
  return createHash('sha256').update(raw).digest('hex');
}

function canonicalJson(value) {
  return `${JSON.stringify(value, null, 2)}\n`;
}

function exactKeys(value, keys, label) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) fail('INVALID_STRUCTURE', `${label} 必须是对象`);
  const actual = Object.keys(value).sort();
  const expected = [...keys].sort();
  if (!isDeepStrictEqual(actual, expected)) fail('UNDECLARED_FIELD', `${label} 含缺失或未声明字段`, { actual, expected });
}

function safeRelative(relativePath) {
  return typeof relativePath === 'string'
    && relativePath.length > 0
    && !path.isAbsolute(relativePath)
    && !relativePath.split(/[\\/]/u).includes('..')
    && relativePath === relativePath.replaceAll('\\', '/');
}

function expectedManifest() {
  return {
    files: DOCQA_FIXTURE_DOCUMENTS.map((document) => {
      const raw = Buffer.from(document.content, 'utf8');
      return { relativePath: document.relativeStoragePath, sha256: sha256(raw), size: raw.length };
    }),
    kind: DOCQA_FIXTURE_KIND,
    schemaVersion: 1,
  };
}

function expectedContract() {
  const manifest = expectedManifest();
  return {
    schemaVersion: 1,
    kind: DOCQA_FIXTURE_CONTRACT_KIND,
    runId: 'cycle004-run004',
    chainId: 'CHAIN-P0-DOC-QA-001',
    fixtureId: DOCQA_FIXTURE_ID,
    evidenceTier: 'T1_SYNTHETIC_DISPOSABLE_ONLY',
    containsRealUserData: false,
    externalModelUsed: false,
    importPath: DOCQA_IMPORT_PATH,
    familySemanticKey: DOCQA_FAMILY_SEMANTIC_KEY,
    documents: DOCQA_FIXTURE_DOCUMENTS.map((document, index) => ({
      fixtureVersionKey: document.fixtureVersionKey,
      expectedVersion: document.version,
      relativeStoragePath: document.relativeStoragePath,
      sha256: manifest.files[index].sha256,
      size: manifest.files[index].size,
    })),
    runtimeIdentityRules: {
      fixtureKeysAreNotAuthorityIds: true,
      captureFromServerReceiptOnly: true,
      requiredAuthorityFields: ['documentId', 'evidenceId', 'sourceId', 'versionFamilyId', 'versionNumber', 'predecessorDocumentId'],
      v1PredecessorMustBeNull: true,
      v2MustDifferFromV1: ['documentId', 'evidenceId', 'sourceId'],
      v2MustEqualV1: ['versionFamilyId'],
      v2PredecessorMustEqual: 'v1.documentId',
    },
    acceptance: {
      question: '星港试验项目的当前计划日期、计划动作和负责角色分别是什么？',
      v1ExpectedAnswer: '2042-03-14、蓝色灯塔检查、虚构角色甲',
      v2ExpectedAnswer: '2042-04-22、绿色灯塔复核、虚构角色乙',
      v1UniqueAnchor: 'ANCHOR-DOCQA-V1-BLUE-731',
      v2UniqueAnchor: 'ANCHOR-DOCQA-V2-GREEN-731',
      afterV1Revocation: 'V1 引用必须禁用并说明来源已撤销；V1 不得参与 V2 去重胜出。',
      afterV2Import: '回答必须只绑定 V2 的 document/evidence/source 身份和 V2 唯一锚点，不得引用 V1。',
    },
  };
}

function walkFixture(root) {
  const files = [];
  const directories = [];
  const walk = (directory, relativeDirectory = '') => {
    for (const name of fs.readdirSync(directory).sort()) {
      const absolute = path.join(directory, name);
      const relative = path.posix.join(relativeDirectory, name);
      const stat = fs.lstatSync(absolute);
      if (stat.isSymbolicLink()) fail('SYMLINK_FORBIDDEN', '合成夹具不得包含软链接', { relative });
      if (stat.isDirectory()) {
        directories.push(relative);
        walk(absolute, relative);
      } else if (stat.isFile()) {
        files.push(relative);
      } else {
        fail('NON_REGULAR_FILE', '合成夹具只允许普通文件', { relative });
      }
    }
  };
  walk(root);
  return { directories, files };
}

function assertReadOnly(absolute, relative) {
  if ((fs.statSync(absolute).mode & 0o222) !== 0) fail('WRITABLE_FIXTURE', '合成夹具文件必须只读', { relative });
}

function assertSynthetic(document, raw) {
  const text = raw.toString('utf8');
  if (!raw.equals(Buffer.from(text, 'utf8')) || text.includes('\0')) fail('NON_TEXT_FIXTURE', '夹具必须是 UTF-8 纯文本');
  for (const [kind, pattern] of FORBIDDEN_REAL_DATA_PATTERNS) {
    if (pattern.test(text)) fail('REAL_DATA_CHARACTERISTIC', '夹具出现禁止的真实资料特征', { kind, version: document.version });
  }
  if (text !== document.content) fail('UNAPPROVED_CONTENT', '夹具内容不是冻结的完全虚构模板', { version: document.version });
  for (const marker of [
    'FIXTURE_DECLARATION=T1_SYNTHETIC_DISPOSABLE_ONLY',
    'FICTIONALITY=ALL_NAMES_ORGANIZATIONS_DATES_AND_EVENTS_ARE_INVENTED',
    `FIXTURE_FAMILY_KEY=${DOCQA_FAMILY_SEMANTIC_KEY}`,
    `FIXTURE_VERSION_KEY=${document.fixtureVersionKey}`,
    `IMPORT_PATH=${DOCQA_IMPORT_PATH}`,
    document.uniqueAnchor,
  ]) {
    if (!text.includes(marker)) fail('MISSING_SYNTHETIC_MARKER', '夹具缺少合成身份或唯一锚点', { marker, version: document.version });
  }
}

function validateNormalizedAuthorityReceipt(document, receipt) {
  exactKeys(
    receipt,
    ['documentId', 'evidenceId', 'sourceId', 'versionFamilyId', 'versionNumber', 'predecessorDocumentId'],
    `${document.fixtureVersionKey} 服务器权威回执`,
  );
  const authorityFields = ['documentId', 'evidenceId', 'sourceId', 'versionFamilyId'];
  const forbiddenLogicalValues = new Set([
    DOCQA_FIXTURE_ID,
    DOCQA_IMPORT_PATH,
    DOCQA_FAMILY_SEMANTIC_KEY,
    ...DOCQA_FIXTURE_DOCUMENTS.flatMap((item) => [item.fixtureVersionKey, item.uniqueAnchor]),
  ]);
  for (const field of authorityFields) {
    const value = receipt[field];
    if (typeof value !== 'string' || value.trim() !== value || value.length < 3) {
      fail('INVALID_AUTHORITY_ID', '服务器权威编号必须是非空规范字符串', { field });
    }
    if (forbiddenLogicalValues.has(value)) {
      fail('FIXTURE_KEY_AS_AUTHORITY_ID', '夹具逻辑键不得冒充服务器权威编号', { field, value });
    }
  }
  if (new Set(authorityFields.map((field) => receipt[field])).size !== authorityFields.length) {
    fail('AUTHORITY_ID_COLLISION', '同一版本的文档、证据、来源和版本族编号不得互相冒充');
  }
  if (receipt.versionNumber !== document.version) {
    fail('VERSION_NUMBER_MISMATCH', '服务器版本号与当前夹具阶段不一致', { expected: document.version, actual: receipt.versionNumber });
  }
  if (receipt.predecessorDocumentId !== null && (typeof receipt.predecessorDocumentId !== 'string' || !receipt.predecessorDocumentId)) {
    fail('INVALID_PREDECESSOR_ID', '前身文档编号必须是非空字符串或 null');
  }
  return receipt;
}

export function validateDocqaRuntimeIdentityBinding(fixtureVersionKey, normalizedAuthorityReceipt, v1NormalizedAuthorityReceipt = null) {
  const document = DOCQA_FIXTURE_DOCUMENTS.find((item) => item.fixtureVersionKey === fixtureVersionKey);
  if (!document) fail('UNKNOWN_FIXTURE_VERSION_KEY', '未知的夹具版本逻辑键');
  const current = validateNormalizedAuthorityReceipt(document, normalizedAuthorityReceipt);
  if (document.version === 1) {
    if (current.predecessorDocumentId !== null) fail('V1_PREDECESSOR_FORBIDDEN', 'V1 不得预设前身文档');
  } else {
    if (!v1NormalizedAuthorityReceipt) fail('V1_RECEIPT_REQUIRED', '绑定 V2 前必须提供运行时捕获的 V1 权威回执');
    const v1 = validateNormalizedAuthorityReceipt(DOCQA_FIXTURE_DOCUMENTS[0], v1NormalizedAuthorityReceipt);
    for (const field of ['documentId', 'evidenceId', 'sourceId']) {
      if (current[field] === v1[field]) fail('V2_AUTHORITY_ID_NOT_NEW', 'V2 必须拥有新的服务器权威编号', { field });
    }
    if (current.versionFamilyId !== v1.versionFamilyId) fail('VERSION_FAMILY_MISMATCH', 'V2 必须加入 V1 的服务器权威版本族');
    if (current.predecessorDocumentId !== v1.documentId) fail('PREDECESSOR_MISMATCH', 'V2 前身必须精确指向 V1 服务器文档编号');
  }
  return {
    fixtureVersionKey,
    expectedVersion: document.version,
    authorityReceipt: { ...current },
    capturedFromServerReceipt: true,
  };
}

export function validateDocqaFixturePackage(rootValue, contractPathValue) {
  const requestedRoot = path.resolve(rootValue);
  if (!fs.existsSync(requestedRoot) || !fs.lstatSync(requestedRoot).isDirectory() || fs.lstatSync(requestedRoot).isSymbolicLink()) {
    fail('INVALID_ROOT', '合成夹具根目录不存在或不安全');
  }
  // macOS exposes /tmp and /var through system-owned aliases. Canonicalize those
  // parent aliases, while still rejecting a caller-supplied fixture-root symlink.
  const root = fs.realpathSync(requestedRoot);
  const inventory = walkFixture(root);
  const expectedFiles = ['manifest.json', ...DOCQA_FIXTURE_DOCUMENTS.map((item) => item.relativeStoragePath)].sort();
  if (!isDeepStrictEqual(inventory.files.sort(), expectedFiles)) {
    fail('EXTRA_OR_MISSING_FILE', '夹具目录存在额外文件或缺少冻结文件', { actual: inventory.files, expected: expectedFiles });
  }
  if (!isDeepStrictEqual(inventory.directories.sort(), ['v1', 'v2'])) {
    fail('EXTRA_OR_MISSING_DIRECTORY', '夹具目录层级不是冻结的 V1/V2 结构', { actual: inventory.directories });
  }

  const manifestPath = path.join(root, 'manifest.json');
  assertReadOnly(manifestPath, 'manifest.json');
  let manifest;
  try {
    manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  } catch (error) {
    fail('INVALID_MANIFEST_JSON', '夹具清单无法解析', { cause: error.message });
  }
  exactKeys(manifest, ['files', 'kind', 'schemaVersion'], '夹具清单');
  if (manifest.kind !== DOCQA_FIXTURE_KIND || manifest.schemaVersion !== 1 || !Array.isArray(manifest.files)) {
    fail('INVALID_MANIFEST', '夹具清单版本无效');
  }
  for (const item of manifest.files) {
    exactKeys(item, ['relativePath', 'sha256', 'size'], '夹具文件条目');
    if (!safeRelative(item.relativePath)) fail('PATH_TRAVERSAL', '夹具清单含路径穿越或非规范路径', { relativePath: item.relativePath });
  }
  const expectedPaths = DOCQA_FIXTURE_DOCUMENTS.map((document) => document.relativeStoragePath);
  if (!isDeepStrictEqual(manifest.files.map((entry) => entry.relativePath), expectedPaths)) {
    fail('MANIFEST_PATH_DRIFT', '夹具清单文件顺序或路径与冻结版本不一致');
  }

  const raws = DOCQA_FIXTURE_DOCUMENTS.map((document, index) => {
    const absolute = path.join(root, document.relativeStoragePath);
    if (fs.realpathSync(absolute) !== absolute) fail('SYMLINK_FORBIDDEN', '夹具文件实际路径不是自身', { relative: document.relativeStoragePath });
    assertReadOnly(absolute, document.relativeStoragePath);
    const raw = fs.readFileSync(absolute);
    const entry = manifest.files[index];
    if (raw.length !== entry.size || sha256(raw) !== entry.sha256) fail('FILE_HASH_DRIFT', '夹具文件大小或指纹漂移', { relative: document.relativeStoragePath });
    return raw;
  });
  if (sha256(raws[0]) === sha256(raws[1])) fail('SAME_HASH_FORBIDDEN', 'V1 与 V2 不得拥有相同内容指纹');
  DOCQA_FIXTURE_DOCUMENTS.forEach((document, index) => assertSynthetic(document, raws[index]));
  if (!isDeepStrictEqual(manifest, expectedManifest())) fail('MANIFEST_DRIFT', '夹具清单与冻结内容不一致');
  if (path.basename(DOCQA_FIXTURE_DOCUMENTS[0].relativeStoragePath) !== path.basename(DOCQA_FIXTURE_DOCUMENTS[1].relativeStoragePath)) {
    fail('IMPORT_NAME_MISMATCH', 'V1 与 V2 前台导入文件名必须完全相同');
  }

  if (contractPathValue) {
    const contractPath = path.resolve(contractPathValue);
    if (!fs.existsSync(contractPath) || fs.lstatSync(contractPath).isSymbolicLink()) fail('INVALID_CONTRACT', '夹具验收合同不存在或是软链接');
    const contract = JSON.parse(fs.readFileSync(contractPath, 'utf8'));
    if (!isDeepStrictEqual(contract, expectedContract())) fail('CONTRACT_DRIFT', '夹具验收合同与冻结内容不一致');
  }
  return {
    status: 'PASS',
    fixtureId: DOCQA_FIXTURE_ID,
    root,
    manifestPath,
    manifestSha256: sha256(fs.readFileSync(manifestPath)),
    importPath: DOCQA_IMPORT_PATH,
    familySemanticKey: DOCQA_FAMILY_SEMANTIC_KEY,
    documents: expectedContract().documents,
    containsRealUserData: false,
    externalModelUsed: false,
  };
}

export function generateDocqaFixturePackage(rootValue, contractPathValue) {
  const root = path.resolve(rootValue);
  if (fs.existsSync(root) && fs.readdirSync(root).length > 0) fail('NONEMPTY_TARGET', '生成目标必须不存在或为空');
  fs.mkdirSync(root, { recursive: true });
  for (const document of DOCQA_FIXTURE_DOCUMENTS) {
    const absolute = path.join(root, document.relativeStoragePath);
    fs.mkdirSync(path.dirname(absolute), { recursive: true });
    fs.writeFileSync(absolute, document.content, { encoding: 'utf8', mode: 0o444, flag: 'wx' });
  }
  const manifestPath = path.join(root, 'manifest.json');
  fs.writeFileSync(manifestPath, canonicalJson(expectedManifest()), { encoding: 'utf8', mode: 0o444, flag: 'wx' });
  if (contractPathValue) {
    const contractPath = path.resolve(contractPathValue);
    fs.mkdirSync(path.dirname(contractPath), { recursive: true });
    fs.writeFileSync(contractPath, canonicalJson(expectedContract()), { encoding: 'utf8', mode: 0o444, flag: 'wx' });
  }
  return validateDocqaFixturePackage(root, contractPathValue);
}

const mainPath = process.argv[1] ? path.resolve(process.argv[1]) : '';
if (mainPath === fileURLToPath(import.meta.url)) {
  const [mode, fixtureRoot, contractPath] = process.argv.slice(2);
  if (!['--generate', '--validate'].includes(mode) || !fixtureRoot) {
    console.error('用法: node cycle004_run004_docqa_fixture.mjs --generate|--validate <fixture-root> [contract-path]');
    process.exitCode = 2;
  } else {
    try {
      const result = mode === '--generate'
        ? generateDocqaFixturePackage(fixtureRoot, contractPath)
        : validateDocqaFixturePackage(fixtureRoot, contractPath);
      console.log(JSON.stringify(result, null, 2));
    } catch (error) {
      console.error(JSON.stringify({ status: 'FAIL', code: error.code ?? 'UNEXPECTED', message: error.message }));
      process.exitCode = 1;
    }
  }
}
