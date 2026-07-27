import assert from 'node:assert/strict';
import test from 'node:test';

import { cloudApiUrlFromHost, hasInvalidCloudApiUrlInput } from './cloudApiUrl.js';

test('defaults scheme-less public cloud hosts to HTTPS', () => {
  assert.equal(cloudApiUrlFromHost('118.145.244.188'), 'https://118.145.244.188');
  assert.equal(cloudApiUrlFromHost('cloud.example.com/desktop-cloud-api/'), 'https://cloud.example.com/desktop-cloud-api');
  assert.equal(cloudApiUrlFromHost('[2001:db8::1]:8443'), 'https://[2001:db8::1]:8443');
});

test('requires HTTPS for non-local organization cloud origins', () => {
  assert.equal(cloudApiUrlFromHost('http://203.0.113.42'), '');
  assert.equal(cloudApiUrlFromHost('http://cloud.example.com/api/v1'), '');
  assert.equal(cloudApiUrlFromHost('https://cloud.example.com/desktop-cloud-api/'), 'https://cloud.example.com/desktop-cloud-api');
});

test('permits explicit public HTTP only for an opted-in test caller', () => {
  assert.equal(
    cloudApiUrlFromHost('http://203.0.113.42', { allowInsecurePublicHttpForTests: true }),
    'http://203.0.113.42',
  );
  assert.equal(
    cloudApiUrlFromHost('203.0.113.42', { allowInsecurePublicHttpForTests: true }),
    'http://203.0.113.42',
  );
  assert.equal(
    cloudApiUrlFromHost('https://203.0.113.42', { allowInsecurePublicHttpForTests: true }),
    'http://203.0.113.42',
  );
  assert.equal(
    cloudApiUrlFromHost('https://203.0.113.42/desktop-cloud-api', { allowInsecurePublicHttpForTests: true }),
    'http://203.0.113.42/desktop-cloud-api',
  );
  assert.equal(
    cloudApiUrlFromHost('https://cloud.example.com', { allowInsecurePublicHttpForTests: true }),
    'https://cloud.example.com',
  );
});

test('uses HTTP only for exact loopback development hosts', () => {
  assert.equal(cloudApiUrlFromHost('localhost:47831'), 'http://localhost:47831');
  assert.equal(cloudApiUrlFromHost('127.0.0.1:47831'), 'http://127.0.0.1:47831');
  assert.equal(cloudApiUrlFromHost('[::1]:47831'), 'http://[::1]:47831');
  assert.equal(cloudApiUrlFromHost('http://localhost:47831/health'), 'http://localhost:47831/health');
  assert.equal(cloudApiUrlFromHost('http://127.0.0.1:47831/health'), 'http://127.0.0.1:47831/health');
  assert.equal(cloudApiUrlFromHost('http://[::1]:47831/health'), 'http://[::1]:47831/health');
});

test('does not treat loopback-looking public hostnames as local development', () => {
  assert.equal(cloudApiUrlFromHost('127.attacker.example'), 'https://127.attacker.example');
  assert.equal(cloudApiUrlFromHost('127.0.0.1.evil.example'), 'https://127.0.0.1.evil.example');
  assert.equal(cloudApiUrlFromHost('http://127.attacker.example'), '');
  assert.equal(cloudApiUrlFromHost('http://127.0.0.1.evil.example'), '');
});

test('rejects credentials and unsupported URL schemes', () => {
  assert.equal(cloudApiUrlFromHost('https://user:password@cloud.example.com'), '');
  assert.equal(cloudApiUrlFromHost('https://@cloud.example.com'), '');
  assert.equal(cloudApiUrlFromHost('https://:@cloud.example.com'), '');
  assert.equal(cloudApiUrlFromHost('file:///tmp/cloud'), '');
  assert.equal(cloudApiUrlFromHost('file:123'), '');
  assert.equal(cloudApiUrlFromHost('javascript:alert(1)'), '');
  assert.equal(cloudApiUrlFromHost('javascript:123'), '');
  assert.equal(cloudApiUrlFromHost('https://exa\nmple.com'), '');
  assert.equal(cloudApiUrlFromHost('https://cloud.example.com\\@attacker.example'), '');
  assert.equal(cloudApiUrlFromHost('http://[2001:db8::1]:8443'), '');
});

test('rejects ambiguous or traversing base-path suffixes', () => {
  assert.equal(cloudApiUrlFromHost('https://cloud.example.com/base?next=evil'), '');
  assert.equal(cloudApiUrlFromHost('https://cloud.example.com/base#fragment'), '');
  assert.equal(cloudApiUrlFromHost('https://cloud.example.com/base//nested'), '');
  assert.equal(cloudApiUrlFromHost('https://cloud.example.com/base/%2e%2e/secret'), '');
  assert.equal(cloudApiUrlFromHost('https://cloud.example.com/base/%2Fsecret'), '');
});

test('distinguishes an intentionally blank setting from a non-empty unsafe setting', () => {
  assert.equal(hasInvalidCloudApiUrlInput(''), false);
  assert.equal(hasInvalidCloudApiUrlInput('https://cloud.example.com'), false);
  assert.equal(hasInvalidCloudApiUrlInput('http://127.0.0.1:47831'), false);
  assert.equal(hasInvalidCloudApiUrlInput('http://203.0.113.42'), true);
  assert.equal(
    hasInvalidCloudApiUrlInput(
      'http://203.0.113.42',
      { allowInsecurePublicHttpForTests: true },
    ),
    false,
  );
  assert.equal(hasInvalidCloudApiUrlInput('https://user@cloud.example.com'), true);
});
