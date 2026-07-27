import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const app = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('freshly saved task templates override the current workspace snapshot immediately', () => {
  const start = app.indexOf('const activeProjectStructure = useMemo(');
  const end = app.indexOf('const taskProjectModuleOptions', start);
  assert.ok(start >= 0 && end > start, 'active project structure selection must exist');

  const selection = app.slice(start, end);
  const cacheRead = selection.indexOf('projectStructureCache[effectiveTaskClientId]');
  const workspaceSnapshot = selection.indexOf('workspace?.projectModules');
  assert.ok(cacheRead >= 0, 'task template selection must read the refreshed project cache');
  assert.ok(workspaceSnapshot >= 0, 'current workspace snapshot must remain as initial fallback');
  assert.ok(
    cacheRead < workspaceSnapshot,
    'a successful template create/update must be visible before a workspace reload',
  );
});

test('template selection is draft-only and chain tasks wait for the primary save', () => {
  const fieldStart = app.indexOf('<TaskPropertyRow icon={<GitMerge');
  const fieldEnd = app.indexOf('</TaskPropertyRow>', fieldStart);
  assert.ok(fieldStart >= 0 && fieldEnd > fieldStart, 'template step selector must exist');

  const field = app.slice(fieldStart, fieldEnd);
  assert.match(field, /value=\{pendingTemplateChainDraft\?\.selectedStepId \|\| ''\}/);
  assert.match(field, /setPendingTemplateChainDraft\(\{/);
  assert.doesNotMatch(
    field,
    /await createTask\(/,
    'choosing a template step must not write follow-up tasks before Save',
  );

  const primarySave = app.indexOf('const savedTask = draftSnapshot.id');
  const chainSave = app.indexOf('if (templateChainSnapshot?.tasks.length)', primarySave);
  assert.ok(primarySave >= 0 && chainSave > primarySave, 'template chain must run only after primary save succeeds');
  assert.match(
    app.slice(chainSave, chainSave + 5000),
    /idempotencyKey: `task-template-chain:\$\{savedTask\.id\}:\$\{nextStep\.id\}`/,
    'retries must not duplicate already-created template steps',
  );
  assert.match(
    app,
    /setPendingTaskAttachments\(\[\]\);\s+setPendingTemplateChainDraft\(null\);/,
    'closing or cancelling the editor must discard the unsaved template chain draft',
  );
});
