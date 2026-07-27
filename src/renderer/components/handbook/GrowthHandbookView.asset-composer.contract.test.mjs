import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(new URL('./GrowthHandbookView.tsx', import.meta.url), 'utf8');

test('从经验资产新增沉淀时先关闭抽屉，避免遮罩拦截表单', () => {
  const drawerStart = source.indexOf('<GrowthAssetLibraryDrawer');
  const drawerEnd = source.indexOf('/>', drawerStart);
  assert.ok(drawerStart >= 0 && drawerEnd > drawerStart);
  const wiring = source.slice(drawerStart, drawerEnd);

  assert.match(wiring, /onOpenComposer=\{\(\) => \{/);
  assert.match(wiring, /setIsAssetDrawerOpen\(false\)/);
  assert.match(wiring, /openBlankComposer\(\)/);
  assert.ok(
    wiring.indexOf('setIsAssetDrawerOpen(false)') < wiring.indexOf('openBlankComposer()'),
    '必须先关闭高层抽屉，再打开表单',
  );
});
