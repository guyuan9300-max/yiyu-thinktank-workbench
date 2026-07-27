import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

import {
  DocqaFixtureValidationError,
  generateDocqaFixturePackage,
  validateDocqaFixturePackage,
  validateDocqaRuntimeIdentityBinding,
} from './cycle004_run004_docqa_fixture.mjs';

const TOOLS_DIR = path.dirname(fileURLToPath(import.meta.url));
const COMMITTED_ROOT = path.resolve(TOOLS_DIR, '../fixtures/cycle004-run004-docqa-001');
const COMMITTED_CONTRACT = path.join(TOOLS_DIR, 'cycle004_run004_docqa_fixture_contract.json');

function sha256(raw) {
  return createHash('sha256').update(raw).digest('hex');
}

function temporaryPackage(t) {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-docqa-fixture-'));
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  const root = path.join(base, 'fixture');
  const contract = path.join(base, 'contract.json');
  generateDocqaFixturePackage(root, contract);
  return { base, root, contract };
}

function rewriteReadOnlyJson(filePath, value) {
  fs.chmodSync(filePath, 0o644);
  fs.writeFileSync(filePath, `${JSON.stringify(value, null, 2)}\n`);
  fs.chmodSync(filePath, 0o444);
}

function rewriteReadOnlyText(filePath, value) {
  fs.chmodSync(filePath, 0o644);
  fs.writeFileSync(filePath, value);
  fs.chmodSync(filePath, 0o444);
}

function refreshManifestEntry(root, index) {
  const manifestPath = path.join(root, 'manifest.json');
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  const target = path.join(root, manifest.files[index].relativePath);
  const raw = fs.readFileSync(target);
  manifest.files[index].sha256 = sha256(raw);
  manifest.files[index].size = raw.length;
  rewriteReadOnlyJson(manifestPath, manifest);
}

function expectCode(fn, code) {
  assert.throws(fn, (error) => error instanceof DocqaFixtureValidationError && error.code === code);
}

test('committed V1/V2 package and read-only manifest pass deterministic validation', () => {
  const result = validateDocqaFixturePackage(COMMITTED_ROOT, COMMITTED_CONTRACT);
  assert.equal(result.status, 'PASS');
  assert.equal(result.containsRealUserData, false);
  assert.equal(result.externalModelUsed, false);
  assert.equal(result.documents.length, 2);
  assert.equal(result.documents[0].relativeStoragePath.split('/').at(-1), result.documents[1].relativeStoragePath.split('/').at(-1));
  assert.notEqual(result.documents[0].sha256, result.documents[1].sha256);
  for (const document of result.documents) {
    assert.equal('documentId' in document, false);
    assert.equal('evidenceId' in document, false);
    assert.equal('sourceId' in document, false);
  }
});

test('runtime identity is captured from server receipts and enforces the V1 to V2 chain', () => {
  const v1 = {
    documentId: 'server-doc-a91',
    evidenceId: 'server-evidence-a91',
    sourceId: 'server-source-a91',
    versionFamilyId: 'server-family-77',
    versionNumber: 1,
    predecessorDocumentId: null,
  };
  const v2 = {
    documentId: 'server-doc-b42',
    evidenceId: 'server-evidence-b42',
    sourceId: 'server-source-b42',
    versionFamilyId: 'server-family-77',
    versionNumber: 2,
    predecessorDocumentId: 'server-doc-a91',
  };
  assert.equal(validateDocqaRuntimeIdentityBinding('DOCQA-FIXTURE-V1', v1).capturedFromServerReceipt, true);
  assert.equal(validateDocqaRuntimeIdentityBinding('DOCQA-FIXTURE-V2', v2, v1).authorityReceipt.documentId, 'server-doc-b42');
});

test('fixture logical keys can never be used as server authority IDs', () => {
  const forged = {
    documentId: 'DOCQA-FIXTURE-V1',
    evidenceId: 'server-evidence-a91',
    sourceId: 'server-source-a91',
    versionFamilyId: 'server-family-77',
    versionNumber: 1,
    predecessorDocumentId: null,
  };
  expectCode(() => validateDocqaRuntimeIdentityBinding('DOCQA-FIXTURE-V1', forged), 'FIXTURE_KEY_AS_AUTHORITY_ID');
});

test('V2 must have new authority IDs and exact predecessor/family receipts', () => {
  const v1 = {
    documentId: 'server-doc-a91', evidenceId: 'server-evidence-a91', sourceId: 'server-source-a91',
    versionFamilyId: 'server-family-77', versionNumber: 1, predecessorDocumentId: null,
  };
  const wrong = {
    documentId: 'server-doc-a91', evidenceId: 'server-evidence-b42', sourceId: 'server-source-b42',
    versionFamilyId: 'server-family-88', versionNumber: 2, predecessorDocumentId: 'server-doc-wrong',
  };
  expectCode(() => validateDocqaRuntimeIdentityBinding('DOCQA-FIXTURE-V2', wrong, v1), 'V2_AUTHORITY_ID_NOT_NEW');
  const wrongFamily = {
    documentId: 'server-doc-b42', evidenceId: 'server-evidence-b42', sourceId: 'server-source-b42',
    versionFamilyId: 'server-family-88', versionNumber: 2, predecessorDocumentId: 'server-doc-a91',
  };
  expectCode(() => validateDocqaRuntimeIdentityBinding('DOCQA-FIXTURE-V2', wrongFamily, v1), 'VERSION_FAMILY_MISMATCH');
  const wrongPredecessor = {
    ...wrongFamily,
    versionFamilyId: 'server-family-77',
    predecessorDocumentId: 'server-doc-wrong',
  };
  expectCode(() => validateDocqaRuntimeIdentityBinding('DOCQA-FIXTURE-V2', wrongPredecessor, v1), 'PREDECESSOR_MISMATCH');
});

test('two independent generations are byte-for-byte deterministic', (t) => {
  const first = temporaryPackage(t);
  const second = temporaryPackage(t);
  for (const relative of ['manifest.json', 'v1/同名验证资料.txt', 'v2/同名验证资料.txt']) {
    assert.deepEqual(fs.readFileSync(path.join(first.root, relative)), fs.readFileSync(path.join(second.root, relative)));
  }
  assert.deepEqual(fs.readFileSync(first.contract), fs.readFileSync(second.contract));
});

test('path traversal in manifest is rejected before any escaped file is read', (t) => {
  const item = temporaryPackage(t);
  const manifestPath = path.join(item.root, 'manifest.json');
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  manifest.files[0].relativePath = '../escape.txt';
  rewriteReadOnlyJson(manifestPath, manifest);
  expectCode(() => validateDocqaFixturePackage(item.root), 'PATH_TRAVERSAL');
});

test('symlink substitution is rejected', (t) => {
  const item = temporaryPackage(t);
  const target = path.join(item.root, 'v2/同名验证资料.txt');
  fs.chmodSync(target, 0o644);
  fs.unlinkSync(target);
  fs.symlinkSync('../v1/同名验证资料.txt', target);
  expectCode(() => validateDocqaFixturePackage(item.root), 'SYMLINK_FORBIDDEN');
});

test('unlisted additional files are rejected', (t) => {
  const item = temporaryPackage(t);
  fs.writeFileSync(path.join(item.root, '额外资料.txt'), '不得进入夹具包');
  expectCode(() => validateDocqaFixturePackage(item.root), 'EXTRA_OR_MISSING_FILE');
});

test('V2 with the same bytes and same hash as V1 is rejected explicitly', (t) => {
  const item = temporaryPackage(t);
  const v1 = path.join(item.root, 'v1/同名验证资料.txt');
  const v2 = path.join(item.root, 'v2/同名验证资料.txt');
  rewriteReadOnlyText(v2, fs.readFileSync(v1, 'utf8'));
  refreshManifestEntry(item.root, 1);
  expectCode(() => validateDocqaFixturePackage(item.root), 'SAME_HASH_FORBIDDEN');
});

test('known real-data characteristics are rejected even if attacker recomputes manifest hash', (t) => {
  const item = temporaryPackage(t);
  const v2 = path.join(item.root, 'v2/同名验证资料.txt');
  const blockedRealName = String.fromCodePoint(0x65e5, 0x6148);
  rewriteReadOnlyText(v2, `${fs.readFileSync(v2, 'utf8')}${blockedRealName}基金会\n`);
  refreshManifestEntry(item.root, 1);
  expectCode(() => validateDocqaFixturePackage(item.root), 'REAL_DATA_CHARACTERISTIC');
});

test('writable fixture files are rejected', (t) => {
  const item = temporaryPackage(t);
  fs.chmodSync(path.join(item.root, 'v1/同名验证资料.txt'), 0o644);
  expectCode(() => validateDocqaFixturePackage(item.root), 'WRITABLE_FIXTURE');
});

test('contract hash or acceptance drift is rejected', (t) => {
  const item = temporaryPackage(t);
  const contract = JSON.parse(fs.readFileSync(item.contract, 'utf8'));
  fs.chmodSync(item.contract, 0o644);
  contract.acceptance.v2ExpectedAnswer = '攻击者替换的答案';
  fs.writeFileSync(item.contract, `${JSON.stringify(contract, null, 2)}\n`);
  expectCode(() => validateDocqaFixturePackage(item.root, item.contract), 'CONTRACT_DRIFT');
});
