import assert from 'node:assert/strict';
import test from 'node:test';

import { openAuthoritativeDocumentById } from './documentAuthorityOpen';

const request = {
  clientId: 'client_test_001',
  documentId: 'doc_test_001',
  purpose: 'citation' as const,
  answerMessageId: 'msg_test_001',
  citationId: 'citation_test_001',
  evidenceId: 'chunk_test_001',
  knowledgeDocumentId: 'kd_test_001',
  v2DocumentId: 'v2doc_test_001',
};

function installWindow(receiptOverrides: Record<string, unknown> = {}) {
  let capturedPayload: unknown = null;
  const receipt = {
    contract: 'exact-file-open-receipt-v1' as const,
    opened: true,
    requestedPath: '',
    openedPath: '',
    contentSha256: 'a'.repeat(64),
    sizeBytes: 12,
    modifiedAtMs: 1,
    integrityStable: true,
    authorityReceiptId: 'dqar_test_001',
    authorityGeneratedAt: '2026-07-23T08:00:00Z',
    expectedContentSha256: 'a'.repeat(64),
    ...request,
    ...receiptOverrides,
  };
  Object.assign(globalThis, {
    CustomEvent: class {
      constructor(public type: string, public init?: unknown) {}
    },
    window: {
      __YIYU_TEST_DIALOGS__: {
        openPathWithReceipt: async (payload: unknown) => {
          capturedPayload = payload;
          return receipt;
        },
      },
      yiyuWorkbench: {},
      dispatchEvent: () => true,
    },
  });
  return { getCapturedPayload: () => capturedPayload };
}

test('引用打开把六个稳定编号完整交给主进程并核对返回关联', async () => {
  const harness = installWindow();
  const receipt = await openAuthoritativeDocumentById(request);
  assert.equal(receipt.opened, true);
  assert.deepEqual(harness.getCapturedPayload(), {
    ...request,
    requireExpectedContentSha256: true,
  });
});

test('知识版本或二代文档编号缺失、被替换时均失败关闭', async () => {
  installWindow();
  await assert.rejects(
    openAuthoritativeDocumentById({ ...request, knowledgeDocumentId: null }),
    /缺少回答、引用、证据切块、知识版本或二代文档稳定编号/,
  );
  installWindow({ v2DocumentId: 'v2doc_other_001' });
  await assert.rejects(
    openAuthoritativeDocumentById(request),
    /身份、版本或授权核验失败/,
  );
});
