import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  resolveInputPath,
  validateSnapshotId,
} from './cycle004_current_denominator_freeze.mjs';

test('中文目录按真实文件系统路径解析，不保留 URL 百分号编码', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), '益语-分母冻结-'));
  try {
    const resolved = resolveInputPath(root);
    assert.equal(fs.realpathSync(resolved), fs.realpathSync(root));
    assert.equal(resolved.includes('%E7'), false);
    assert.equal(resolved.includes('益语'), true);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('快照编号只允许稳定的可审计字符', () => {
  assert.equal(
    validateSnapshotId('cycle004-current-denominator-20260723T2315+0800'),
    'cycle004-current-denominator-20260723T2315+0800',
  );
  assert.throws(() => validateSnapshotId('含空格 snapshot'), /unsupported/);
  assert.throws(() => validateSnapshotId(''), /unsupported/);
});
