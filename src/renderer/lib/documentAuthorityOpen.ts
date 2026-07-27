import type {
  DocumentAuthorityPurpose,
  ExactFileOpenReceipt,
} from '../../shared/types';
import {
  consumeDocqaLabUiActionBinding,
  DOCQA_LAB_ELECTRON_OPEN_STAGE_IDS,
} from './docqaLabUiAction';

export type AuthoritativeDocumentOpenRequest = {
  clientId: string;
  documentId: string;
  purpose: DocumentAuthorityPurpose;
  answerMessageId?: string | null;
  citationId?: string | null;
  evidenceId?: string | null;
  knowledgeDocumentId?: string | null;
  v2DocumentId?: string | null;
};

/**
 * 非 App.tsx 页面打开数据中心原文的统一入口。
 *
 * 这里只把稳定编号和用途交给主进程；路径、内容指纹、生命周期和当前范围全部由
 * 主进程重新向服务端裁决。调用方不得在失败后退回 window.yiyuWorkbench.openPath。
 */
export async function openAuthoritativeDocumentById(
  request: AuthoritativeDocumentOpenRequest,
): Promise<ExactFileOpenReceipt> {
  const clientId = String(request.clientId || '').trim();
  const documentId = String(request.documentId || '').trim();
  const answerMessageId = String(request.answerMessageId || '').trim() || null;
  const citationId = String(request.citationId || '').trim() || null;
  const evidenceId = String(request.evidenceId || '').trim() || null;
  const knowledgeDocumentId = String(request.knowledgeDocumentId || '').trim() || null;
  const v2DocumentId = String(request.v2DocumentId || '').trim() || null;
  if (!clientId || !documentId || !request.purpose) {
    throw new Error('资料缺少客户、文档或用途稳定编号，已阻止按路径打开');
  }
  if (request.purpose === 'citation'
    && (!answerMessageId || !citationId || !evidenceId || !knowledgeDocumentId || !v2DocumentId)) {
    throw new Error('引用缺少回答、引用、证据切块、知识版本或二代文档稳定编号，已阻止打开');
  }
  if (request.purpose === 'citation' && new Set([answerMessageId, citationId, evidenceId]).size !== 3) {
    throw new Error('回答、引用和证据切块编号不得错槽复用');
  }
  if (request.purpose !== 'citation' && (answerMessageId || citationId)) {
    throw new Error('非引用用途不得携带回答或引用绑定');
  }
  const labAction = consumeDocqaLabUiActionBinding(DOCQA_LAB_ELECTRON_OPEN_STAGE_IDS);
  const payload = {
    clientId,
    documentId,
    answerMessageId,
    citationId,
    evidenceId,
    knowledgeDocumentId,
    v2DocumentId,
    purpose: request.purpose,
    requireExpectedContentSha256: true,
    ...(labAction ? { labUiActionId: labAction.uiActionId } : {}),
  } as const;
  const receipt = window.__YIYU_TEST_DIALOGS__?.openPathWithReceipt
    ? await window.__YIYU_TEST_DIALOGS__.openPathWithReceipt(payload)
    : await window.yiyuWorkbench.openPathWithReceipt(payload);
  window.dispatchEvent(new CustomEvent('yiyu:exact-file-open-receipt', { detail: receipt }));

  const correlationMatches = receipt.clientId === clientId
    && receipt.documentId === documentId
    && receipt.answerMessageId === answerMessageId
    && receipt.citationId === citationId
    && receipt.evidenceId === evidenceId
    && receipt.knowledgeDocumentId === knowledgeDocumentId
    && receipt.v2DocumentId === v2DocumentId
    && receipt.purpose === request.purpose
    && Boolean(receipt.authorityReceiptId)
    && Boolean(receipt.authorityGeneratedAt)
    && Boolean(receipt.expectedContentSha256)
    && receipt.contentSha256 === receipt.expectedContentSha256;
  if (!receipt.opened || !receipt.integrityStable || !correlationMatches) {
    throw new Error(receipt.errorMessage || '原文身份、版本或授权核验失败，已阻止打开');
  }
  return receipt;
}
