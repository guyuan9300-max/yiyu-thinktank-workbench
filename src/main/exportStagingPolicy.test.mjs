import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  cleanupExpiredExportStaging,
  cleanupOwnedExportStagingSource,
} from '../../build/main/exportStagingPolicy.js';

async function fixture(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'yiyu-export-policy-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  return root;
}

test('successful or cancelled save cleans only the exact one-shot export directory', async (t) => {
  const root = await fixture(t);
  const exportDirectory = path.join(root, 'elx_12345678');
  const source = path.join(exportDirectory, '事件线汇报.docx');
  await fs.mkdir(exportDirectory);
  await fs.writeFile(source, 'one-shot');

  assert.equal(await cleanupOwnedExportStagingSource(source, root), true);
  await assert.rejects(fs.stat(exportDirectory));
});

test('cleanup rejects unrelated files, nested paths, symlinks, and malformed identities', async (t) => {
  const root = await fixture(t);
  const outside = path.join(path.dirname(root), 'unrelated-export.docx');
  const malformed = path.join(root, 'manual-folder');
  const nested = path.join(root, 'elx_abcdefgh', 'nested');
  await fs.writeFile(outside, 'outside');
  await fs.mkdir(malformed);
  await fs.writeFile(path.join(malformed, 'file.docx'), 'manual');
  await fs.mkdir(nested, { recursive: true });
  await fs.writeFile(path.join(nested, 'file.docx'), 'nested');
  const symlink = path.join(root, 'elx_symlink1');
  await fs.symlink(malformed, symlink);
  t.after(() => fs.rm(outside, { force: true }));

  assert.equal(await cleanupOwnedExportStagingSource(outside, root), false);
  assert.equal(await cleanupOwnedExportStagingSource(path.join(malformed, 'file.docx'), root), false);
  assert.equal(await cleanupOwnedExportStagingSource(path.join(nested, 'file.docx'), root), false);
  assert.equal(await cleanupOwnedExportStagingSource(path.join(symlink, 'file.docx'), root), false);
  assert.equal(await fs.readFile(outside, 'utf8'), 'outside');
  assert.equal(await fs.readFile(path.join(malformed, 'file.docx'), 'utf8'), 'manual');
});

test('expiry sweep removes only old owned directories', async (t) => {
  const root = await fixture(t);
  const oldOwned = path.join(root, 'elx_oldowned');
  const freshOwned = path.join(root, 'elx_freshone');
  const unrelated = path.join(root, '人工保留');
  await fs.mkdir(oldOwned);
  await fs.mkdir(freshOwned);
  await fs.mkdir(unrelated);
  await fs.writeFile(path.join(oldOwned, 'old.docx'), 'old');
  const nowMs = Date.now();
  await fs.utimes(oldOwned, new Date(nowMs - 10_000), new Date(nowMs - 10_000));

  assert.equal(
    await cleanupExpiredExportStaging(root, { ttlMs: 5_000, nowMs }),
    1,
  );
  await assert.rejects(fs.stat(oldOwned));
  assert.equal((await fs.stat(freshOwned)).isDirectory(), true);
  assert.equal((await fs.stat(unrelated)).isDirectory(), true);
});
