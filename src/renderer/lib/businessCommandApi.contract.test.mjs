import assert from 'node:assert/strict';
import test from 'node:test';

const backendBaseUrl = 'http://business-command.test';

globalThis.window = {
  yiyuWorkbench: { backendBaseUrl },
};

const apiBundleUrl = new URL('../../../tmp/business-command-api.test-bundle.mjs', import.meta.url);
const api = await import(`${apiBundleUrl.href}?contract=${Date.now()}`);

function jsonResponse(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function createCommandServer() {
  const state = {
    proposal: {
      id: 'draft-a',
      clientId: 'client-a',
      revision: 'proposal-rev-1',
      status: 'draft',
      sourceActive: true,
    },
    document: {
      id: 'document-a',
      clientId: 'client-a',
      revision: 'document-rev-1',
      content: '原始正文',
      lifecycleActive: true,
    },
    sideEffects: [],
    requests: [],
  };

  const fetch = async (input, init = {}) => {
    const url = new URL(String(input));
    const method = String(init.method || 'GET').toUpperCase();
    const headers = new Headers(init.headers || {});
    state.requests.push({ url: url.pathname + url.search, method, headers });

    if (method === 'GET' && url.pathname === '/api/v1/data-center/proposal-drafts') {
      return jsonResponse(200, [state.proposal]);
    }

    if (method === 'GET' && url.pathname === `/api/v1/documents/${state.document.id}/text`) {
      if (headers.get('X-Yiyu-Client-Id') !== state.document.clientId) {
        return jsonResponse(409, { detail: '当前客户已经切换，请重新打开文档' });
      }
      if (!state.document.lifecycleActive) {
        return jsonResponse(409, { detail: '文档已经撤销' });
      }
      return jsonResponse(200, {
        clientId: state.document.clientId,
        revision: state.document.revision,
        title: '测试文档',
        kind: 'docx',
        content: state.document.content,
      });
    }

    if (method === 'PATCH' && url.pathname === `/api/v1/documents/${state.document.id}/content`) {
      const expectedClient = headers.get('X-Yiyu-Client-Id');
      const expectedRevision = headers.get('If-Match');
      if (expectedClient !== state.document.clientId || expectedRevision !== state.document.revision) {
        return jsonResponse(409, { detail: '文档版本或客户已变化' });
      }
      if (!state.document.lifecycleActive) {
        return jsonResponse(409, { detail: '文档已经撤销' });
      }
      const body = JSON.parse(String(init.body || '{}'));
      state.document.content = String(body.content || '');
      state.document.revision = `document-rev-${state.sideEffects.length + 2}`;
      state.sideEffects.push('document-overwrite');
      return jsonResponse(200, {
        clientId: state.document.clientId,
        documentId: state.document.id,
        title: body.title || '测试文档',
        fileName: '测试文档.docx',
        path: '/tmp/测试文档.docx',
        revision: state.document.revision,
      });
    }

    const proposalMatch = url.pathname.match(/^\/api\/v1\/data-center\/proposal-drafts\/([^/]+)\/(mark-reviewed|reject|promote)$/);
    if (method === 'POST' && proposalMatch) {
      const expectedClient = headers.get('X-Yiyu-Client-Id');
      const expectedRevision = headers.get('If-Match');
      if (expectedClient !== state.proposal.clientId || expectedRevision !== state.proposal.revision) {
        return jsonResponse(409, { detail: '草稿版本或客户已变化' });
      }
      if (!state.proposal.sourceActive) {
        return jsonResponse(409, { detail: '草稿来源已经失效' });
      }
      const action = proposalMatch[2];
      state.proposal.status = action === 'mark-reviewed' ? 'reviewed' : action === 'reject' ? 'rejected' : 'promoted';
      state.proposal.revision = `proposal-rev-${state.sideEffects.length + 2}`;
      state.sideEffects.push(action);
      const body = { ...state.proposal };
      return jsonResponse(200, action === 'promote' ? { draft: body, effectType: 'proposal_record' } : body);
    }

    return jsonResponse(404, { detail: 'unexpected request' });
  };

  return { state, fetch };
}

test('原有提案按钮在当前客户下携带客户与稳定版本，复核/驳回/采纳均可成功', async () => {
  const server = createCommandServer();
  globalThis.fetch = server.fetch;

  const [draft] = await api.getDataCenterProposalDrafts({ clientId: 'client-a' });
  assert.equal(draft.revision, 'proposal-rev-1');

  const reviewed = await api.markDataCenterProposalDraftReviewed(
    draft.id,
    { note: '已复核' },
    { clientId: 'client-a', revision: draft.revision },
  );
  assert.equal(reviewed.status, 'reviewed');

  server.state.proposal.status = 'draft';
  const rejected = await api.rejectDataCenterProposalDraft(
    draft.id,
    { reason: '不采纳' },
    { clientId: 'client-a', revision: reviewed.revision },
  );
  assert.equal(rejected.status, 'rejected');

  server.state.proposal.status = 'draft';
  const promoted = await api.promoteDataCenterProposalDraft(
    draft.id,
    { promoteTo: 'proposal_record' },
    { clientId: 'client-a', revision: rejected.revision },
  );
  assert.equal(promoted.draft.status, 'promoted');
  assert.deepEqual(server.state.sideEffects, ['mark-reviewed', 'reject', 'promote']);

  for (const request of server.state.requests.filter((item) => item.method === 'POST')) {
    assert.equal(request.headers.get('X-Yiyu-Client-Id'), 'client-a');
    assert.ok(request.headers.get('If-Match'));
  }
});

test('提案切换客户、过期版本、失效来源全部明确失败且没有副作用', async () => {
  const server = createCommandServer();
  globalThis.fetch = server.fetch;

  await assert.rejects(
    api.markDataCenterProposalDraftReviewed('draft-a', { note: '旧窗口' }, { clientId: 'client-b', revision: 'proposal-rev-1' }),
    /客户|版本/,
  );
  await assert.rejects(
    api.rejectDataCenterProposalDraft('draft-a', { reason: '旧版本' }, { clientId: 'client-a', revision: 'proposal-rev-old' }),
    /客户|版本/,
  );
  server.state.proposal.sourceActive = false;
  await assert.rejects(
    api.promoteDataCenterProposalDraft('draft-a', { promoteTo: 'proposal_record' }, { clientId: 'client-a', revision: 'proposal-rev-1' }),
    /来源已经失效/,
  );

  assert.deepEqual(server.state.sideEffects, []);
  assert.equal(server.state.proposal.status, 'draft');
  assert.equal(server.state.proposal.revision, 'proposal-rev-1');
});

test('文档读取消费 revision，覆盖保存携带客户与 If-Match；所有失败路径零副作用', async () => {
  const server = createCommandServer();
  globalThis.fetch = server.fetch;

  const opened = await api.getDocumentText('document-a', 'client-a');
  assert.equal(opened.clientId, 'client-a');
  assert.equal(opened.revision, 'document-rev-1');

  await assert.rejects(api.getDocumentText('document-a', 'client-b'), /当前客户已经切换/);
  assert.deepEqual(server.state.sideEffects, []);

  await assert.rejects(
    api.updateDocumentContent(
      'document-a',
      { title: '错误保存', content: '不应写入' },
      { clientId: 'client-a', revision: 'document-rev-old' },
    ),
    /版本|客户/,
  );
  assert.equal(server.state.document.content, '原始正文');
  assert.deepEqual(server.state.sideEffects, []);

  server.state.document.lifecycleActive = false;
  await assert.rejects(
    api.updateDocumentContent(
      'document-a',
      { title: '撤销后保存', content: '不应写入' },
      { clientId: 'client-a', revision: opened.revision },
    ),
    /已经撤销/,
  );
  assert.equal(server.state.document.content, '原始正文');
  assert.deepEqual(server.state.sideEffects, []);

  server.state.document.lifecycleActive = true;
  const saved = await api.updateDocumentContent(
    'document-a',
    { title: '正确保存', content: '新的正文' },
    { clientId: 'client-a', revision: opened.revision },
  );
  assert.equal(saved.revision, 'document-rev-2');
  assert.equal(server.state.document.content, '新的正文');
  assert.deepEqual(server.state.sideEffects, ['document-overwrite']);
});
