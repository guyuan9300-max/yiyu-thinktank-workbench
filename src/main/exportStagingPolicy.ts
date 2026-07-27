import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const EXPORT_STAGING_TTL_MS = 60 * 60 * 1000;

export function exportStagingRoot(): string {
  return path.join(os.tmpdir(), 'yiyu_exports');
}

function isDirectExportDirectoryName(value: string): boolean {
  return /^elx_[A-Za-z0-9_-]{8,200}$/.test(value);
}

async function ownedExportDirectory(
  rawSourcePath: string,
  rootPath = exportStagingRoot(),
): Promise<string | null> {
  const sourcePath = path.resolve(String(rawSourcePath || '').trim());
  const root = path.resolve(rootPath);
  const parent = path.dirname(sourcePath);
  if (path.dirname(parent) !== root || !isDirectExportDirectoryName(path.basename(parent))) {
    return null;
  }
  const [sourceStat, parentStat] = await Promise.all([
    fs.promises.lstat(sourcePath).catch(() => null),
    fs.promises.lstat(parent).catch(() => null),
  ]);
  if (
    !sourceStat?.isFile()
    || sourceStat.isSymbolicLink()
    || !parentStat?.isDirectory()
    || parentStat.isSymbolicLink()
  ) {
    return null;
  }
  const canonicalRoot = await fs.promises.realpath(root).catch(() => root);
  const canonicalParent = await fs.promises.realpath(parent).catch(() => parent);
  if (path.dirname(canonicalParent) !== canonicalRoot) return null;
  return parent;
}

/**
 * Remove only a one-shot export staging directory created by the backend.
 *
 * Durable report artifacts stay in the backend data directory. This helper
 * owns only the temporary copy passed to the native save dialog.
 */
export async function cleanupOwnedExportStagingSource(
  rawSourcePath: string,
  rootPath = exportStagingRoot(),
): Promise<boolean> {
  const directory = await ownedExportDirectory(rawSourcePath, rootPath);
  if (!directory) return false;
  await fs.promises.rm(directory, { recursive: true, force: true });
  return !(await fs.promises.lstat(directory).catch(() => null));
}

export async function cleanupExpiredExportStaging(
  rootPath = exportStagingRoot(),
  options: { ttlMs?: number; nowMs?: number } = {},
): Promise<number> {
  const ttlMs = Number.isFinite(options.ttlMs)
    ? Math.max(0, Number(options.ttlMs))
    : EXPORT_STAGING_TTL_MS;
  const nowMs = Number.isFinite(options.nowMs) ? Number(options.nowMs) : Date.now();
  const root = path.resolve(rootPath);
  const entries = await fs.promises.readdir(root, { withFileTypes: true }).catch(() => []);
  let removed = 0;
  for (const entry of entries) {
    if (!entry.isDirectory() || !isDirectExportDirectoryName(entry.name)) continue;
    const candidate = path.join(root, entry.name);
    const stat = await fs.promises.lstat(candidate).catch(() => null);
    if (!stat?.isDirectory() || stat.isSymbolicLink() || nowMs - stat.mtimeMs < ttlMs) continue;
    await fs.promises.rm(candidate, { recursive: true, force: true }).catch(() => undefined);
    if (!(await fs.promises.lstat(candidate).catch(() => null))) removed += 1;
  }
  return removed;
}
