import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const app = fs.readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('本机草稿也会加载资讯与成长等延迟设置模块', () => {
  const effectStart = app.indexOf("if (activeTab !== 'settings') return;");
  assert.ok(effectStart >= 0);
  const effectEnd = app.indexOf('}, [activeTab, settingsSection, hasAuthenticatedSession]);', effectStart);
  assert.ok(effectEnd > effectStart);
  const effect = app.slice(effectStart, effectEnd);
  assert.match(effect, /loadSettingsSectionBlock\(settingsSection\)/);
  assert.doesNotMatch(effect, /!hasAuthenticatedSession/);
});

test('设置读取失败从无限 loading 转为明确错误与同入口重试', () => {
  assert.match(app, /const \[settingsSectionLoadErrors, setSettingsSectionLoadErrors\]/);
  assert.match(app, /\[section\]: error instanceof Error \? error\.message : '系统设置加载失败'/);
  assert.match(app, /该模块设置暂时无法加载/);
  assert.match(app, /loadSettingsSectionBlock\(settingsSection, true\)/);
  assert.match(app, />\s*重新加载\s*</);
});
