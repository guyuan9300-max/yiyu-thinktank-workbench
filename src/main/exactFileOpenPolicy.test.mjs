import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  cleanupExpiredAuthorityOpenSnapshots,
  decodeAndVerifyAuthorizedContent,
  openAuthorizedContentSnapshot,
  openExactFileWithReceipt,
  openGenericUserFile,
  resolveGenericUserFilePath,
} from '../../build/main/exactFileOpenPolicy.js';

const sha256 = (value) => createHash('sha256').update(value).digest('hex');

function authorizedEnvelope({ purpose, representation, body, encoding, title = '测试资料' }) {
  const bytes = encoding === 'base64' ? Buffer.from(body, 'base64') : Buffer.from(body, 'utf8');
  const contentHash = sha256(bytes);
  return {
    contract: 'DQA-AUTHORIZED-CONTENT-v1',
    receipt: {
      contract: 'DQA-AUTHORITY-RECEIPT-v1.1', receiptId: 'dqar_test_001', generatedAt: '2026-07-23T08:00:00Z',
      knowledgeCutoff: '2026-07-23T08:00:00Z', purpose, representation, decision: 'allow', reasonCode: 'ACTIVE_QUERYABLE',
      scopeKind: 'local_isolated', organizationId: null, sandboxId: 'sbx_test_001', actorId: 'user_test_001',
      clientId: 'client_test_001', documentId: 'doc_test_001',
      answerMessageId: purpose === 'citation' ? 'msg_test_001' : null,
      citationId: purpose === 'citation' ? 'cit_test_001' : null,
      evidenceId: purpose === 'citation' ? 'chunk_test_001' : null,
      v2DocumentId: 'v2doc_test_001', knowledgeDocumentId: 'kd_test_001', versionFamilyId: 'vf_test_001',
      versionNumber: 1, predecessorDocumentId: null, predecessorSourceId: null, sourceId: 'src_test_001',
      lifecycle: 'ACTIVE', lifecycleVersion: 1, versionState: 'CURRENT', queryable: true,
      sourceContentSha256: contentHash, representationSha256: contentHash,
      sectionCount: representation === 'evidence_chunk' ? 1 : 0,
      chunkCount: representation === 'evidence_chunk' ? 1 : 0,
      activationAttemptId: 'act_test_001', activationGeneration: 1,
      materializationReceiptId: 'mat_test_001', materializationKind: representation,
      semanticReady: representation === 'evidence_chunk', semanticGeneration: representation === 'evidence_chunk' ? 1 : 0,
    },
    content: {
      representation, encoding, mediaType: representation === 'original_bytes' ? 'application/octet-stream' : 'text/plain',
      fileName: representation === 'original_bytes' ? '测试资料.bin' : '测试资料.txt', title, kind: representation,
      revision: '1', byteLength: bytes.length, sha256: contentHash, body,
    },
  };
}

async function fixture(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'yiyu-exact-open-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const filePath = path.join(root, '同名资料.txt');
  await fs.writeFile(filePath, 'V1-旧版本');
  return { root, filePath };
}

test('资料入口缺少服务器内容指纹时失败关闭', async (t) => {
  const { filePath } = await fixture(t);
  let opened = false;
  const receipt = await openExactFileWithReceipt({ targetPath: filePath }, async () => {
    opened = true;
    return '';
  });
  assert.equal(receipt.errorCode, 'expected_hash_required');
  assert.equal(opened, false);
});

test('正确版本携带稳定身份和内容指纹时可以打开', async (t) => {
  const { filePath } = await fixture(t);
  const request = {
    targetPath: filePath,
    expectedContentSha256: sha256('V1-旧版本'),
    clientId: 'client_exact_001',
    documentId: 'doc_v1_001',
    evidenceId: 'chunk_v1_001',
    versionNumber: 1,
  };
  const receipt = await openExactFileWithReceipt(request, async () => '');
  assert.equal(receipt.opened, true);
  assert.equal(receipt.integrityStable, true);
  assert.equal(receipt.documentId, request.documentId);
  assert.equal(receipt.evidenceId, request.evidenceId);
  assert.equal(receipt.contentSha256, request.expectedContentSha256);
  assert.notEqual(receipt.openedPath, filePath);
  assert.equal(await fs.readFile(receipt.openedPath, 'utf8'), 'V1-旧版本');
});

test('同名 V2 占用原路径时旧 V1 引用不得打开', async (t) => {
  const { filePath } = await fixture(t);
  const v1Hash = sha256('V1-旧版本');
  await fs.writeFile(filePath, 'V2-新版本');
  let opened = false;
  const receipt = await openExactFileWithReceipt({
    targetPath: filePath,
    expectedContentSha256: v1Hash,
    documentId: 'doc_v1_001',
    versionNumber: 1,
  }, async () => {
    opened = true;
    return '';
  });
  assert.equal(receipt.errorCode, 'content_hash_mismatch');
  assert.equal(opened, false);
});

test('父目录别名会先规范化到真实内容并打开只读快照', async (t) => {
  const { root, filePath } = await fixture(t);
  const linkRoot = `${root}-link`;
  await fs.symlink(root, linkRoot);
  t.after(() => fs.rm(linkRoot, { force: true }));
  const linkedPath = path.join(linkRoot, path.basename(filePath));
  const receipt = await openExactFileWithReceipt({
    targetPath: linkedPath,
    expectedContentSha256: sha256('V1-旧版本'),
  }, async () => '');
  assert.equal(receipt.opened, true);
  assert.notEqual(receipt.openedPath, await fs.realpath(filePath));
  assert.equal(await fs.readFile(receipt.openedPath, 'utf8'), 'V1-旧版本');
});

test('原件自身是符号链接时失败关闭', async (t) => {
  const { root, filePath } = await fixture(t);
  const linkedFile = path.join(root, '资料别名.txt');
  await fs.symlink(filePath, linkedFile);
  const receipt = await openExactFileWithReceipt({
    targetPath: linkedFile,
    expectedContentSha256: sha256('V1-旧版本'),
  }, async () => '');
  assert.equal(receipt.errorCode, 'symlink_rejected');
});

test('系统打开期间源路径换成 V2，外部程序仍只打开已验证的 V1 快照', async (t) => {
  const { filePath } = await fixture(t);
  let actuallyOpened = '';
  const receipt = await openExactFileWithReceipt({
    targetPath: filePath,
    expectedContentSha256: sha256('V1-旧版本'),
  }, async (openedPath) => {
    await fs.writeFile(filePath, 'V2-并发替换');
    actuallyOpened = await fs.readFile(openedPath, 'utf8');
    return '';
  });
  assert.equal(receipt.opened, true);
  assert.equal(actuallyOpened, 'V1-旧版本');
  assert.equal(await fs.readFile(filePath, 'utf8'), 'V2-并发替换');
});

test('快照生成后并发撤权会在系统打开前失败关闭并清理快照', async (t) => {
  const { root, filePath } = await fixture(t);
  const cacheRoot = path.join(root, 'authority-cache');
  let opened = false;
  let snapshotWasReady = false;
  const receipt = await openExactFileWithReceipt({
    targetPath: filePath,
    expectedContentSha256: sha256('V1-旧版本'),
    clientId: 'client_exact_001',
    documentId: 'doc_v1_001',
    versionNumber: 1,
  }, async () => {
    opened = true;
    return '';
  }, {
    immutableCacheRoot: cacheRoot,
    revalidateBeforeOpen: async () => {
      const directories = await fs.readdir(cacheRoot);
      snapshotWasReady = directories.length === 1;
      throw new Error('资料已经撤销，已阻止打开');
    },
  });
  assert.equal(snapshotWasReady, true);
  assert.equal(opened, false);
  assert.equal(receipt.opened, false);
  assert.equal(receipt.errorCode, 'authority_changed_before_open');
  assert.match(receipt.errorMessage, /已经撤销/);
  assert.deepEqual(await fs.readdir(cacheRoot), []);
});

test('第二次权威裁决通过后才把只读快照交给系统', async (t) => {
  const { root, filePath } = await fixture(t);
  const cacheRoot = path.join(root, 'authority-cache');
  const order = [];
  const receipt = await openExactFileWithReceipt({
    targetPath: filePath,
    expectedContentSha256: sha256('V1-旧版本'),
  }, async (openedPath) => {
    order.push(`open:${await fs.readFile(openedPath, 'utf8')}`);
    return '';
  }, {
    immutableCacheRoot: cacheRoot,
    revalidateBeforeOpen: async () => {
      order.push('revalidate');
    },
  });
  assert.equal(receipt.opened, true);
  assert.deepEqual(order, ['revalidate', 'open:V1-旧版本']);
});

test('系统打开失败时立即清理未交付的只读快照', async (t) => {
  const { root, filePath } = await fixture(t);
  const cacheRoot = path.join(root, 'authority-cache');
  const receipt = await openExactFileWithReceipt({
    targetPath: filePath,
    expectedContentSha256: sha256('V1-旧版本'),
  }, async () => '系统拒绝打开测试文件', {
    immutableCacheRoot: cacheRoot,
    revalidateBeforeOpen: async () => undefined,
  });
  assert.equal(receipt.opened, false);
  assert.equal(receipt.errorCode, 'open_failed');
  assert.deepEqual(await fs.readdir(cacheRoot), []);
});

test('过期清扫只删除本模块创建的旧快照目录', async (t) => {
  const { root } = await fixture(t);
  const cacheRoot = path.join(root, 'authority-cache');
  await fs.mkdir(cacheRoot, { recursive: true });
  const expired = path.join(cacheRoot, '0123456789abcdef-expired');
  const current = path.join(cacheRoot, 'fedcba9876543210-current');
  const unrelated = path.join(cacheRoot, '人工文件夹');
  await Promise.all([
    fs.mkdir(expired),
    fs.mkdir(current),
    fs.mkdir(unrelated),
  ]);
  await fs.utimes(expired, new Date(1_000), new Date(1_000));
  await fs.utimes(current, new Date(9_500), new Date(9_500));

  const removed = await cleanupExpiredAuthorityOpenSnapshots(cacheRoot, {
    ttlMs: 1_000,
    nowMs: 10_000,
  });

  assert.equal(removed, 1);
  assert.equal(await fs.stat(expired).catch(() => null), null);
  assert.equal((await fs.stat(current)).isDirectory(), true);
  assert.equal((await fs.stat(unrelated)).isDirectory(), true);
});

test('成功打开后撤权，遗留快照路径不能经通用入口重放', async (t) => {
  const { root, filePath } = await fixture(t);
  const cacheRoot = path.join(root, 'authority-open-cache');
  const first = await openExactFileWithReceipt({
    targetPath: filePath,
    expectedContentSha256: sha256('V1-旧版本'),
  }, async () => '', {
    immutableCacheRoot: cacheRoot,
    revalidateBeforeOpen: async () => undefined,
  });
  assert.equal(first.opened, true);
  assert.equal((await fs.stat(first.openedPath)).isFile(), true);

  let replayed = 0;
  const openedAfterRevoke = await openGenericUserFile(first.openedPath, async () => {
    replayed += 1;
    return '';
  }, [cacheRoot]);
  assert.equal(openedAfterRevoke, false);
  assert.equal(replayed, 0);

  // 模拟下一次启动：先做过期清扫，再用之前记住的路径尝试重放，仍然不得触发系统打开。
  await cleanupExpiredAuthorityOpenSnapshots(cacheRoot, { ttlMs: 0, nowMs: Date.now() + 1 });
  const openedAfterRestart = await openGenericUserFile(first.openedPath, async () => {
    replayed += 1;
    return '';
  }, [cacheRoot]);
  assert.equal(openedAfterRestart, false);
  assert.equal(replayed, 0);
});

test('数据中心受管资料根不能经通用入口打开', async (t) => {
  const { root } = await fixture(t);
  const managedRoot = path.join(root, 'client_workspace');
  const managedFile = path.join(managedRoot, 'client_001', '资料库', '受管资料.docx');
  await fs.mkdir(path.dirname(managedFile), { recursive: true });
  await fs.writeFile(managedFile, '受管资料');
  let systemOpened = false;
  const opened = await openGenericUserFile(managedFile, async () => {
    systemOpened = true;
    return '';
  }, [managedRoot]);
  assert.equal(opened, false);
  assert.equal(systemOpened, false);
});

test('统一受管根门同时拦截直接路径和父目录符号链接别名', async (t) => {
  const { root } = await fixture(t);
  const managedRoot = path.join(root, 'client_workspace');
  const managedFile = path.join(managedRoot, 'client_001', '资料库', '受管资料.md');
  await fs.mkdir(path.dirname(managedFile), { recursive: true });
  await fs.writeFile(managedFile, '受管资料');
  const aliasRoot = path.join(root, '用户文件别名');
  await fs.symlink(managedRoot, aliasRoot);

  assert.equal(await resolveGenericUserFilePath(managedFile, [managedRoot]), null);
  assert.equal(
    await resolveGenericUserFilePath(path.join(aliasRoot, 'client_001', '资料库', '受管资料.md'), [managedRoot]),
    null,
  );

  const userFile = path.join(root, '用户自选文件.txt');
  await fs.writeFile(userFile, '用户内容');
  assert.equal(await resolveGenericUserFilePath(userFile, [managedRoot]), await fs.realpath(userFile));
});

test('引用用途只打开经过原子授权和真实哈希复算的证据片段', async (t) => {
  const { root } = await fixture(t);
  const envelope = authorizedEnvelope({
    purpose: 'citation', representation: 'evidence_chunk', encoding: 'utf8', body: '这是被引用的精确证据片段。',
  });
  let displayed = '';
  const receipt = await openAuthorizedContentSnapshot(envelope, async (snapshotPath) => {
    displayed = await fs.readFile(snapshotPath, 'utf8');
    assert.equal(path.extname(snapshotPath), '.txt');
    return '';
  }, { immutableCacheRoot: path.join(root, 'authority-content-cache') });
  assert.equal(receipt.opened, true);
  assert.equal(receipt.purpose, 'citation');
  assert.equal(receipt.evidenceId, 'chunk_test_001');
  assert.equal(receipt.knowledgeDocumentId, 'kd_test_001');
  assert.equal(receipt.v2DocumentId, 'v2doc_test_001');
  assert.equal(displayed, '这是被引用的精确证据片段。');
  assert.equal(receipt.requestedPath, '');
  assert.equal(receipt.openedPath, '');
});

test('引用证据正文被篡改但信封指纹未更新时失败关闭且不启动查看器', async (t) => {
  const { root } = await fixture(t);
  const envelope = authorizedEnvelope({
    purpose: 'citation', representation: 'evidence_chunk', encoding: 'utf8', body: '原始证据',
  });
  envelope.content.body = '被篡改证据';
  let opened = false;
  assert.throws(() => decodeAndVerifyAuthorizedContent(envelope), /实际字节|实际指纹/);
  const receipt = await openAuthorizedContentSnapshot(envelope, async () => {
    opened = true;
    return '';
  }, { immutableCacheRoot: path.join(root, 'authority-content-cache') });
  assert.equal(receipt.opened, false);
  assert.equal(receipt.errorCode, 'content_hash_mismatch');
  assert.equal(opened, false);
});

test('引用用途不能偷换为原件字节，原件用途也不能偷换为证据片段', async () => {
  const citationAsBytes = authorizedEnvelope({
    purpose: 'citation', representation: 'original_bytes', encoding: 'base64', body: Buffer.from('x').toString('base64'),
  });
  const originalAsChunk = authorizedEnvelope({
    purpose: 'original_open', representation: 'evidence_chunk', encoding: 'utf8', body: 'x',
  });
  assert.equal((await openAuthorizedContentSnapshot(citationAsBytes, async () => '')).opened, false);
  assert.equal((await openAuthorizedContentSnapshot(originalAsChunk, async () => '')).opened, false);
});
