import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('./main.ts', import.meta.url), 'utf8');

test('第二实例只能由显式隔离测试开关连同数据目录、端口和密钥命名空间启用', () => {
  const start = source.indexOf('const allowSecondIsolatedInstanceForTests');
  const end = source.indexOf("appendElectronLaunchLog('INFO', `[app] singleInstanceLock=", start);
  assert.notEqual(start, -1);
  assert.notEqual(end, -1);
  const block = source.slice(start, end);

  assert.match(block, /YIYU_ALLOW_SECOND_ISOLATED_INSTANCE_FOR_TESTS === '1'/);
  assert.match(block, /YIYU_WORKBENCH_DATA_DIR/);
  assert.match(block, /YIYU_BACKEND_PORT/);
  assert.match(block, /YIYU_SECRET_STORE_NAMESPACE/);
  assert.match(block, /app\.requestSingleInstanceLock\(\)/);
});
