import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const appSource = readFileSync(new URL('./App.tsx', import.meta.url), 'utf8');

test('task-board cache miss still permits single-task detail generation', () => {
  assert.match(
    appSource,
    /const existingBrief = taskContextBriefs\[task\.id\];[\s\S]*existingBrief\.qualityFlags\.includes\('not_generated'\)/,
  );
  assert.match(appSource, /const brief = await getTaskContextBrief\(task\.id\);/);
});

test('late cache-miss response cannot replace a generated task detail brief', () => {
  assert.match(
    appSource,
    /brief\.qualityFlags\.includes\('not_generated'\)[\s\S]*existing[\s\S]*!existing\.qualityFlags\.includes\('not_generated'\)/,
  );
});
