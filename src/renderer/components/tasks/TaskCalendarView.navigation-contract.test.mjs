import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const calendarPath = new URL('./TaskCalendarView.tsx', import.meta.url);
const appPath = new URL('../../App.tsx', import.meta.url);

test('calendar navigation stays scoped to the supplied viewport and sticky week header', async () => {
  const source = await readFile(calendarPath, 'utf8');

  assert.match(source, /data-calendar-sticky-header/);
  assert.match(source, /data-calendar-week-start/);
  assert.match(source, /scrollViewportRef/);
  assert.match(source, /navigationRequest/);
  assert.doesNotMatch(source, /document\.querySelector/);
});

test('calendar has one shared project filter and no project-color presentation path', async () => {
  const [calendarSource, appSource] = await Promise.all([
    readFile(calendarPath, 'utf8'),
    readFile(appPath, 'utf8'),
  ]);

  assert.match(calendarSource, /projectFilter/);
  assert.doesNotMatch(calendarSource, /clientColorById/);
  assert.doesNotMatch(appSource, /项目颜色/);
  assert.doesNotMatch(appSource, /clientColorById/);
});

test('calendar consumes backend viewer surfaces before project filtering', async () => {
  const source = await readFile(appPath, 'utf8');

  assert.match(source, /canDisplayTaskOnSurface\(task, 'taskList'\)/);
  assert.match(source, /canDisplayTaskOnSurface\(task, 'calendar'\)/);
});

test('calendar period arrows expose mode-specific accessible names', async () => {
  const source = await readFile(calendarPath, 'utf8');

  assert.match(source, /aria-label=\{calendarDisplayMode === 'week' \? '上一周' : '上个月'\}/);
  assert.match(source, /aria-label=\{calendarDisplayMode === 'week' \? '下一周' : '下个月'\}/);
});
