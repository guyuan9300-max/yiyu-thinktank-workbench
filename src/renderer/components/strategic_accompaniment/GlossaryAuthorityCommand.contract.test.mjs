import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const apiSource = readFileSync(new URL('../../lib/api.ts', import.meta.url), 'utf8');
const reviewSource = readFileSync(new URL('./GlossaryAttributeReviewSection.tsx', import.meta.url), 'utf8');

function sourceBetween(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  const end = source.indexOf(endMarker, start + startMarker.length);
  assert.notEqual(start, -1, `${startMarker} must exist`);
  assert.notEqual(end, -1, `${endMarker} must follow ${startMarker}`);
  return source.slice(start, end);
}

test('术语采纳读取当前稳定版本并交给服务端做过期窗口判定', () => {
  const markBlock = sourceBetween(reviewSource, 'const mark = async (', 'const batchVerifyCategory');

  assert.match(markBlock, /const current = attrs\.find\(\(item\) => item\.id === attrId\)/);
  assert.match(markBlock, /if \(!current\) return false/);
  assert.match(markBlock, /revision: current\.revision/);
  assert.ok(
    markBlock.indexOf('const current = attrs.find') < markBlock.indexOf('await verifyGlossaryAttribute'),
    '必须先读取当前行版本，再发起采纳命令',
  );
});

test('术语采纳请求不再发送前端自报执行者身份', () => {
  const verifyBlock = sourceBetween(
    apiSource,
    'export async function verifyGlossaryAttribute(',
    '// 统一待办',
  );

  assert.match(verifyBlock, /if \(payload\.revision !== undefined\) body\.revision = payload\.revision/);
  assert.doesNotMatch(verifyBlock, /body\.verifiedBy|verifiedBy:\s*payload\.verifiedBy/);
  assert.match(verifyBlock, /body: JSON\.stringify\(body\)/);
});
