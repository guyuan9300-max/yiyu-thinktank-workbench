import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const source = fs.readFileSync(path.join(here, 'App.tsx'), 'utf8');

test('设置总览以活动组织工作空间的云地址为权威投影，不再误报未配置', () => {
  const start = source.indexOf('const renderOverviewSection = () =>');
  const end = source.indexOf('const renderTaskSettingsSection', start);
  const overview = source.slice(start, end);
  assert.match(overview, /activeWorkspace\?\.cloudApiUrl\?\.trim\(\) \|\| draft\.cloudApiUrl\.trim\(\)/);
  assert.match(overview, /const cloudConfigured = Boolean\(effectiveCloudApiUrl\)/);
  assert.match(overview, /cloudApiHostValue\(effectiveCloudApiUrl\)/);
  assert.match(
    overview,
    /const cloudApiUrlInputValue = canManageSensitiveSettings \? draft\.cloudApiUrl : effectiveCloudApiUrl/,
  );
  assert.match(overview, /value=\{cloudApiUrlInputValue\}/);
});
