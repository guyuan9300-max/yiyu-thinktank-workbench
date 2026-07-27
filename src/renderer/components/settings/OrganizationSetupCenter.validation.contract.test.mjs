import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(
  new URL('./OrganizationSetupCenter.tsx', import.meta.url),
  'utf8',
);

test('失焦、组织卡片与整页保存都拒绝空组织名称且不污染父级草稿', () => {
  const guard = /if \(!organizationNameInput\.trim\(\)\) \{\s*showToast\('组织名称不能为空'\);\s*return;\s*\}/g;
  assert.equal(
    [...source.matchAll(guard)].length,
    2,
    '组织卡片保存和整页保存必须各有一条空名称前置拒绝',
  );
  assert.match(
    source,
    /const commitOrganizationNameInput = useCallback\(\(\) => \{\s*if \(!organizationNameInput\.trim\(\)\) \{\s*showToast\('组织名称不能为空'\);\s*return value;/,
  );
});
