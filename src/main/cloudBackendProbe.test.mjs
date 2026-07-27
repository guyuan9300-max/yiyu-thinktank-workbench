import assert from 'node:assert/strict';
import http from 'node:http';
import https from 'node:https';
import test from 'node:test';

import {
  buildCloudBackendHealthUrl,
  cloudBackendHealthRequestGetter,
} from '../../build/main/cloudBackendProbe.js';

test('preserves a configured cloud base path when building the health probe URL', () => {
  assert.equal(
    buildCloudBackendHealthUrl('https://yiyu.love/desktop-cloud-api').href,
    'https://yiyu.love/desktop-cloud-api/health',
  );
  assert.equal(
    buildCloudBackendHealthUrl('http://127.0.0.1:47830/').href,
    'http://127.0.0.1:47830/health',
  );
});

test('selects the request implementation that matches the probe URL protocol', () => {
  assert.equal(
    cloudBackendHealthRequestGetter(new URL('https://yiyu.love/desktop-cloud-api/health')),
    https.get,
  );
  assert.equal(
    cloudBackendHealthRequestGetter(new URL('http://127.0.0.1:47830/health')),
    http.get,
  );
});

test('rejects unsupported cloud probe protocols', () => {
  assert.throws(
    () => buildCloudBackendHealthUrl('file:///tmp/cloud'),
    /unsupported_cloud_backend_protocol/,
  );
});
