import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const panelSource = fs.readFileSync(new URL('./BotMembersPanel.tsx', import.meta.url), 'utf8');
const appSource = fs.readFileSync(new URL('../../App.tsx', import.meta.url), 'utf8');

test('机器人主面板从当前组织底盘取得有效部门与当前创建人身份', () => {
  assert.match(panelSource, /departments=\{departments\}/);
  assert.match(panelSource, /currentUserId=\{currentUserId\}/);
  assert.match(panelSource, /currentUserName=\{currentUserName\}/);
  assert.match(
    appSource,
    /<BotMembersPanel[\s\S]*?departments=\{orgModelDraft\.departments[\s\S]*?department\.active !== false[\s\S]*?currentUserId=\{currentSessionUser\?\.id \|\| undefined\}/,
  );
});

test('AI 计划审批使用当前稳定用户 ID，缺失身份时失败关闭', () => {
  assert.match(
    panelSource,
    /<AIPlanApprovalList[\s\S]*?bots=\{bots\}[\s\S]*?currentUserId=\{currentUserId\}/,
  );
  assert.match(panelSource, /if \(!currentUserId\)[\s\S]*?不能提交审批/);
  assert.match(
    panelSource,
    /decideBotTaskPlan\(planId,\s*decision,\s*currentUserId,/,
  );
  assert.doesNotMatch(panelSource, /decideBotTaskPlan\(planId,\s*decision,\s*'human:ui'/);
});

test('机器人列表提供编辑、重置密钥和停用启用的完整生命周期入口', () => {
  assert.match(panelSource, /onClick=\{\(\) => onEdit\(bot\)\}[\s\S]*?>\s*编辑\s*<\/button>/);
  assert.match(panelSource, /onClick=\{\(\) => onRotateToken\(bot\)\}[\s\S]*?>\s*重置密钥\s*<\/button>/);
  assert.match(panelSource, /bot\.status === 'active' \? '停用' : '启用'/);
  assert.match(panelSource, /<BotRotateTokenDialog[\s\S]*?bot=\{rotatingBot\}/);
});

test('机器人列表不会把仅汇报给创建人的有效汇报线误报为未配置', () => {
  assert.match(panelSource, /bot\.reporting\?\.report_to_creator \? '创建人' : null/);
  assert.match(panelSource, /\.filter\(Boolean\)\.join\(' · '\) \|\| '\(未配置\)'/);
});
