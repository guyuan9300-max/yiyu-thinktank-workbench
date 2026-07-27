import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  consumeDataCenterContextResolverResponse,
  consumeDataCenterContextSnapshot,
  DCCR_R0_MANIFEST_SHA256,
  DCCR_RELATION_EXTENSION_MANIFEST_SHA256,
  TASK_DOMAIN_USER_DECISIONS_MANIFEST_SHA256,
  SMART_TASK_FIELD_IDS,
  type DataCenterContextResolverRequestV0,
  type DataCenterContextResolverResponseV0,
  type DataCenterContextSnapshotV1,
  type ProjectClientAuthorityReceiptV0,
  type SmartTaskFieldId,
} from './dataCenterContextSnapshot.js';

const CONTRACT_ROOT = resolve(
  process.cwd(),
  '../yiyu-db-highway-inspector/architecture-program/yiyu-database-fortress-v1/proposals/data-highway-evolution-v3',
);
const MANIFEST = resolve(CONTRACT_ROOT, 'contracts/data-center-context-resolver-r0.manifest.json');
const RELATION_EXTENSION_MANIFEST = resolve(
  CONTRACT_ROOT,
  'contracts/data-center-context-resolver-r0-relation-extension.manifest.json',
);
const TASK_DOMAIN_DECISIONS_MANIFEST = resolve(
  CONTRACT_ROOT,
  'contracts/task-domain-contract-v1-user-decisions-v0.manifest.json',
);
const NEGATIVE_FIXTURES = resolve(
  CONTRACT_ROOT,
  'contracts/examples/data-center-context-resolver-r0-negative-fixtures.json',
);
const RELATION_NEGATIVE_FIXTURES = resolve(
  CONTRACT_ROOT,
  'contracts/examples/project-client-authority-receipt-negative-fixtures-v0.json',
);

interface OfficialNegativeCase {
  case_id: string;
  expected_code: string;
}

interface RelationNegativeCase {
  case_id: string;
  expected_internal_code: string;
  expected_outward_code: string;
}

const RELATION_OPTIONS = {
  now: '2026-07-21T11:45:00Z',
  expectedAuthoritySnapshotVersion: 'relation_authority_v2',
  expectedLifecyclePolicyVersion: 'lifecycle_policy_v1',
  expectedPermissionPolicyVersion: 'permission_policy_v1',
};

function canonicalJson(value: unknown): string {
  if (value === null || typeof value !== 'object') return JSON.stringify(value) ?? 'null';
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  const record = value as Record<string, unknown>;
  return `{${Object.keys(record).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(record[key])}`).join(',')}}`;
}

function signReceipt(receipt: ProjectClientAuthorityReceiptV0): void {
  const material = { ...receipt } as Record<string, unknown>;
  delete material.receipt_payload_sha256;
  receipt.receipt_payload_sha256 = createHash('sha256').update(canonicalJson(material)).digest('hex');
}

function makeProposal(fieldId: SmartTaskFieldId) {
  const values: Record<SmartTaskFieldId, unknown> = {
    title: '完成试点材料',
    background: '只根据当前资料整理',
    owner: '乐乐',
    collaborators: ['佳伟'],
    start_date: '2026-07-21',
    deadline: '2026-07-23',
    priority: 'high',
    client: '示例仁慈基金会',
    project: '心桥计划',
    event_line: '第一阶段',
    department_plan: 'unknown',
    source_material: '试点资料',
  };
  const stableIds: Partial<Record<SmartTaskFieldId, string>> = {
    owner: 'member_lele',
    client: 'client_richi',
    project: 'project_xinsheng',
    event_line: 'event_phase_1',
  };
  return {
    field_id: fieldId,
    value: values[fieldId],
    basis: 'data_center' as const,
    confidence: 1,
    confirmation_status: 'confirmed' as const,
    stable_id: stableIds[fieldId] || null,
    evidence_ref_ids: ['evidence_doc_1'],
  };
}

function makeReadySnapshot(): DataCenterContextSnapshotV1 {
  return {
    contract_id: 'DCCS-v1.0.0',
    function_contract_id: 'FC-TASK-AI-ENRICH-v1',
    request_id: 'request_2',
    trace_id: 'trace_2',
    request_generation: 2,
    purpose: 'read_only_enrichment',
    scope_receipt: {
      organization_id: 'org_1',
      sandbox_id: 'sandbox_1',
      viewer_id: 'member_viewer',
      client_id: 'client_richi',
      project_id: 'project_xinsheng',
      event_line_id: 'event_phase_1',
      viewer_surfaces: ['task_proposal_editor'],
      viewer_capabilities: ['read_context_snapshot'],
      permission_version: 'permission_v1',
      corpus_version: 'corpus_v1',
      knowledge_cutoff: '2026-07-21T12:00:00Z',
    },
    allowed_document_ids: ['doc_1'],
    context_state: 'ready',
    entities: [
      {
        entity_type: 'member',
        display_name: '乐乐',
        stable_id: 'member_lele',
        resolution_status: 'resolved',
        candidate_ids: [],
      },
      {
        entity_type: 'client',
        display_name: '示例仁慈基金会',
        stable_id: 'client_richi',
        resolution_status: 'resolved',
        candidate_ids: [],
      },
      {
        entity_type: 'project',
        display_name: '心桥计划',
        stable_id: 'project_xinsheng',
        resolution_status: 'resolved',
        candidate_ids: [],
      },
      {
        entity_type: 'event_line',
        display_name: '第一阶段',
        stable_id: 'event_phase_1',
        resolution_status: 'resolved',
        candidate_ids: [],
      },
    ],
    evidence_refs: [
      {
        evidence_ref_id: 'evidence_doc_1',
        authority: 'verified',
        source_type: 'source_document',
        source_id: 'doc_1',
        source_version: 'v1',
        content_hash: 'a'.repeat(64),
        lifecycle: 'active',
        acl_receipt_id: 'acl_1',
        observed_at: '2026-07-21T11:00:00Z',
      },
    ],
    field_proposals: SMART_TASK_FIELD_IDS.map(makeProposal),
    snapshot_version: 'snapshot_v2',
    created_at: '2026-07-21T11:30:00Z',
    stale_reason: null,
    replaces_snapshot_version: null,
  };
}

function makeRequest(): DataCenterContextResolverRequestV0 {
  return {
    contract_id: 'DCCR-REQUEST-v0.1.0',
    function_contract_id: 'FC-TASK-AI-ENRICH-v1',
    request_id: 'request_2',
    trace_id: 'trace_2',
    request_generation: 2,
    purpose: 'read_only_enrichment',
    selection_mode: 'strict_selected',
    requested_scope: {
      client_id: 'client_richi',
      project_id: 'project_xinsheng',
      event_line_id: 'event_phase_1',
    },
    requested_document_ids: ['doc_1'],
    requested_fields: [...SMART_TASK_FIELD_IDS],
    knowledge_cutoff: '2026-07-21T12:00:00Z',
  };
}

function makeRelationReceipt(snapshot = makeReadySnapshot()): ProjectClientAuthorityReceiptV0 {
  const receipt: ProjectClientAuthorityReceiptV0 = {
    contract_id: 'DCCR-PROJECT-CLIENT-AUTHORITY-RECEIPT-v0.1.0',
    receipt_id: 'relation_receipt_2',
    request_binding: {
      request_id: snapshot.request_id,
      trace_id: snapshot.trace_id,
      request_generation: snapshot.request_generation,
      function_contract_id: snapshot.function_contract_id,
      purpose: 'read_only_enrichment',
      snapshot_version: snapshot.snapshot_version,
    },
    relation: {
      relation_type: 'project_belongs_to_client',
      relation_id: 'relation_project_xinsheng_client_richi',
      relation_version: 'relation_v2',
      project_ref: { resource_type: 'project', stable_id: 'project_xinsheng' },
      client_ref: { resource_type: 'client', stable_id: 'client_richi' },
    },
    scope_binding: {
      organization_id: 'org_1',
      sandbox_id: 'sandbox_1',
      viewer_id: 'member_viewer',
    },
    authority: {
      issuer_id: 'server_relation_authority',
      authority_role: 'final_authority',
      authority_contract_id: 'PROJECT-CLIENT-AUTHORITY-v0-fixture',
      authority_snapshot_version: 'relation_authority_v2',
      lifecycle_policy_version: 'lifecycle_policy_v1',
      permission_policy_version: 'permission_policy_v1',
      corpus_version: 'corpus_v1',
    },
    lifecycle_gate: {
      project_state_raw: 'current',
      client_state_raw: 'current',
      relation_state_raw: 'active',
      queryability_decision: 'allow',
      evaluated_at: '2026-07-21T11:35:00Z',
    },
    acl_gate: {
      acl_receipt_id: 'acl_relation_2',
      permission_version: 'permission_v1',
      viewer_surface_id: 'task_proposal_editor',
      required_capability_id: 'read_context_snapshot',
      acl_decision: 'allow',
      evaluated_at: '2026-07-21T11:35:00Z',
      expires_at: '2026-07-21T11:55:00Z',
    },
    temporal: {
      knowledge_cutoff: '2026-07-21T12:00:00Z',
      relation_effective_from: '2026-01-01T00:00:00Z',
      relation_effective_to: null,
      relation_observed_at: '2026-07-21T11:00:00Z',
      issued_at: '2026-07-21T11:35:00Z',
      expires_at: '2026-07-21T12:00:00Z',
    },
    evidence_refs: [{
      evidence_ref_id: 'relation_evidence_2',
      authority_type: 'authority_event',
      source_id: 'relation_event_2',
      source_version: 'event_v2',
      content_hash: 'c'.repeat(64),
      scope_digest: 'd'.repeat(64),
      lifecycle_decision: 'active',
      queryability_decision: 'allow',
      observed_at: '2026-07-21T11:00:00Z',
    }],
    decision: 'verified',
    diagnostics: [],
    receipt_payload_sha256: '0'.repeat(64),
  };
  signReceipt(receipt);
  return receipt;
}

function makeResponse(snapshot = makeReadySnapshot()): DataCenterContextResolverResponseV0 {
  return {
    contract_id: 'DCCR-RESPONSE-v0.2.0',
    request_id: snapshot.request_id,
    trace_id: snapshot.trace_id,
    request_generation: snapshot.request_generation,
    state: snapshot.context_state,
    snapshot,
    authority_relation_receipts: [makeRelationReceipt(snapshot)],
    decisions: [],
    retryable: false,
    created_at: '2026-07-21T11:31:00Z',
  };
}

function consume(
  request = makeRequest(),
  response = makeResponse(),
) {
  return consumeDataCenterContextResolverResponse(request, response, RELATION_OPTIONS);
}

function issueCodes(result: ReturnType<typeof consumeDataCenterContextResolverResponse>): string[] {
  return result.issues.map((issue) => issue.code);
}

test('消费器绑定数据库主笔交付的唯一 R0 manifest 哈希', () => {
  const raw = readFileSync(MANIFEST);
  assert.equal(createHash('sha256').update(raw).digest('hex'), DCCR_R0_MANIFEST_SHA256);
});

test('消费器绑定项目—客户关系扩展唯一 manifest 哈希', () => {
  const raw = readFileSync(RELATION_EXTENSION_MANIFEST);
  assert.equal(
    createHash('sha256').update(raw).digest('hex'),
    DCCR_RELATION_EXTENSION_MANIFEST_SHA256,
  );
});

test('消费器绑定 Task Domain 用户决定清单且不外推未决项', () => {
  const raw = readFileSync(TASK_DOMAIN_DECISIONS_MANIFEST);
  assert.equal(
    createHash('sha256').update(raw).digest('hex'),
    TASK_DOMAIN_USER_DECISIONS_MANIFEST_SHA256,
  );
});

test('严格十二字段的 ready 快照只可进入已确认草稿，任务写入门仍锁定', () => {
  const result = consume();
  assert.equal(result.contractAccepted, true);
  assert.equal(result.contextState, 'ready');
  assert.equal(result.fields.length, 12);
  assert.ok(result.fields.every((field) => field.canUseAsConfirmedDraftValue));
  assert.equal(result.writeGate, 'locked');
  assert.equal(result.canCommit, false);
});

test('旧的两字段 DCCS 夹具不能冒充智能任务严格剖面', () => {
  const oldFixture = JSON.parse(readFileSync(resolve(
    CONTRACT_ROOT,
    'contracts/examples/data-center-context-snapshot-v1.task-enrichment.fixture.json',
  ), 'utf8'));
  const result = consumeDataCenterContextSnapshot(oldFixture);
  assert.equal(result.contractAccepted, false);
  assert.ok(result.issues.some((issue) => issue.code === 'INVALID_TASK_PROFILE'));
  assert.equal(result.canCommit, false);
});

test('DCCR-NEG-001..009 逐条由消费器独立计算冻结诊断码', async (t) => {
  const fixtureSet = JSON.parse(readFileSync(NEGATIVE_FIXTURES, 'utf8')) as {
    fixture_set_id: string;
    database_writes_allowed: boolean;
    cases: OfficialNegativeCase[];
  };
  assert.equal(fixtureSet.fixture_set_id, 'DCCR-R0-NEGATIVE-FIXTURES-v0.1.0');
  assert.equal(fixtureSet.database_writes_allowed, false);
  assert.deepEqual(fixtureSet.cases.map((item) => item.case_id), [
    'DCCR-NEG-001',
    'DCCR-NEG-002',
    'DCCR-NEG-003',
    'DCCR-NEG-004',
    'DCCR-NEG-005',
    'DCCR-NEG-006',
    'DCCR-NEG-007',
    'DCCR-NEG-008',
    'DCCR-NEG-009',
  ]);

  for (const fixture of fixtureSet.cases) {
    await t.test(`${fixture.case_id} -> ${fixture.expected_code}`, () => {
      const request = makeRequest();
      const response = makeResponse();
      const snapshot = response.snapshot as DataCenterContextSnapshotV1;
      switch (fixture.case_id) {
        case 'DCCR-NEG-001': {
          const owner = snapshot.field_proposals.find((item) => item.field_id === 'owner');
          assert.ok(owner);
          owner.value = '   ';
          owner.stable_id = null;
          break;
        }
        case 'DCCR-NEG-002':
          snapshot.field_proposals.push({
            ...makeProposal('deadline'),
            field_id: 'due_date',
            value: '2026-07-24',
          });
          break;
        case 'DCCR-NEG-003': {
          const owner = snapshot.field_proposals.find((item) => item.field_id === 'owner');
          assert.ok(owner);
          owner.stable_id = null;
          snapshot.entities = snapshot.entities.filter((item) => item.entity_type !== 'member');
          snapshot.entities.push({
            entity_type: 'member',
            display_name: '乐乐',
            stable_id: null,
            resolution_status: 'ambiguous',
            candidate_ids: ['member_lele_1', 'member_lele_2'],
          });
          break;
        }
        case 'DCCR-NEG-004': {
          const client = snapshot.field_proposals.find((item) => item.field_id === 'client');
          const project = snapshot.field_proposals.find((item) => item.field_id === 'project');
          assert.ok(client && project);
          client.stable_id = 'client_other';
          client.value = '其他客户';
          project.stable_id = 'project_other';
          project.value = '其他项目';
          snapshot.entities = snapshot.entities.filter((item) => !['client', 'project'].includes(item.entity_type));
          snapshot.entities.push(
            {
              entity_type: 'client',
              display_name: '其他客户',
              stable_id: 'client_other',
              resolution_status: 'resolved',
              candidate_ids: [],
            },
            {
              entity_type: 'project',
              display_name: '其他项目',
              stable_id: 'project_other',
              resolution_status: 'resolved',
              candidate_ids: [],
            },
          );
          break;
        }
        case 'DCCR-NEG-005':
          snapshot.evidence_refs[0].lifecycle = 'revoked';
          break;
        case 'DCCR-NEG-006':
          snapshot.evidence_refs[0].observed_at = '2026-07-21T13:00:00Z';
          break;
        case 'DCCR-NEG-007': {
          const owner = snapshot.field_proposals.find((item) => item.field_id === 'owner');
          assert.ok(owner);
          owner.value = '另一个人';
          break;
        }
        case 'DCCR-NEG-008':
          response.request_generation = 1;
          snapshot.request_generation = 1;
          break;
        case 'DCCR-NEG-009':
          request.requested_document_ids = ['doc_1', 'doc_not_allowed'];
          break;
        default:
          assert.fail(`未实现正式负向夹具：${fixture.case_id}`);
      }

      const result = consume(request, response);
      assert.ok(issueCodes(result).includes(fixture.expected_code), JSON.stringify(result.issues));
      assert.equal(result.canCommit, false);
      assert.equal(result.writeGate, 'locked');
      assert.ok(result.fields.every((field) => !field.canUseAsConfirmedDraftValue));
    });
  }
});

test('DCCR-R1-REL-POS-001 与 NEG-001..014 由功能消费器逐条失败关闭', async (t) => {
  const fixtureSet = JSON.parse(readFileSync(RELATION_NEGATIVE_FIXTURES, 'utf8')) as {
    fixture_set_id: string;
    database_writes_allowed: boolean;
    shared_dev_allowed: boolean;
    positive_case: { case_id: string };
    cases: RelationNegativeCase[];
  };
  assert.equal(fixtureSet.fixture_set_id, 'DCCR-R0-RELATION-EXT-FIXTURES-v0.1.0');
  assert.equal(fixtureSet.database_writes_allowed, false);
  assert.equal(fixtureSet.shared_dev_allowed, false);
  assert.equal(fixtureSet.positive_case.case_id, 'DCCR-R1-REL-POS-001');

  const positive = consume();
  assert.equal(positive.contextState, 'ready');
  assert.deepEqual(positive.relationAuditDiagnostics, []);
  assert.ok(positive.fields.every((field) => field.canUseAsConfirmedDraftValue));

  for (const fixture of fixtureSet.cases) {
    await t.test(`${fixture.case_id} -> ${fixture.expected_internal_code}`, () => {
      const request = makeRequest();
      const response = makeResponse();
      const snapshot = response.snapshot as DataCenterContextSnapshotV1;
      const receipt = response.authority_relation_receipts[0];
      switch (fixture.case_id) {
        case 'DCCR-R1-REL-NEG-001':
          receipt.relation.client_ref.stable_id = 'client_other';
          break;
        case 'DCCR-R1-REL-NEG-002':
          response.authority_relation_receipts = [];
          break;
        case 'DCCR-R1-REL-NEG-003':
          receipt.lifecycle_gate.relation_state_raw = 'revoked';
          receipt.lifecycle_gate.queryability_decision = 'deny';
          break;
        case 'DCCR-R1-REL-NEG-004':
          receipt.temporal.expires_at = '2026-07-21T11:44:59Z';
          break;
        case 'DCCR-R1-REL-NEG-005':
          receipt.request_binding.request_generation = 1;
          break;
        case 'DCCR-R1-REL-NEG-006': {
          const project = snapshot.entities.find((entity) => entity.entity_type === 'project');
          assert.ok(project);
          project.display_name = '另一个项目';
          break;
        }
        case 'DCCR-R1-REL-NEG-007': {
          const second = structuredClone(receipt);
          second.receipt_id = 'relation_receipt_other_parent';
          second.relation.relation_id = 'relation_project_xinsheng_client_other';
          second.relation.client_ref.stable_id = 'client_other';
          signReceipt(second);
          response.authority_relation_receipts.push(second);
          break;
        }
        case 'DCCR-R1-REL-NEG-008':
          (receipt.authority as unknown as { authority_role: string }).authority_role = 'projection';
          break;
        case 'DCCR-R1-REL-NEG-009':
          (receipt.relation.project_ref as unknown as { resource_type: string }).resource_type = 'event_line';
          break;
        case 'DCCR-R1-REL-NEG-010':
          receipt.scope_binding.organization_id = 'org_other';
          break;
        case 'DCCR-R1-REL-NEG-011':
          receipt.authority.authority_snapshot_version = 'relation_authority_v1';
          break;
        case 'DCCR-R1-REL-NEG-012':
          receipt.lifecycle_gate.relation_state_raw = 'revoked';
          receipt.lifecycle_gate.queryability_decision = 'deny';
          receipt.temporal.relation_effective_to = '2026-07-21T11:40:00Z';
          break;
        case 'DCCR-R1-REL-NEG-013': {
          const revoked = structuredClone(receipt);
          revoked.receipt_id = 'relation_receipt_revoked';
          revoked.lifecycle_gate.relation_state_raw = 'revoked';
          revoked.lifecycle_gate.queryability_decision = 'deny';
          revoked.decision = 'blocked';
          revoked.diagnostics = ['DCCR_REL_NOT_QUERYABLE'];
          signReceipt(revoked);
          response.authority_relation_receipts.push(revoked);
          break;
        }
        case 'DCCR-R1-REL-NEG-014':
          receipt.request_binding.function_contract_id = 'FC-WEEKLY-REVIEW-v1';
          break;
        default:
          assert.fail(`未实现关系负向夹具：${fixture.case_id}`);
      }
      response.authority_relation_receipts.forEach(signReceipt);
      const result = consume(request, response);
      assert.ok(
        result.relationAuditDiagnostics.includes(fixture.expected_internal_code as never),
        JSON.stringify(result.relationAuditDiagnostics),
      );
      assert.ok(issueCodes(result).includes(fixture.expected_outward_code));
      assert.equal(result.contextState, 'blocked');
      assert.equal(result.writeGate, 'locked');
      assert.equal(result.canCommit, false);
      assert.ok(result.fields.every((field) => !field.canUseAsConfirmedDraftValue));
    });
  }
});

test('缺少当前关系权威版本依赖时，即使回执看似完整也不能确认项目', () => {
  const result = consumeDataCenterContextResolverResponse(makeRequest(), makeResponse(), {
    now: RELATION_OPTIONS.now,
  });
  assert.deepEqual(result.relationAuditDiagnostics, ['DCCR_REL_DEPENDENCY_FAILED']);
  assert.equal(result.contextState, 'blocked');
  assert.equal(result.fields.find((field) => field.fieldId === 'project')?.canUseAsConfirmedDraftValue, false);
});

test('关系凭证即使重新计算哈希，也不能携带合同未声明的嵌套字段', () => {
  const response = makeResponse();
  const receipt = response.authority_relation_receipts[0];
  (receipt.request_binding as unknown as Record<string, unknown>).undeclared_field = 'must-fail-closed';
  signReceipt(receipt);
  const result = consume(makeRequest(), response);
  assert.deepEqual(result.relationAuditDiagnostics, ['DCCR_REL_RECEIPT_MALFORMED']);
  assert.equal(result.contractAccepted, false);
  assert.equal(result.contextState, 'blocked');
  assert.ok(result.fields.every((field) => !field.canUseAsConfirmedDraftValue));
});

test('DCCS 快照数组项畸形时整体 fail-closed 且不抛异常', () => {
  const cases: Array<[string, (snapshot: Record<string, unknown>) => void]> = [
    ['field_proposals:null', (snapshot) => { snapshot.field_proposals = [null]; }],
    ['entities:null', (snapshot) => { snapshot.entities = [null]; }],
    ['evidence_refs:empty-object', (snapshot) => { snapshot.evidence_refs = [{}]; }],
  ];

  for (const [caseId, mutate] of cases) {
    const snapshot = structuredClone(makeReadySnapshot()) as unknown as Record<string, unknown>;
    mutate(snapshot);
    const result = consumeDataCenterContextSnapshot(snapshot);
    assert.equal(result.contractAccepted, false, caseId);
    assert.equal(result.contextState, 'invalid', caseId);
    assert.equal(result.canCommit, false, caseId);
  }
});

test('关系生命周期原始状态 revoked 即使伪装 allow 和 verified 也必须失败', () => {
  const response = makeResponse();
  const receipt = response.authority_relation_receipts[0];
  receipt.lifecycle_gate.relation_state_raw = 'revoked';
  receipt.lifecycle_gate.queryability_decision = 'allow';
  receipt.decision = 'verified';
  receipt.diagnostics = [];
  signReceipt(receipt);

  const result = consume(makeRequest(), response);
  assert.ok(result.relationAuditDiagnostics.includes('DCCR_REL_NOT_QUERYABLE'));
  assert.ok(issueCodes(result).includes('PROJECT_CLIENT_RELATION_UNPROVEN'));
  assert.equal(result.contextState, 'blocked');
  assert.equal(result.canCommit, false);
  assert.ok(result.fields.every((field) => !field.canUseAsConfirmedDraftValue));
});

test('响应信封不能用不同请求、追踪或状态覆盖当前界面', () => {
  const request = makeRequest();
  const response = makeResponse();
  response.trace_id = 'trace_other';
  const identityMismatch = consume(request, response);
  assert.equal(identityMismatch.contractAccepted, false);
  assert.ok(identityMismatch.issues.some((issue) => issue.code === 'RESPONSE_REQUEST_MISMATCH'));

  const stateMismatch = makeResponse();
  stateMismatch.state = 'blocked';
  const result = consume(makeRequest(), stateMismatch);
  assert.equal(result.contractAccepted, false);
  assert.ok(result.issues.some((issue) => issue.code === 'RESPONSE_STATE_MISMATCH'));
});
