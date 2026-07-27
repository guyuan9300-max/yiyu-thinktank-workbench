import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const hookSource = readFileSync(new URL('../../hooks/useModalDialogAccessibility.ts', import.meta.url), 'utf8');
const ledgerSource = readFileSync(new URL('./GrowthLedgerDrawer.tsx', import.meta.url), 'utf8');
const assetSource = readFileSync(new URL('./GrowthAssetLibraryDrawer.tsx', import.meta.url), 'utf8');
const handbookSource = readFileSync(new URL('./GrowthHandbookView.tsx', import.meta.url), 'utf8');
const learningSource = readFileSync(new URL('./GrowthLearningWorkbench.tsx', import.meta.url), 'utf8');

test('成长抽屉共享 Escape、焦点环与关闭后焦点恢复', () => {
  assert.match(hookSource, /event\.key === 'Escape'/);
  assert.match(hookSource, /event\.key !== 'Tab'/);
  assert.match(hookSource, /document\.addEventListener\('keydown', handleKeyDown, true\)/);
  assert.match(hookSource, /previousFocus\?\.isConnected/);
  assert.match(hookSource, /previousFocus\.focus\(\)/);
});

test('XP 账本提供对话框语义、关闭名称和筛选名称', () => {
  assert.match(ledgerSource, /role="dialog"/);
  assert.match(ledgerSource, /aria-modal="true"/);
  assert.match(ledgerSource, /aria-labelledby="growth-ledger-dialog-title"/);
  assert.match(ledgerSource, /aria-label="关闭 XP 账本"/);
  assert.match(ledgerSource, /aria-label="按能力筛选 XP 账本"/);
});

test('成长手册资产库提供对话框语义与可访问关闭按钮', () => {
  assert.match(assetSource, /role="dialog"/);
  assert.match(assetSource, /aria-modal="true"/);
  assert.match(assetSource, /aria-labelledby="growth-asset-library-dialog-title"/);
  assert.match(assetSource, /aria-label="关闭成长手册资产库"/);
});

test('新增沉淀使用同一套对话框与焦点生命周期', () => {
  assert.match(handbookSource, /function ComposerModal/);
  assert.match(handbookSource, /useModalDialogAccessibility\(open, onClose\)/);
  assert.match(handbookSource, /aria-labelledby="growth-composer-dialog-title"/);
  assert.match(handbookSource, /aria-label="关闭新增沉淀"/);
});

test('学习导航三个真实弹层共享对话框、Escape 与焦点生命周期', () => {
  assert.match(learningSource, /useModalDialogAccessibility\([\s\S]*modalType/);
  assert.match(learningSource, /aria-labelledby="growth-learning-robot-title"/);
  assert.match(learningSource, /aria-label="关闭机器人协作边界"/);
  assert.match(learningSource, /aria-labelledby="growth-learning-process-title"/);
  assert.match(learningSource, /aria-label="关闭节点标准清单"/);
  assert.match(learningSource, /aria-labelledby="growth-learning-support-title"/);
  assert.match(learningSource, /aria-label="关闭判断依据与沉淀建议"/);
});
