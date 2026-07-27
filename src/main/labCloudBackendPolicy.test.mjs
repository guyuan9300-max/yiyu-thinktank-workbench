import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

import {
  clearLabCloudBackendTargets,
  LAB_CLOUD_BACKEND_DISABLED_BY_CONTRACT,
  requireDisabledLabCloudBackend,
} from '../../build/main/labCloudBackendPolicy.js';

test('T1 authority disables cloud backend instead of assigning a URL', () => {
  assert.deepEqual(
    requireDisabledLabCloudBackend({
      labMode: true,
      remoteWritesEnabled: false,
      externalModelsEnabled: false,
    }),
    { mode: LAB_CLOUD_BACKEND_DISABLED_BY_CONTRACT, shouldStart: false, url: null },
  );
});

test('lab cloud policy rejects an authority that enables remote side effects', () => {
  assert.throws(
    () => requireDisabledLabCloudBackend({
      labMode: true,
      remoteWritesEnabled: true,
      externalModelsEnabled: false,
    }),
    /不能启用协作云后端/,
  );
});

test('lab cloud target scrub removes inherited shared and remote URLs', () => {
  const env = {
    YIYU_CLOUD_API_URL: 'http://127.0.0.1:47830',
    YIYU_REMOTE_CLOUD_API_URL: 'https://shared.example',
    YIYU_PACKAGED_REMOTE_CLOUD_API_URL: 'https://packaged.example',
  };
  clearLabCloudBackendTargets(env);
  assert.equal(env.YIYU_CLOUD_API_URL, undefined);
  assert.equal(env.YIYU_REMOTE_CLOUD_API_URL, undefined);
  assert.equal(env.YIYU_PACKAGED_REMOTE_CLOUD_API_URL, undefined);
  assert.equal(env.YIYU_LAB_CLOUD_BACKEND_MODE, LAB_CLOUD_BACKEND_DISABLED_BY_CONTRACT);
});

test('Electron startup wires the disabled contract before any cloud reuse or start branch', () => {
  const mainSource = fs.readFileSync(new URL('./main.ts', import.meta.url), 'utf8');
  const runnerSource = fs.readFileSync(
    new URL('../../scripts/run-isolated-lab-electron.mjs', import.meta.url),
    'utf8',
  );
  assert.match(mainSource, /if \(LAB_MODE\) return null;[\s\S]*function shouldUseRemoteCloudBackend/);
  assert.match(mainSource, /return !LAB_MODE && !app\.isPackaged/);
  assert.match(mainSource, /if \(LAB_MODE\) return '';[\s\S]*function rendererUrl/);
  assert.match(mainSource, /if \(LAB_MODE\) \{[\s\S]*LAB_CLOUD_BACKEND_CONTRACT\.mode[\s\S]*\} else if \(usingRemoteCloudBackend\)/);
  assert.match(runnerSource, /YIYU_LAB_CLOUD_BACKEND_MODE = 'disabled_by_contract'/);
});
