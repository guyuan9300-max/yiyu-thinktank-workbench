import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(
  new URL('./ObjectStorageSettingsCard.tsx', import.meta.url),
  'utf8',
);
const appSource = fs.readFileSync(new URL('../../App.tsx', import.meta.url), 'utf8');

test('对象存储密钥只能通过显式确认动作清除，并同时停用配置', () => {
  assert.match(source, /window\.confirm\('确定清除对象存储密钥并停用对象存储吗？/);
  assert.match(
    source,
    /await onSave\(\{\s*\.\.\.draft,\s*credentials: \{\},\s*enabled: false,\s*clearCredentials: true,/,
  );
  assert.match(source, />\s*清除密钥并停用\s*<\/button>/);
});

test('云端与本机工作空间启动时都真实恢复对象存储设置，再标记概览已加载', () => {
  assert.match(
    appSource,
    /const backgroundLoaders[\s\S]*?name: 'object-storage-settings', run: \(\) => loadObjectStorageSettingsBlock\(\{ transition: transitionToken \}\)/,
  );
  assert.match(
    appSource,
    /const localDraftBusinessLoads = await Promise\.allSettled\(\[[\s\S]*?loadObjectStorageSettingsBlock\(\{ transition: transitionToken \}\)/,
  );
});
