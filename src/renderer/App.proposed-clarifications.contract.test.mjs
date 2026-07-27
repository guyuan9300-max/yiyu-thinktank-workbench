import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');
const block = source.split('function ProposedClarificationsList', 2)[1]
  .split('// R4 P0-5', 1)[0];

test('状态读取失败保留待澄清项并提供重新核验', () => {
  assert.match(block, /statusErrors/);
  assert.match(block, /状态核验失败：\{statusError\}/);
  assert.match(block, /onClick=\{\(\) => void checkStatus\(c\.id!\)\}/);
  assert.doesNotMatch(block, /catch \{\s*return id;/);
});

test('确认与不纳入都必须使用服务端核验到的记录版本', () => {
  assert.match(block, /const expectedVersion = recordVersions\[id\] \?\? item\.recordVersion/);
  assert.match(block, /if \(!expectedVersion\)/);
  assert.match(block, /expectedVersion,/);
});

test('多条澄清可并行但同一条在途时不会重复提交', () => {
  assert.match(block, /const \[busyIds, setBusyIds\] = useState<Set<string>>/);
  assert.match(block, /new Set\(current\)\.add\(id\)/);
  assert.match(block, /disabled=\{busy \|\| checking \|\| !hasVersion \|\| Boolean\(statusError\)\}/);
});

test('聊天重载使用持久化投影，投影失败时明确告知而不是伪装为空', () => {
  assert.match(source, /msg\.companyBrainProjectionStatus === 'unavailable'/);
  assert.match(source, /请勿把未显示理解为“没有待澄清问题”/);
  assert.match(source, /items=\{msg\.proposedClarifications \|\| \[\]\}/);
});

test('后端回答发布路径会生成并持久化公司大脑交互快照', () => {
  const backendSource = fs.readFileSync(
    new URL('../../backend/app/main.py', import.meta.url),
    'utf8',
  );
  assert.match(backendSource, /response_meta\["companyBrainUiProjection"\]/);
  assert.match(backendSource, /_build_company_brain_ui_projection\(client_id, prompt\)/);
  assert.match(backendSource, /stored_retrieval_summary\.get\("companyBrainUiProjection"\)/);
});
