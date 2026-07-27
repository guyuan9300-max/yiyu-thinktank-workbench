import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

import { assertAuthorizedContentBytes } from '../shared/documentAuthorityReceipt.js';
import type {
  AuthorizedContentEnvelope,
  ExactFileOpenReceipt,
  ExactFileOpenRequest,
} from '../shared/types.js';

type SystemOpenPath = (targetPath: string) => Promise<string>;

type ExactFileOpenOptions = {
  immutableCacheRoot?: string;
  /** 只读快照最多保留多久；外部程序需要短暂读取窗口，但不能无限期留下撤权后的旧副本。 */
  immutableSnapshotTtlMs?: number;
  /** 快照完成后、交给外部程序前的第二次服务器权威裁决。 */
  revalidateBeforeOpen?: () => Promise<void>;
};

export const AUTHORITY_OPEN_SNAPSHOT_TTL_MS = 60 * 60 * 1000;

/**
 * 清理已经超过读取窗口的权威打开快照。
 *
 * 只处理本模块按内容指纹创建的直属目录，既不跟随符号链接，也不扩大到缓存根以外。
 * 清理失败只会留下可审计的缓存，不得因此放宽后续 DQA 裁决。
 */
export async function cleanupExpiredAuthorityOpenSnapshots(
  cacheRoot: string,
  options: { ttlMs?: number; nowMs?: number } = {},
): Promise<number> {
  const ttlMs = Number.isFinite(options.ttlMs)
    ? Math.max(0, Number(options.ttlMs))
    : AUTHORITY_OPEN_SNAPSHOT_TTL_MS;
  const nowMs = Number.isFinite(options.nowMs) ? Number(options.nowMs) : Date.now();
  const entries = await fs.promises.readdir(cacheRoot, { withFileTypes: true }).catch(() => []);
  let removed = 0;
  for (const entry of entries) {
    if (!entry.isDirectory() || !/^[a-f0-9]{16}-/.test(entry.name)) continue;
    const candidate = path.join(cacheRoot, entry.name);
    const stat = await fs.promises.lstat(candidate).catch(() => null);
    if (!stat || !stat.isDirectory() || stat.isSymbolicLink()) continue;
    if (nowMs - stat.mtimeMs < ttlMs) continue;
    await fs.promises.rm(candidate, { recursive: true, force: true }).catch(() => undefined);
    if (!await fs.promises.lstat(candidate).catch(() => null)) removed += 1;
  }
  return removed;
}

async function cleanupSnapshotDirectory(snapshotDirectory: string): Promise<void> {
  if (!snapshotDirectory) return;
  await fs.promises.rm(snapshotDirectory, { recursive: true, force: true }).catch(() => undefined);
}

function isSameOrInside(candidatePath: string, rootPath: string): boolean {
  const relative = path.relative(rootPath, candidatePath);
  return relative === '' || (!relative.startsWith('..') && !path.isAbsolute(relative));
}

/**
 * 统一的“非资料文件”路径门。
 *
 * 任何通用 IPC（打开、读取、监听、Finder 定位、另存为）都必须先调用它；
 * 返回 null 表示路径位于数据中心受管根或权威快照根，只能改走稳定编号 + DQA。
 */
export async function resolveGenericUserFilePath(
  rawTargetPath: string,
  blockedRoots: string[],
): Promise<string | null> {
  const value = String(rawTargetPath || '').trim();
  if (!value) return null;
  const requestedPath = path.resolve(value);
  const canonicalPath = await fs.promises.realpath(requestedPath).catch(() => requestedPath);
  const roots = await Promise.all(blockedRoots.map(async (rawRoot) => {
    const root = path.resolve(rawRoot);
    const canonicalRoot = await fs.promises.realpath(root).catch(() => root);
    return { root, canonicalRoot };
  }));
  const blocked = roots.some(({ root, canonicalRoot }) => (
    isSameOrInside(requestedPath, root)
    || isSameOrInside(canonicalPath, canonicalRoot)
  ));
  return blocked ? null : canonicalPath;
}

/**
 * 通用“打开本地文件”只服务于用户自行选择或生成的非资料文件。
 * 数据中心受管目录和权威快照目录必须走稳定编号 + DQA 入口，不能在撤权后拿旧路径重放。
 */
export async function openGenericUserFile(
  rawTargetPath: string,
  systemOpenPath: SystemOpenPath,
  blockedRoots: string[],
): Promise<boolean> {
  const requestedPath = await resolveGenericUserFilePath(rawTargetPath, blockedRoots);
  if (!requestedPath) return false;
  const receipt = await openExactFileWithReceipt(
    { targetPath: requestedPath, requireExpectedContentSha256: false },
    systemOpenPath,
  );
  return receipt.opened;
}

async function materializeImmutableSnapshot(
  bytes: Buffer,
  expectedContentSha256: string,
  originalPath: string,
  cacheRoot: string,
): Promise<string> {
  await fs.promises.mkdir(cacheRoot, { recursive: true, mode: 0o700 });
  const privateDirectory = await fs.promises.mkdtemp(
    path.join(cacheRoot, `${expectedContentSha256.slice(0, 16)}-`),
  );
  try {
    await fs.promises.chmod(privateDirectory, 0o700);
    const extension = path.extname(originalPath).slice(0, 32);
    const snapshotPath = path.join(privateDirectory, `${expectedContentSha256}${extension}`);
    const handle = await fs.promises.open(snapshotPath, 'wx', 0o400);
    try {
      await handle.writeFile(bytes);
      await handle.sync();
    } finally {
      await handle.close();
    }
    const snapshotBytes = await fs.promises.readFile(snapshotPath);
    const snapshotHash = crypto.createHash('sha256').update(snapshotBytes).digest('hex');
    if (snapshotHash !== expectedContentSha256) {
      throw new Error('immutable_snapshot_hash_mismatch');
    }
    await fs.promises.chmod(snapshotPath, 0o400);
    return fs.promises.realpath(snapshotPath);
  } catch (error) {
    await cleanupSnapshotDirectory(privateDirectory);
    throw error;
  }
}

function decodeStrictBase64(body: string): Buffer {
  if (body.length % 4 !== 0
    || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(body)) {
    throw new Error('authorized_content_base64_invalid');
  }
  const bytes = Buffer.from(body, 'base64');
  if (bytes.toString('base64') !== body) {
    throw new Error('authorized_content_base64_non_canonical');
  }
  return bytes;
}

/**
 * 解码并重算服务端原子内容信封。不能只相信信封内自报的长度和指纹。
 */
export function decodeAndVerifyAuthorizedContent(envelope: AuthorizedContentEnvelope): Buffer {
  const bytes = envelope.content.encoding === 'base64'
    ? decodeStrictBase64(envelope.content.body)
    : Buffer.from(envelope.content.body, 'utf8');
  const actualSha256 = crypto.createHash('sha256').update(bytes).digest('hex');
  assertAuthorizedContentBytes(envelope, bytes, actualSha256);
  return bytes;
}

/**
 * 把一次原子授权读取返回的原件字节落成主进程私有、只读快照后交给系统打开。
 * 不读取服务器路径，也不进行第二次“读取前后回执相同”的伪原子检查。
 */
export async function openAuthorizedContentSnapshot(
  envelope: AuthorizedContentEnvelope,
  systemOpenPath: SystemOpenPath,
  options: Pick<ExactFileOpenOptions, 'immutableCacheRoot' | 'immutableSnapshotTtlMs'> = {},
): Promise<ExactFileOpenReceipt> {
  const authority = envelope.receipt;
  const correlation = {
    authorityReceiptId: authority.receiptId,
    authorityGeneratedAt: authority.generatedAt,
    purpose: authority.purpose,
    clientId: authority.clientId,
    documentId: authority.documentId,
    answerMessageId: authority.answerMessageId,
    citationId: authority.citationId,
    evidenceId: authority.evidenceId,
    knowledgeDocumentId: authority.knowledgeDocumentId,
    v2DocumentId: authority.v2DocumentId,
    versionNumber: authority.versionNumber,
    expectedContentSha256: authority.representationSha256,
  };
  const rejected = (errorCode: NonNullable<ExactFileOpenReceipt['errorCode']>, errorMessage: string): ExactFileOpenReceipt => ({
    contract: 'exact-file-open-receipt-v1',
    opened: false,
    requestedPath: '',
    openedPath: '',
    contentSha256: '',
    sizeBytes: 0,
    modifiedAtMs: 0,
    integrityStable: false,
    ...correlation,
    errorCode,
    errorMessage,
  });

  const isOriginalOpen = authority.purpose === 'original_open'
    && authority.representation === 'original_bytes'
    && envelope.content.representation === 'original_bytes'
    && envelope.content.encoding === 'base64';
  const isCitationView = authority.purpose === 'citation'
    && authority.representation === 'evidence_chunk'
    && envelope.content.representation === 'evidence_chunk'
    && envelope.content.encoding === 'utf8';
  if (!isOriginalOpen && !isCitationView) {
    return rejected('open_failed', '授权内容的用途与只读查看方式不匹配');
  }

  let bytes: Buffer;
  try {
    bytes = decodeAndVerifyAuthorizedContent(envelope);
  } catch {
    return rejected('content_hash_mismatch', '授权内容的实际字节与服务器权威回执不一致');
  }

  const immutableCacheRoot = options.immutableCacheRoot || path.join(os.tmpdir(), 'yiyu-authority-open-cache');
  await cleanupExpiredAuthorityOpenSnapshots(immutableCacheRoot, {
    ttlMs: options.immutableSnapshotTtlMs,
  });
  let snapshotPath = '';
  try {
    snapshotPath = await materializeImmutableSnapshot(
      bytes,
      authority.representationSha256,
      isCitationView ? `${envelope.content.title || '引用证据'}.txt` : envelope.content.fileName,
      immutableCacheRoot,
    );
    const message = await systemOpenPath(snapshotPath);
    if (message !== '') {
      await cleanupSnapshotDirectory(path.dirname(snapshotPath));
      return rejected('open_failed', message || '系统未能打开原文');
    }
    const snapshotBytes = await fs.promises.readFile(snapshotPath);
    const snapshotSha256 = crypto.createHash('sha256').update(snapshotBytes).digest('hex');
    const stat = await fs.promises.stat(snapshotPath);
    const integrityStable = stat.isFile()
      && stat.size === bytes.length
      && snapshotSha256 === authority.representationSha256;
    if (!integrityStable) {
      await cleanupSnapshotDirectory(path.dirname(snapshotPath));
      return rejected('changed_during_open', '原文只读快照在打开过程中发生变化');
    }
    return {
      contract: 'exact-file-open-receipt-v1',
      opened: true,
      requestedPath: '',
      openedPath: '',
      contentSha256: snapshotSha256,
      sizeBytes: stat.size,
      modifiedAtMs: stat.mtimeMs,
      integrityStable: true,
      ...correlation,
    };
  } catch {
    if (snapshotPath) await cleanupSnapshotDirectory(path.dirname(snapshotPath));
    return rejected('open_failed', '无法生成或打开经过校验的只读原文快照');
  }
}


/** 明确的原件打开别名；调用方不得把 citation 偷换成 original_open。 */
export async function openAuthorizedOriginalContent(
  envelope: AuthorizedContentEnvelope,
  systemOpenPath: SystemOpenPath,
  options: Pick<ExactFileOpenOptions, 'immutableCacheRoot' | 'immutableSnapshotTtlMs'> = {},
): Promise<ExactFileOpenReceipt> {
  if (envelope.receipt.purpose !== 'original_open') {
    throw new Error('openAuthorizedOriginalContent 只接受 original_open');
  }
  return openAuthorizedContentSnapshot(envelope, systemOpenPath, options);
}

/**
 * 打开资料原件的主进程终审门。
 *
 * 路径只是位置，不是身份。资料入口必须携带服务器在同一权威快照中签发的内容指纹；
 * 本函数在系统打开动作前后同时核对真实路径、inode、时间、大小和内容指纹。这样同名
 * 新版本占用旧路径时，旧回答也不会把新版本误认为原引用。
 */
export async function openExactFileWithReceipt(
  rawRequest: ExactFileOpenRequest,
  systemOpenPath: SystemOpenPath,
  options: ExactFileOpenOptions = {},
): Promise<ExactFileOpenReceipt> {
  const request = rawRequest && typeof rawRequest === 'object'
    ? rawRequest
    : ({ targetPath: '' } satisfies ExactFileOpenRequest);
  const requestedPath = String(request.targetPath || '').trim();
  const resolvedPath = requestedPath ? path.resolve(requestedPath) : '';
  let openedPath = resolvedPath;
  const expectedContentSha256 = String(request.expectedContentSha256 || '').trim().toLowerCase();
  const correlation = {
    authorityReceiptId: request.authorityReceiptId ?? null,
    authorityGeneratedAt: request.authorityGeneratedAt ?? null,
    purpose: request.purpose ?? null,
    clientId: request.clientId ?? null,
    documentId: request.documentId ?? null,
    answerMessageId: request.answerMessageId ?? null,
    citationId: request.citationId ?? null,
    evidenceId: request.evidenceId ?? null,
    versionNumber: request.versionNumber ?? null,
    expectedContentSha256: expectedContentSha256 || null,
  };
  const rejected = (
    errorCode: NonNullable<ExactFileOpenReceipt['errorCode']>,
    errorMessage: string,
  ): ExactFileOpenReceipt => ({
    contract: 'exact-file-open-receipt-v1',
    opened: false,
    requestedPath,
    openedPath,
    contentSha256: '',
    sizeBytes: 0,
    modifiedAtMs: 0,
    integrityStable: false,
    ...correlation,
    errorCode,
    errorMessage,
  });

  if (!resolvedPath) return rejected('missing_path', '原文路径为空');
  if (request.requireExpectedContentSha256 !== false && !/^[a-f0-9]{64}$/.test(expectedContentSha256)) {
    return rejected('expected_hash_required', '缺少服务器确认的原文内容指纹，已阻止按路径猜测版本');
  }
  let before: fs.Stats;
  try {
    const requestedEntry = await fs.promises.lstat(resolvedPath);
    if (requestedEntry.isSymbolicLink()) return rejected('symlink_rejected', '原文路径是符号链接，无法证明精确版本');
    openedPath = await fs.promises.realpath(resolvedPath);
    before = await fs.promises.lstat(openedPath);
  } catch {
    return rejected('missing_path', '原文路径不存在');
  }
  if (!before.isFile()) return rejected('not_regular_file', '原文路径不是普通文件');

  const canonicalBefore = openedPath;
  const sourceBytes = await fs.promises.readFile(openedPath);
  const contentSha256 = crypto.createHash('sha256').update(sourceBytes).digest('hex');
  if (expectedContentSha256 && contentSha256 !== expectedContentSha256) {
    return {
      ...rejected('content_hash_mismatch', '当前路径内容与引用版本不一致，已阻止打开其他版本'),
      contentSha256,
      sizeBytes: before.size,
      modifiedAtMs: before.mtimeMs,
    };
  }

  // 带服务器内容指纹的资料不能直接把可变源路径交给外部程序。先把已验证字节写入
  // 私有、只读、按内容指纹命名的快照，再打开快照；即使源路径随后从 V1 换成 V2，
  // 外部程序看到的仍然是刚才完成校验的 V1 字节。
  let immutableSnapshotDirectory = '';
  if (expectedContentSha256) {
    try {
      const immutableCacheRoot = options.immutableCacheRoot || path.join(os.tmpdir(), 'yiyu-authority-open-cache');
      await cleanupExpiredAuthorityOpenSnapshots(immutableCacheRoot, {
        ttlMs: options.immutableSnapshotTtlMs,
      });
      openedPath = await materializeImmutableSnapshot(
        sourceBytes,
        expectedContentSha256,
        canonicalBefore,
        immutableCacheRoot,
      );
      immutableSnapshotDirectory = path.dirname(openedPath);
    } catch {
      return {
        ...rejected('open_failed', '无法生成经过校验的只读原文快照'),
        contentSha256,
        sizeBytes: before.size,
        modifiedAtMs: before.mtimeMs,
      };
    }
  }

  // 第一张回执之后仍可能发生并发撤权。快照只是冻结字节，不代表此刻仍有读取权，
  // 因而必须在 shell.openPath 前重新裁决；失败时快照不能留给后续旁路使用。
  if (expectedContentSha256 && options.revalidateBeforeOpen) {
    try {
      await options.revalidateBeforeOpen();
    } catch (error) {
      await cleanupSnapshotDirectory(immutableSnapshotDirectory);
      return {
        ...rejected(
          'authority_changed_before_open',
          error instanceof Error && error.message
            ? error.message
            : '资料授权在打开前发生变化，已阻止使用旧快照',
        ),
        contentSha256,
        sizeBytes: before.size,
        modifiedAtMs: before.mtimeMs,
      };
    }
  }

  const message = await systemOpenPath(openedPath);
  if (message !== '') {
    await cleanupSnapshotDirectory(immutableSnapshotDirectory);
    return {
      ...rejected('open_failed', message || '系统未能打开原文'),
      contentSha256,
      sizeBytes: before.size,
      modifiedAtMs: before.mtimeMs,
    };
  }

  let after: fs.Stats;
  let afterContentSha256 = '';
  let canonicalAfter = '';
  try {
    after = await fs.promises.stat(openedPath);
    canonicalAfter = await fs.promises.realpath(openedPath);
    afterContentSha256 = crypto.createHash('sha256')
      .update(await fs.promises.readFile(openedPath))
      .digest('hex');
  } catch {
    await cleanupSnapshotDirectory(immutableSnapshotDirectory);
    return {
      ...rejected('changed_during_open', '原文在打开过程中消失或发生变化'),
      contentSha256,
      sizeBytes: before.size,
      modifiedAtMs: before.mtimeMs,
    };
  }
  const integrityStable = expectedContentSha256
    ? after.isFile()
      && after.size === sourceBytes.length
      && afterContentSha256 === expectedContentSha256
      && canonicalAfter === openedPath
    : before.dev === after.dev
      && before.ino === after.ino
      && before.size === after.size
      && before.mtimeMs === after.mtimeMs
      && contentSha256 === afterContentSha256
      && canonicalAfter === canonicalBefore;
  if (!integrityStable) {
    await cleanupSnapshotDirectory(immutableSnapshotDirectory);
  }
  return {
    contract: 'exact-file-open-receipt-v1',
    opened: integrityStable,
    requestedPath,
    openedPath,
    contentSha256,
    sizeBytes: before.size,
    modifiedAtMs: before.mtimeMs,
    integrityStable,
    ...correlation,
    ...(integrityStable
      ? {}
      : { errorCode: 'changed_during_open' as const, errorMessage: '原文在打开过程中发生变化' }),
  };
}
