/**
 * DCCR-R0 / DCCS-v1.0.0 应用侧只读消费器。
 *
 * 这里不请求 resolver、不扫描数据库、不按名称解析实体，也不产生业务写入。
 * 它只消费数据库架构主笔冻结的请求/响应/任务剖面，并独立执行 fail-closed 校验。
 */

export const DCCR_R0_MANIFEST_SHA256 = '14b210eb202bd61dfd350d3a29d0253f35ca6e0f3cdb0f1965b5fb67c0abb62b';
export const DCCR_RELATION_EXTENSION_MANIFEST_SHA256 = '669b641c8fe895ae77c6ef7d07f8c86ef4283aab13d7f51d6100f94d787e99ec';
export const TASK_DOMAIN_USER_DECISIONS_MANIFEST_SHA256 = 'c787211e79a1f9718dff92e1a2f1d859893ae4c4fb5fe9d1fc0dc4ec59844e00';
export const DCCR_REQUEST_CONTRACT_ID = 'DCCR-REQUEST-v0.1.0';
export const DCCR_RESPONSE_CONTRACT_ID = 'DCCR-RESPONSE-v0.2.0';
export const DCCR_PROJECT_CLIENT_RECEIPT_CONTRACT_ID = 'DCCR-PROJECT-CLIENT-AUTHORITY-RECEIPT-v0.1.0';
export const DCCS_CONTRACT_ID = 'DCCS-v1.0.0';
export const SMART_TASK_FUNCTION_CONTRACT_ID = 'FC-TASK-AI-ENRICH-v1';

export const SMART_TASK_FIELD_IDS = [
  'title',
  'background',
  'owner',
  'collaborators',
  'start_date',
  'deadline',
  'priority',
  'client',
  'project',
  'event_line',
  'department_plan',
  'source_material',
] as const;

export type SmartTaskFieldId = typeof SMART_TASK_FIELD_IDS[number];
export type DataCenterContextState = 'loading' | 'ready' | 'empty' | 'blocked' | 'failed';
export type DataCenterFieldBasis = 'source_text' | 'data_center' | 'user_edit' | 'unknown';
export type DataCenterConfirmationStatus = 'unknown' | 'proposed' | 'confirmed' | 'rejected';
export type DataCenterResolutionStatus = 'resolved' | 'ambiguous' | 'unresolved' | 'forbidden';
export type DataCenterEvidenceLifecycle = 'active' | 'superseded' | 'revoked' | 'deleted';

export type SmartTaskCanonicalField =
  | 'title'
  | 'background'
  | 'ownerName'
  | 'collaboratorNames'
  | 'startDate'
  | 'dueDate'
  | 'priority'
  | 'clientName'
  | 'projectName'
  | 'eventLineName'
  | 'departmentPlanName'
  | 'sourceMaterial';

export interface DataCenterContextScopeReceipt {
  organization_id: string | null;
  sandbox_id: string;
  viewer_id: string;
  client_id: string | null;
  project_id: string | null;
  event_line_id: string | null;
  viewer_surfaces: string[];
  viewer_capabilities: string[];
  permission_version: string;
  corpus_version: string;
  knowledge_cutoff: string;
}

export interface DataCenterContextEntity {
  entity_type: 'organization' | 'sandbox' | 'client' | 'project' | 'event_line' | 'member' | 'document';
  display_name: string;
  stable_id: string | null;
  resolution_status: DataCenterResolutionStatus;
  candidate_ids: string[];
}

export interface DataCenterContextEvidenceRef {
  evidence_ref_id: string;
  authority: 'candidate' | 'verified';
  source_type: 'source_document' | 'atomic_fact' | 'project_story' | 'user_input' | 'operation_receipt';
  source_id: string;
  source_version: string;
  content_hash: string;
  lifecycle: DataCenterEvidenceLifecycle;
  acl_receipt_id: string;
  observed_at: string;
}

export interface DataCenterContextFieldProposal {
  field_id: string;
  value: unknown;
  basis: DataCenterFieldBasis;
  confidence: number;
  confirmation_status: DataCenterConfirmationStatus;
  stable_id: string | null;
  evidence_ref_ids: string[];
}

export interface DataCenterContextSnapshotV1 {
  contract_id: 'DCCS-v1.0.0';
  function_contract_id: string;
  request_id: string;
  trace_id: string;
  request_generation: number;
  purpose: 'read_only_enrichment';
  scope_receipt: DataCenterContextScopeReceipt;
  allowed_document_ids: string[];
  context_state: DataCenterContextState;
  entities: DataCenterContextEntity[];
  evidence_refs: DataCenterContextEvidenceRef[];
  field_proposals: DataCenterContextFieldProposal[];
  snapshot_version: string;
  created_at: string;
  stale_reason?: string | null;
  replaces_snapshot_version?: string | null;
}

export interface DataCenterContextResolverRequestV0 {
  contract_id: 'DCCR-REQUEST-v0.1.0';
  function_contract_id: 'FC-TASK-AI-ENRICH-v1';
  request_id: string;
  trace_id: string;
  request_generation: number;
  purpose: 'read_only_enrichment';
  selection_mode: 'automatic' | 'prefer_selected' | 'strict_selected';
  requested_scope: {
    client_id: string | null;
    project_id: string | null;
    event_line_id: string | null;
  };
  requested_document_ids: string[];
  requested_fields: SmartTaskFieldId[];
  knowledge_cutoff: string;
  source_text_hash?: string | null;
  stable_id_hints?: Array<{
    entity_type: 'client' | 'project' | 'event_line' | 'member' | 'document';
    stable_id: string;
    basis: 'user_selected' | 'source_text' | 'existing_draft';
  }>;
}

export type DataCenterContractDecisionCode =
  | 'TASK_OWNER_MISSING'
  | 'CANONICAL_FIELD_COLLISION'
  | 'ENTITY_AMBIGUOUS'
  | 'ENTITY_DISPLAY_MISMATCH'
  | 'CLIENT_SCOPE_MISMATCH'
  | 'PROJECT_SCOPE_MISMATCH'
  | 'PROJECT_CLIENT_RELATION_UNPROVEN'
  | 'DOCUMENT_OUTSIDE_SCOPE'
  | 'SOURCE_NOT_ACTIVE'
  | 'KNOWLEDGE_CUTOFF_VIOLATION'
  | 'REQUEST_GENERATION_STALE'
  | 'PERMISSION_VERSION_STALE'
  | 'CORPUS_VERSION_STALE'
  | 'DEPENDENCY_FAILED';

export interface ProjectClientAuthorityReceiptV0 {
  contract_id: 'DCCR-PROJECT-CLIENT-AUTHORITY-RECEIPT-v0.1.0';
  receipt_id: string;
  request_binding: {
    request_id: string;
    trace_id: string;
    request_generation: number;
    function_contract_id: string;
    purpose: 'read_only_enrichment';
    snapshot_version: string;
  };
  relation: {
    relation_type: 'project_belongs_to_client';
    relation_id: string;
    relation_version: string;
    project_ref: { resource_type: 'project'; stable_id: string };
    client_ref: { resource_type: 'client'; stable_id: string };
  };
  scope_binding: {
    organization_id: string | null;
    sandbox_id: string;
    viewer_id: string;
  };
  authority: {
    issuer_id: string;
    authority_role: 'final_authority';
    authority_contract_id: string;
    authority_snapshot_version: string;
    lifecycle_policy_version: string;
    permission_policy_version: string;
    corpus_version: string;
  };
  lifecycle_gate: {
    project_state_raw: string;
    client_state_raw: string;
    relation_state_raw: string;
    queryability_decision: 'allow' | 'deny' | 'unknown';
    evaluated_at: string;
  };
  acl_gate: {
    acl_receipt_id: string;
    permission_version: string;
    viewer_surface_id: string;
    required_capability_id: string;
    acl_decision: 'allow' | 'deny' | 'unknown';
    evaluated_at: string;
    expires_at: string;
  };
  temporal: {
    knowledge_cutoff: string;
    relation_effective_from: string;
    relation_effective_to: string | null;
    relation_observed_at: string;
    issued_at: string;
    expires_at: string;
  };
  evidence_refs: Array<{
    evidence_ref_id: string;
    authority_type: 'authority_event';
    source_id: string;
    source_version: string;
    content_hash: string;
    scope_digest: string;
    lifecycle_decision: 'active' | 'superseded' | 'revoked' | 'deleted' | 'unknown';
    queryability_decision: 'allow' | 'deny' | 'unknown';
    observed_at: string;
  }>;
  decision: 'verified' | 'blocked' | 'failed';
  diagnostics: string[];
  receipt_payload_sha256: string;
}

export interface DataCenterContextResolverResponseV0 {
  contract_id: 'DCCR-RESPONSE-v0.2.0';
  request_id: string;
  trace_id: string;
  request_generation: number;
  state: DataCenterContextState;
  snapshot: DataCenterContextSnapshotV1 | null;
  authority_relation_receipts: ProjectClientAuthorityReceiptV0[];
  decisions: Array<{
    code: DataCenterContractDecisionCode;
    message_zh: string;
    field_id: string | null;
    safe_ref: string | null;
  }>;
  retryable: boolean;
  created_at: string;
}

export type DataCenterInternalIssueCode =
  | 'INVALID_CONTRACT'
  | 'INVALID_TASK_PROFILE'
  | 'FUNCTION_CONTRACT_MISMATCH'
  | 'RESPONSE_REQUEST_MISMATCH'
  | 'RESPONSE_STATE_MISMATCH'
  | 'ORGANIZATION_SCOPE_MISSING'
  | 'SURFACE_FORBIDDEN'
  | 'CAPABILITY_FORBIDDEN'
  | 'SNAPSHOT_STALE'
  | 'DUPLICATE_IDENTIFIER'
  | 'UNKNOWN_FIELD'
  | 'MISSING_EVIDENCE'
  | 'EVIDENCE_NOT_VERIFIED'
  | 'STABLE_ID_MISSING'
  | 'ENTITY_UNRESOLVED';

export type DataCenterRelationAuditCode =
  | 'DCCR_REL_CONTRACT_UNSUPPORTED'
  | 'DCCR_REL_RECEIPT_MALFORMED'
  | 'DCCR_REL_REQUEST_MISMATCH'
  | 'DCCR_REL_GENERATION_STALE'
  | 'DCCR_REL_NOT_YET_VALID'
  | 'DCCR_REL_EXPIRED'
  | 'DCCR_REL_TYPED_ID_INVALID'
  | 'DCCR_REL_SCOPE_MISSING'
  | 'DCCR_REL_SCOPE_MISMATCH'
  | 'DCCR_REL_AUTHORITY_VERSION_STALE'
  | 'DCCR_REL_EVIDENCE_MISSING'
  | 'DCCR_REL_EVIDENCE_MISMATCH'
  | 'DCCR_REL_NOT_QUERYABLE'
  | 'DCCR_REL_ACL_DENIED'
  | 'DCCR_REL_ACL_UNKNOWN'
  | 'DCCR_REL_PERMISSION_VERSION_STALE'
  | 'DCCR_REL_CAPABILITY_MISMATCH'
  | 'KNOWLEDGE_CUTOFF_VIOLATION'
  | 'DCCR_REL_DEPENDENCY_FAILED'
  | 'DCCR_REL_INTEGRITY_FAILED'
  | 'PROJECT_MULTI_PARENT_CONFLICT'
  | 'ENTITY_DISPLAY_MISMATCH';

export type DataCenterContextIssueCode = DataCenterContractDecisionCode | DataCenterInternalIssueCode;
export type DataCenterDiagnosticState = 'confirmed' | 'candidate' | 'blocked' | 'rejected' | 'invalid';

export interface DataCenterContextIssue {
  code: DataCenterContextIssueCode;
  message: string;
  fieldId?: string;
}

export interface DataCenterFieldDiagnostic {
  fieldId: string;
  canonicalField: SmartTaskCanonicalField | null;
  label: string;
  value: unknown;
  basis: DataCenterFieldBasis;
  confidence: number;
  confirmationStatus: DataCenterConfirmationStatus;
  stableId: string | null;
  evidenceRefIds: string[];
  diagnosticState: DataCenterDiagnosticState;
  canUseAsConfirmedDraftValue: boolean;
  issues: DataCenterContextIssue[];
}

export interface DataCenterContextConsumerResult {
  contractAccepted: boolean;
  contractManifestSha256: typeof DCCR_RELATION_EXTENSION_MANIFEST_SHA256;
  contextState: DataCenterContextState | 'invalid';
  writeGate: 'locked';
  canCommit: false;
  isStale: boolean;
  snapshotVersion: string | null;
  knowledgeCutoff: string | null;
  fields: DataCenterFieldDiagnostic[];
  issues: DataCenterContextIssue[];
  /** 只供受控审计与机械测试，不得直接渲染到前台。 */
  relationAuditDiagnostics: DataCenterRelationAuditCode[];
}

export interface ConsumeDataCenterContextOptions {
  expectedFunctionContractId?: string;
  expectedRequestGeneration?: number;
  requiredSurface?: string;
  requiredCapability?: string;
  requestedScope?: DataCenterContextResolverRequestV0['requested_scope'];
  requestedDocumentIds?: string[];
  expectedKnowledgeCutoff?: string;
}

export interface ConsumeDataCenterResolverOptions {
  now?: string;
  expectedAuthoritySnapshotVersion?: string;
  expectedLifecyclePolicyVersion?: string;
  expectedPermissionPolicyVersion?: string;
  requiredSurface?: string;
  requiredCapability?: string;
}

const FIELD_MAP: Record<string, { canonical: SmartTaskCanonicalField; label: string }> = {
  title: { canonical: 'title', label: '标题' },
  background: { canonical: 'background', label: '任务背景' },
  owner: { canonical: 'ownerName', label: '负责人' },
  collaborators: { canonical: 'collaboratorNames', label: '协作者' },
  start_date: { canonical: 'startDate', label: '开始日期' },
  deadline: { canonical: 'dueDate', label: '截止日期' },
  priority: { canonical: 'priority', label: '优先级' },
  client: { canonical: 'clientName', label: '客户' },
  project: { canonical: 'projectName', label: '项目' },
  event_line: { canonical: 'eventLineName', label: '事件线' },
  department_plan: { canonical: 'departmentPlanName', label: '部门计划' },
  source_material: { canonical: 'sourceMaterial', label: '来源材料' },
};

const LEGACY_FIELD_MAP: Record<string, SmartTaskCanonicalField> = {
  task_background: 'background',
  due_date: 'dueDate',
};

const ENTITY_TYPE_BY_FIELD: Partial<Record<SmartTaskCanonicalField, DataCenterContextEntity['entity_type']>> = {
  ownerName: 'member',
  clientName: 'client',
  projectName: 'project',
  eventLineName: 'event_line',
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function hasDuplicate(values: string[]): boolean {
  return new Set(values).size !== values.length;
}

function normalizeDisplayName(value: unknown): string {
  return typeof value === 'string' ? value.trim().toLocaleLowerCase().replace(/\s+/g, '') : '';
}

function isValidDateTime(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0 && Number.isFinite(Date.parse(value));
}

function globalIssue(code: DataCenterContextIssueCode, message: string): DataCenterContextIssue {
  return { code, message };
}

function fieldIssue(code: DataCenterContextIssueCode, message: string, fieldId: string): DataCenterContextIssue {
  return { code, message, fieldId };
}

function invalidResult(message = '上下文响应不符合冻结合同，已拒绝使用。'): DataCenterContextConsumerResult {
  return {
    contractAccepted: false,
    contractManifestSha256: DCCR_RELATION_EXTENSION_MANIFEST_SHA256,
    contextState: 'invalid',
    writeGate: 'locked',
    canCommit: false,
    isStale: true,
    snapshotVersion: null,
    knowledgeCutoff: null,
    fields: [],
    issues: [globalIssue('INVALID_CONTRACT', message)],
    relationAuditDiagnostics: [],
  };
}

function findProposal(
  snapshot: DataCenterContextSnapshotV1,
  fieldId: SmartTaskFieldId,
): DataCenterContextFieldProposal | undefined {
  return snapshot.field_proposals.find((proposal) => proposal.field_id === fieldId);
}

function validateTaskProfile(snapshot: DataCenterContextSnapshotV1): DataCenterContextIssue[] {
  const issues: DataCenterContextIssue[] = [];
  const fieldIds = snapshot.field_proposals.map((proposal) => proposal.field_id);
  const canonicalSlots = fieldIds.map((fieldId) => (
    FIELD_MAP[fieldId]?.canonical || LEGACY_FIELD_MAP[fieldId] || null
  )).filter(Boolean) as SmartTaskCanonicalField[];
  if (hasDuplicate(canonicalSlots)) {
    issues.push(globalIssue('CANONICAL_FIELD_COLLISION', '多个字段撞入同一规范槽位，禁止按数组顺序覆盖。'));
  }
  const strictFieldSet = (
    fieldIds.length === SMART_TASK_FIELD_IDS.length
    && SMART_TASK_FIELD_IDS.every((fieldId) => fieldIds.filter((value) => value === fieldId).length === 1)
  );
  if (!strictFieldSet) {
    issues.push(globalIssue('INVALID_TASK_PROFILE', '智能任务必须恰好返回十二个规范字段，未知值也不能省略。'));
  }
  return issues;
}

function scopeMismatchIssues(
  snapshot: DataCenterContextSnapshotV1,
  requestedScope?: DataCenterContextResolverRequestV0['requested_scope'],
): DataCenterContextIssue[] {
  const issues: DataCenterContextIssue[] = [];
  const receipt = snapshot.scope_receipt;
  const client = findProposal(snapshot, 'client');
  const project = findProposal(snapshot, 'project');
  const eventLine = findProposal(snapshot, 'event_line');
  if (
    (requestedScope?.client_id && requestedScope.client_id !== receipt.client_id)
    || (client?.stable_id && client.stable_id !== receipt.client_id)
  ) {
    issues.push(fieldIssue('CLIENT_SCOPE_MISMATCH', '客户稳定编号与本次权威范围回执不一致。', 'client'));
  }
  if (
    (requestedScope?.project_id && requestedScope.project_id !== receipt.project_id)
    || (project?.stable_id && project.stable_id !== receipt.project_id)
  ) {
    issues.push(fieldIssue('PROJECT_SCOPE_MISMATCH', '项目稳定编号与本次权威范围回执不一致。', 'project'));
  }
  if (eventLine?.stable_id && eventLine.stable_id !== receipt.event_line_id) {
    issues.push(fieldIssue('PROJECT_SCOPE_MISMATCH', '事件线稳定编号与本次权威范围回执不一致。', 'event_line'));
  }
  if (
    client?.stable_id
    && project?.stable_id
    && (
      !receipt.client_id
      || !receipt.project_id
      || client.stable_id !== receipt.client_id
      || project.stable_id !== receipt.project_id
      || (requestedScope?.client_id && requestedScope.client_id !== receipt.client_id)
      || (requestedScope?.project_id && requestedScope.project_id !== receipt.project_id)
    )
  ) {
    issues.push(fieldIssue(
      'PROJECT_CLIENT_RELATION_UNPROVEN',
      '当前范围回执不能证明该项目属于该客户，禁止把客户与项目混为一项。',
      'project',
    ));
  }
  return issues;
}

function canonicalJson(value: unknown): string {
  if (value === null || typeof value !== 'object') return JSON.stringify(value) ?? 'null';
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  const record = value as Record<string, unknown>;
  return `{${Object.keys(record).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(record[key])}`).join(',')}}`;
}

function sha256Hex(value: string): string {
  const bytes = new TextEncoder().encode(value);
  const bitLength = bytes.length * 8;
  const paddedLength = Math.ceil((bytes.length + 9) / 64) * 64;
  const padded = new Uint8Array(paddedLength);
  padded.set(bytes);
  padded[bytes.length] = 0x80;
  const tail = new DataView(padded.buffer);
  tail.setUint32(paddedLength - 8, Math.floor(bitLength / 0x100000000));
  tail.setUint32(paddedLength - 4, bitLength >>> 0);
  const constants = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ];
  const words = new Uint32Array(64);
  const state = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  const rotateRight = (word: number, shift: number) => (word >>> shift) | (word << (32 - shift));
  for (let offset = 0; offset < padded.length; offset += 64) {
    for (let index = 0; index < 16; index += 1) words[index] = tail.getUint32(offset + index * 4);
    for (let index = 16; index < 64; index += 1) {
      const s0 = rotateRight(words[index - 15], 7) ^ rotateRight(words[index - 15], 18) ^ (words[index - 15] >>> 3);
      const s1 = rotateRight(words[index - 2], 17) ^ rotateRight(words[index - 2], 19) ^ (words[index - 2] >>> 10);
      words[index] = (words[index - 16] + s0 + words[index - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, h] = state;
    for (let index = 0; index < 64; index += 1) {
      const s1 = rotateRight(e, 6) ^ rotateRight(e, 11) ^ rotateRight(e, 25);
      const choose = (e & f) ^ (~e & g);
      const first = (h + s1 + choose + constants[index] + words[index]) >>> 0;
      const s0 = rotateRight(a, 2) ^ rotateRight(a, 13) ^ rotateRight(a, 22);
      const majority = (a & b) ^ (a & c) ^ (b & c);
      const second = (s0 + majority) >>> 0;
      h = g; g = f; f = e; e = (d + first) >>> 0; d = c; c = b; b = a; a = (first + second) >>> 0;
    }
    state[0] = (state[0] + a) >>> 0; state[1] = (state[1] + b) >>> 0;
    state[2] = (state[2] + c) >>> 0; state[3] = (state[3] + d) >>> 0;
    state[4] = (state[4] + e) >>> 0; state[5] = (state[5] + f) >>> 0;
    state[6] = (state[6] + g) >>> 0; state[7] = (state[7] + h) >>> 0;
  }
  return Array.from(state).map((word) => word.toString(16).padStart(8, '0')).join('');
}

function receiptPayloadHash(receipt: Record<string, unknown>): string {
  const material = { ...receipt };
  delete material.receipt_payload_sha256;
  return sha256Hex(canonicalJson(material));
}

function hasExactKeys(value: Record<string, unknown>, keys: string[]): boolean {
  const actual = Object.keys(value).sort();
  return actual.length === keys.length && keys.slice().sort().every((key, index) => actual[index] === key);
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0;
}

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === 'string');
}

function snapshotShapeValid(input: Record<string, unknown>): input is Record<string, unknown> & DataCenterContextSnapshotV1 {
  const scope = input.scope_receipt;
  if (!isRecord(scope)) return false;
  if (
    !(scope.organization_id === null || typeof scope.organization_id === 'string')
    || !(scope.client_id === null || typeof scope.client_id === 'string')
    || !(scope.project_id === null || typeof scope.project_id === 'string')
    || !(scope.event_line_id === null || typeof scope.event_line_id === 'string')
    || !isNonEmptyString(scope.sandbox_id)
    || !isNonEmptyString(scope.viewer_id)
    || !isStringArray(scope.viewer_surfaces)
    || !isStringArray(scope.viewer_capabilities)
    || !isNonEmptyString(scope.permission_version)
    || !isNonEmptyString(scope.corpus_version)
    || !isNonEmptyString(scope.knowledge_cutoff)
  ) return false;
  if (!isStringArray(input.allowed_document_ids)) return false;
  if (!Array.isArray(input.entities) || !Array.isArray(input.evidence_refs) || !Array.isArray(input.field_proposals)) return false;

  const entitiesValid = input.entities.every((entity) => (
    isRecord(entity)
    && ['organization', 'sandbox', 'client', 'project', 'event_line', 'member', 'document'].includes(String(entity.entity_type))
    && typeof entity.display_name === 'string'
    && (entity.stable_id === null || typeof entity.stable_id === 'string')
    && ['resolved', 'ambiguous', 'unresolved', 'forbidden'].includes(String(entity.resolution_status))
    && isStringArray(entity.candidate_ids)
  ));
  const evidenceValid = input.evidence_refs.every((evidence) => (
    isRecord(evidence)
    && isNonEmptyString(evidence.evidence_ref_id)
    && ['candidate', 'verified'].includes(String(evidence.authority))
    && ['source_document', 'atomic_fact', 'project_story', 'user_input', 'operation_receipt'].includes(String(evidence.source_type))
    && isNonEmptyString(evidence.source_id)
    && isNonEmptyString(evidence.source_version)
    && isNonEmptyString(evidence.content_hash)
    && ['active', 'superseded', 'revoked', 'deleted'].includes(String(evidence.lifecycle))
    && isNonEmptyString(evidence.acl_receipt_id)
    && isNonEmptyString(evidence.observed_at)
  ));
  const proposalsValid = input.field_proposals.every((proposal) => (
    isRecord(proposal)
    && isNonEmptyString(proposal.field_id)
    && ['source_text', 'data_center', 'user_edit', 'unknown'].includes(String(proposal.basis))
    && typeof proposal.confidence === 'number'
    && Number.isFinite(proposal.confidence)
    && ['unknown', 'proposed', 'confirmed', 'rejected'].includes(String(proposal.confirmation_status))
    && (proposal.stable_id === null || typeof proposal.stable_id === 'string')
    && isStringArray(proposal.evidence_ref_ids)
  ));
  return entitiesValid && evidenceValid && proposalsValid;
}

function lifecycleGateAllowsQuery(rawState: unknown, queryabilityDecision: unknown): boolean {
  if (queryabilityDecision !== 'allow') return false;
  const state = String(rawState).toLowerCase();
  return ['active', 'current'].includes(state);
}

function resolverDecisionShapeValid(input: unknown): input is DataCenterContextResolverResponseV0['decisions'][number] {
  return isRecord(input)
    && typeof input.code === 'string'
    && typeof input.message_zh === 'string'
    && (input.field_id === null || typeof input.field_id === 'string')
    && (input.safe_ref === null || typeof input.safe_ref === 'string');
}

function relationReceiptShapeValid(input: unknown): input is ProjectClientAuthorityReceiptV0 {
  if (!isRecord(input) || !hasExactKeys(input, [
    'contract_id', 'receipt_id', 'request_binding', 'relation', 'scope_binding', 'authority',
    'lifecycle_gate', 'acl_gate', 'temporal', 'evidence_refs', 'decision', 'diagnostics', 'receipt_payload_sha256',
  ])) return false;
  const records = ['request_binding', 'relation', 'scope_binding', 'authority', 'lifecycle_gate', 'acl_gate', 'temporal'];
  if (records.some((key) => !isRecord(input[key]))) return false;
  if (!Array.isArray(input.evidence_refs) || !Array.isArray(input.diagnostics)) return false;
  const requestBinding = input.request_binding as Record<string, unknown>;
  const relation = input.relation as Record<string, unknown>;
  const scope = input.scope_binding as Record<string, unknown>;
  const authority = input.authority as Record<string, unknown>;
  const lifecycle = input.lifecycle_gate as Record<string, unknown>;
  const acl = input.acl_gate as Record<string, unknown>;
  const temporal = input.temporal as Record<string, unknown>;
  if (
    !hasExactKeys(requestBinding, ['request_id', 'trace_id', 'request_generation', 'function_contract_id', 'purpose', 'snapshot_version'])
    || !hasExactKeys(relation, ['relation_type', 'relation_id', 'relation_version', 'project_ref', 'client_ref'])
    || !hasExactKeys(scope, ['organization_id', 'sandbox_id', 'viewer_id'])
    || !hasExactKeys(authority, ['issuer_id', 'authority_role', 'authority_contract_id', 'authority_snapshot_version', 'lifecycle_policy_version', 'permission_policy_version', 'corpus_version'])
    || !hasExactKeys(lifecycle, ['project_state_raw', 'client_state_raw', 'relation_state_raw', 'queryability_decision', 'evaluated_at'])
    || !hasExactKeys(acl, ['acl_receipt_id', 'permission_version', 'viewer_surface_id', 'required_capability_id', 'acl_decision', 'evaluated_at', 'expires_at'])
    || !hasExactKeys(temporal, ['knowledge_cutoff', 'relation_effective_from', 'relation_effective_to', 'relation_observed_at', 'issued_at', 'expires_at'])
    || !isRecord(relation.project_ref)
    || !isRecord(relation.client_ref)
    || !hasExactKeys(relation.project_ref, ['resource_type', 'stable_id'])
    || !hasExactKeys(relation.client_ref, ['resource_type', 'stable_id'])
  ) return false;
  const evidenceValid = input.evidence_refs.length > 0
    && input.evidence_refs.length <= 20
    && input.evidence_refs.every((item) => (
      isRecord(item)
      && hasExactKeys(item, [
        'evidence_ref_id', 'authority_type', 'source_id', 'source_version', 'content_hash',
        'scope_digest', 'lifecycle_decision', 'queryability_decision', 'observed_at',
      ])
      && isNonEmptyString(item.evidence_ref_id)
      && item.authority_type === 'authority_event'
      && isNonEmptyString(item.source_id)
      && isNonEmptyString(item.source_version)
      && typeof item.content_hash === 'string'
      && typeof item.scope_digest === 'string'
      && ['active', 'superseded', 'revoked', 'deleted', 'unknown'].includes(String(item.lifecycle_decision))
      && ['allow', 'deny', 'unknown'].includes(String(item.queryability_decision))
      && typeof item.observed_at === 'string'
    ));
  return input.contract_id === DCCR_PROJECT_CLIENT_RECEIPT_CONTRACT_ID
    && isNonEmptyString(input.receipt_id)
    && input.receipt_id.length <= 128
    && isNonEmptyString(requestBinding.request_id)
    && requestBinding.request_id.length <= 128
    && isNonEmptyString(requestBinding.trace_id)
    && requestBinding.trace_id.length <= 128
    && Number.isInteger(requestBinding.request_generation)
    && Number(requestBinding.request_generation) >= 1
    && isNonEmptyString(requestBinding.function_contract_id)
    && requestBinding.purpose === 'read_only_enrichment'
    && isNonEmptyString(requestBinding.snapshot_version)
    && relation.relation_type === 'project_belongs_to_client'
    && isNonEmptyString(relation.relation_id)
    && relation.relation_id.length <= 128
    && isNonEmptyString(relation.relation_version)
    && relation.project_ref.resource_type === 'project'
    && isNonEmptyString(relation.project_ref.stable_id)
    && relation.client_ref.resource_type === 'client'
    && isNonEmptyString(relation.client_ref.stable_id)
    && (scope.organization_id === null || typeof scope.organization_id === 'string')
    && isNonEmptyString(scope.sandbox_id)
    && isNonEmptyString(scope.viewer_id)
    && isNonEmptyString(authority.issuer_id)
    && authority.authority_role === 'final_authority'
    && ['authority_contract_id', 'authority_snapshot_version', 'lifecycle_policy_version', 'permission_policy_version', 'corpus_version']
      .every((key) => isNonEmptyString(authority[key]))
    && ['project_state_raw', 'client_state_raw', 'relation_state_raw'].every((key) => isNonEmptyString(lifecycle[key]))
    && ['allow', 'deny', 'unknown'].includes(String(lifecycle.queryability_decision))
    && typeof lifecycle.evaluated_at === 'string'
    && ['acl_receipt_id', 'permission_version', 'viewer_surface_id', 'required_capability_id'].every((key) => isNonEmptyString(acl[key]))
    && ['allow', 'deny', 'unknown'].includes(String(acl.acl_decision))
    && typeof acl.evaluated_at === 'string'
    && typeof acl.expires_at === 'string'
    && ['knowledge_cutoff', 'relation_effective_from', 'relation_observed_at', 'issued_at', 'expires_at']
      .every((key) => typeof temporal[key] === 'string')
    && (temporal.relation_effective_to === null || typeof temporal.relation_effective_to === 'string')
    && evidenceValid
    && input.diagnostics.length <= 50
    && input.diagnostics.every((item) => typeof item === 'string')
    && ['verified', 'blocked', 'failed'].includes(String(input.decision))
    && /^[a-f0-9]{64}$/.test(String(input.receipt_payload_sha256));
}

function relationReceiptAudit(
  request: DataCenterContextResolverRequestV0,
  snapshot: DataCenterContextSnapshotV1,
  receiptsInput: unknown[],
  options: ConsumeDataCenterResolverOptions,
): DataCenterRelationAuditCode | null {
  const projectId = snapshot.scope_receipt.project_id;
  const clientId = snapshot.scope_receipt.client_id;
  if (!projectId) return null;
  if (!clientId || receiptsInput.length === 0) return 'DCCR_REL_EVIDENCE_MISSING';
  if (receiptsInput.length !== 1) {
    const typed = receiptsInput.filter(isRecord);
    const parentIds = new Set(typed.map((item) => {
      const relation = isRecord(item.relation) ? item.relation : null;
      const client = relation && isRecord(relation.client_ref) ? relation.client_ref : null;
      return typeof client?.stable_id === 'string' ? client.stable_id : '';
    }).filter(Boolean));
    return parentIds.size > 1 ? 'PROJECT_MULTI_PARENT_CONFLICT' : 'DCCR_REL_INTEGRITY_FAILED';
  }
  const raw = receiptsInput[0];
  if (!isRecord(raw)) return 'DCCR_REL_RECEIPT_MALFORMED';
  if (raw.contract_id !== DCCR_PROJECT_CLIENT_RECEIPT_CONTRACT_ID) return 'DCCR_REL_CONTRACT_UNSUPPORTED';
  const relationRaw = isRecord(raw.relation) ? raw.relation : null;
  const projectRaw = relationRaw && isRecord(relationRaw.project_ref) ? relationRaw.project_ref : null;
  const clientRaw = relationRaw && isRecord(relationRaw.client_ref) ? relationRaw.client_ref : null;
  if (projectRaw?.resource_type !== 'project' || clientRaw?.resource_type !== 'client') return 'DCCR_REL_TYPED_ID_INVALID';
  const authorityRaw = isRecord(raw.authority) ? raw.authority : null;
  if (authorityRaw?.authority_role !== 'final_authority') return 'DCCR_REL_INTEGRITY_FAILED';
  if (!relationReceiptShapeValid(raw)) return 'DCCR_REL_RECEIPT_MALFORMED';
  const receipt = raw;
  if (receipt.receipt_payload_sha256 !== receiptPayloadHash(receipt as unknown as Record<string, unknown>)) {
    return 'DCCR_REL_INTEGRITY_FAILED';
  }
  const binding = receipt.request_binding;
  if (binding.request_generation !== request.request_generation) return 'DCCR_REL_GENERATION_STALE';
  if (
    binding.request_id !== request.request_id
    || binding.trace_id !== request.trace_id
    || binding.function_contract_id !== request.function_contract_id
    || binding.purpose !== request.purpose
    || binding.snapshot_version !== snapshot.snapshot_version
  ) return 'DCCR_REL_REQUEST_MISMATCH';
  const nowValue = options.now || new Date().toISOString();
  if (![nowValue, receipt.temporal.issued_at, receipt.temporal.expires_at, receipt.acl_gate.expires_at].every(isValidDateTime)) {
    return 'DCCR_REL_RECEIPT_MALFORMED';
  }
  const now = Date.parse(nowValue);
  if (Date.parse(receipt.temporal.issued_at) > now) return 'DCCR_REL_NOT_YET_VALID';
  if (Date.parse(receipt.temporal.expires_at) <= now || Date.parse(receipt.acl_gate.expires_at) <= now) return 'DCCR_REL_EXPIRED';
  const scope = receipt.scope_binding;
  if (!scope.organization_id || !scope.sandbox_id || !scope.viewer_id) return 'DCCR_REL_SCOPE_MISSING';
  if (
    scope.organization_id !== snapshot.scope_receipt.organization_id
    || scope.sandbox_id !== snapshot.scope_receipt.sandbox_id
    || scope.viewer_id !== snapshot.scope_receipt.viewer_id
  ) return 'DCCR_REL_SCOPE_MISMATCH';
  if (receipt.relation.project_ref.stable_id !== projectId || receipt.relation.client_ref.stable_id !== clientId) {
    return 'DCCR_REL_EVIDENCE_MISMATCH';
  }
  if (request.requested_scope.project_id !== projectId || request.requested_scope.client_id !== clientId) {
    return 'DCCR_REL_SCOPE_MISMATCH';
  }
  if (
    !options.expectedAuthoritySnapshotVersion
    || !options.expectedLifecyclePolicyVersion
    || !options.expectedPermissionPolicyVersion
  ) return 'DCCR_REL_DEPENDENCY_FAILED';
  if (
    receipt.authority.authority_snapshot_version !== options.expectedAuthoritySnapshotVersion
    || receipt.authority.lifecycle_policy_version !== options.expectedLifecyclePolicyVersion
    || receipt.authority.permission_policy_version !== options.expectedPermissionPolicyVersion
    || receipt.authority.corpus_version !== snapshot.scope_receipt.corpus_version
  ) return 'DCCR_REL_AUTHORITY_VERSION_STALE';
  if (
    !lifecycleGateAllowsQuery(receipt.lifecycle_gate.project_state_raw, receipt.lifecycle_gate.queryability_decision)
    || !lifecycleGateAllowsQuery(receipt.lifecycle_gate.client_state_raw, receipt.lifecycle_gate.queryability_decision)
    || !lifecycleGateAllowsQuery(receipt.lifecycle_gate.relation_state_raw, receipt.lifecycle_gate.queryability_decision)
  ) return 'DCCR_REL_NOT_QUERYABLE';
  if (receipt.acl_gate.permission_version !== snapshot.scope_receipt.permission_version) return 'DCCR_REL_PERMISSION_VERSION_STALE';
  if (receipt.acl_gate.acl_decision === 'unknown') return 'DCCR_REL_ACL_UNKNOWN';
  if (receipt.acl_gate.acl_decision !== 'allow') return 'DCCR_REL_ACL_DENIED';
  const requiredSurface = options.requiredSurface || 'task_proposal_editor';
  const requiredCapability = options.requiredCapability || 'read_context_snapshot';
  if (
    receipt.acl_gate.viewer_surface_id !== requiredSurface
    || receipt.acl_gate.required_capability_id !== requiredCapability
    || !snapshot.scope_receipt.viewer_surfaces.includes(requiredSurface)
    || !snapshot.scope_receipt.viewer_capabilities.includes(requiredCapability)
  ) return 'DCCR_REL_CAPABILITY_MISMATCH';
  const cutoff = snapshot.scope_receipt.knowledge_cutoff;
  const temporalValues = [
    receipt.temporal.knowledge_cutoff, receipt.temporal.relation_effective_from,
    receipt.temporal.relation_observed_at, receipt.lifecycle_gate.evaluated_at,
    receipt.acl_gate.evaluated_at,
  ];
  if (temporalValues.some((value) => !isValidDateTime(value))) return 'DCCR_REL_RECEIPT_MALFORMED';
  if (
    receipt.temporal.knowledge_cutoff !== request.knowledge_cutoff
    || receipt.temporal.knowledge_cutoff !== cutoff
    || Date.parse(receipt.temporal.relation_observed_at) > Date.parse(cutoff)
    || Date.parse(receipt.temporal.relation_effective_from) > Date.parse(receipt.temporal.relation_observed_at)
  ) return 'KNOWLEDGE_CUTOFF_VIOLATION';
  if (receipt.temporal.relation_effective_to) {
    if (!isValidDateTime(receipt.temporal.relation_effective_to)) return 'DCCR_REL_RECEIPT_MALFORMED';
    if (Date.parse(receipt.temporal.relation_effective_to) <= now) return 'DCCR_REL_NOT_QUERYABLE';
  }
  if (receipt.evidence_refs.some((evidence) => (
    evidence.authority_type !== 'authority_event'
    || !/^[a-f0-9]{64}$/.test(evidence.content_hash)
    || !/^[a-f0-9]{64}$/.test(evidence.scope_digest)
    || evidence.lifecycle_decision !== 'active'
    || evidence.queryability_decision !== 'allow'
    || !isValidDateTime(evidence.observed_at)
    || Date.parse(evidence.observed_at) > Date.parse(cutoff)
  ))) return 'DCCR_REL_EVIDENCE_MISMATCH';
  if (receipt.decision !== 'verified' || receipt.diagnostics.length > 0) return 'DCCR_REL_NOT_QUERYABLE';
  return null;
}

/**
 * 将一个已经由正式 resolver 产生的 DCCS 快照转换成只读诊断。
 * 传入 unknown 是为了让网络边界上的畸形响应也能 fail closed。
 */
export function consumeDataCenterContextSnapshot(
  input: unknown,
  options: ConsumeDataCenterContextOptions = {},
): DataCenterContextConsumerResult {
  if (!isRecord(input)) return invalidResult();
  if (
    input.contract_id !== DCCS_CONTRACT_ID
    || input.purpose !== 'read_only_enrichment'
    || typeof input.function_contract_id !== 'string'
    || typeof input.request_id !== 'string'
    || typeof input.trace_id !== 'string'
    || typeof input.request_generation !== 'number'
    || !isRecord(input.scope_receipt)
    || typeof input.snapshot_version !== 'string'
    || !snapshotShapeValid(input)
  ) return invalidResult();

  const snapshot = input as unknown as DataCenterContextSnapshotV1;
  const issues: DataCenterContextIssue[] = [];
  const expectedFunction = options.expectedFunctionContractId || SMART_TASK_FUNCTION_CONTRACT_ID;
  if (snapshot.function_contract_id !== expectedFunction) {
    issues.push(globalIssue('FUNCTION_CONTRACT_MISMATCH', `功能合同不匹配：${snapshot.function_contract_id}。`));
  }
  issues.push(...validateTaskProfile(snapshot));
  if (
    options.expectedRequestGeneration !== undefined
    && snapshot.request_generation < options.expectedRequestGeneration
  ) {
    issues.push(globalIssue('REQUEST_GENERATION_STALE', '快照属于旧请求代次，禁止更新界面、草稿或产生写入。'));
  } else if (
    options.expectedRequestGeneration !== undefined
    && snapshot.request_generation !== options.expectedRequestGeneration
  ) {
    issues.push(globalIssue('RESPONSE_REQUEST_MISMATCH', '快照请求代次与当前请求不一致。'));
  }
  if (!snapshot.scope_receipt.organization_id) {
    issues.push(globalIssue('ORGANIZATION_SCOPE_MISSING', '缺少 organization_id，只能显示候选，不能自动绑定。'));
  }
  const requiredSurface = options.requiredSurface || 'task_proposal_editor';
  if (!snapshot.scope_receipt.viewer_surfaces.includes(requiredSurface)) {
    issues.push(globalIssue('SURFACE_FORBIDDEN', `当前快照未授权界面：${requiredSurface}。`));
  }
  const requiredCapability = options.requiredCapability || 'read_context_snapshot';
  if (!snapshot.scope_receipt.viewer_capabilities.includes(requiredCapability)) {
    issues.push(globalIssue('CAPABILITY_FORBIDDEN', `当前查看者缺少能力：${requiredCapability}。`));
  }
  if (
    options.expectedKnowledgeCutoff
    && snapshot.scope_receipt.knowledge_cutoff !== options.expectedKnowledgeCutoff
  ) {
    issues.push(globalIssue('KNOWLEDGE_CUTOFF_VIOLATION', '快照知识截止时间与本次请求不一致。'));
  }

  const evidenceIds = snapshot.evidence_refs.map((item) => item.evidence_ref_id);
  const fieldIds = snapshot.field_proposals.map((item) => item.field_id);
  if (hasDuplicate(evidenceIds) || hasDuplicate(fieldIds)) {
    issues.push(globalIssue('DUPLICATE_IDENTIFIER', '快照包含重复的证据或字段编号，已关闭自动采用。'));
  }

  const allowedDocuments = new Set(snapshot.allowed_document_ids);
  if (options.requestedDocumentIds?.some((documentId) => !allowedDocuments.has(documentId))) {
    issues.push(globalIssue('DOCUMENT_OUTSIDE_SCOPE', '指定资料不在服务器允许集合内，整体失败关闭。'));
  }
  const inactiveEvidenceExists = snapshot.evidence_refs.some((item) => item.lifecycle !== 'active');
  if (inactiveEvidenceExists) {
    issues.push(globalIssue('SOURCE_NOT_ACTIVE', '来源已撤销、替代或删除，禁止继续使用旧投影。'));
  }
  const cutoff = snapshot.scope_receipt.knowledge_cutoff;
  if (
    !isValidDateTime(cutoff)
    || snapshot.evidence_refs.some((item) => !isValidDateTime(item.observed_at) || Date.parse(item.observed_at) > Date.parse(cutoff))
  ) {
    issues.push(globalIssue('KNOWLEDGE_CUTOFF_VIOLATION', '证据时间晚于本次知识截止时间，禁止补写过去结论。'));
  }

  issues.push(...scopeMismatchIssues(snapshot, options.requestedScope));

  const ownerProposal = findProposal(snapshot, 'owner');
  if (
    !ownerProposal
    || !normalizeDisplayName(ownerProposal.value)
    || !ownerProposal.stable_id
  ) {
    issues.push(fieldIssue('TASK_OWNER_MISSING', '负责人为空或缺少稳定成员编号，不得默认改派给发起人。', 'owner'));
  }

  const generationStale = issues.some((item) => item.code === 'REQUEST_GENERATION_STALE');
  const isStale = Boolean(snapshot.stale_reason) || inactiveEvidenceExists || generationStale;
  if (isStale) {
    issues.push(globalIssue('SNAPSHOT_STALE', snapshot.stale_reason || '快照已失效或属于旧请求代次。'));
  }

  const evidenceById = new Map(snapshot.evidence_refs.map((item) => [item.evidence_ref_id, item]));
  const entityByStableId = new Map(
    snapshot.entities
      .filter((entity) => Boolean(entity.stable_id))
      .map((entity) => [entity.stable_id as string, entity]),
  );
  const profileInvalid = issues.some((item) => [
    'INVALID_TASK_PROFILE',
    'CANONICAL_FIELD_COLLISION',
    'DUPLICATE_IDENTIFIER',
  ].includes(item.code));
  const contractAccepted = !issues.some((item) => [
    'FUNCTION_CONTRACT_MISMATCH',
    'INVALID_TASK_PROFILE',
    'CANONICAL_FIELD_COLLISION',
    'DUPLICATE_IDENTIFIER',
  ].includes(item.code));
  const globalBlocked = (
    !contractAccepted
    || snapshot.context_state !== 'ready'
    || isStale
    || issues.some((item) => [
      'REQUEST_GENERATION_STALE',
      'RESPONSE_REQUEST_MISMATCH',
      'ORGANIZATION_SCOPE_MISSING',
      'SURFACE_FORBIDDEN',
      'CAPABILITY_FORBIDDEN',
      'TASK_OWNER_MISSING',
      'CLIENT_SCOPE_MISMATCH',
      'PROJECT_SCOPE_MISMATCH',
      'PROJECT_CLIENT_RELATION_UNPROVEN',
      'DOCUMENT_OUTSIDE_SCOPE',
      'SOURCE_NOT_ACTIVE',
      'KNOWLEDGE_CUTOFF_VIOLATION',
    ].includes(item.code))
  );

  const fields = snapshot.field_proposals.map((proposal): DataCenterFieldDiagnostic => {
    const mapping = FIELD_MAP[proposal.field_id];
    const proposalIssues: DataCenterContextIssue[] = issues.filter((issue) => issue.fieldId === proposal.field_id);
    if (!mapping) {
      proposalIssues.push(fieldIssue('UNKNOWN_FIELD', `未知或已废止字段编号：${proposal.field_id}。`, proposal.field_id));
    }
    if (proposal.evidence_ref_ids.length === 0) {
      proposalIssues.push(fieldIssue('MISSING_EVIDENCE', '字段没有证据引用。', proposal.field_id));
    }
    const proposalEvidence = proposal.evidence_ref_ids.map((id) => evidenceById.get(id));
    if (proposalEvidence.some((item) => !item)) {
      proposalIssues.push(fieldIssue('MISSING_EVIDENCE', '字段引用了快照中不存在的证据。', proposal.field_id));
    }
    if (proposalEvidence.some((item) => item?.source_type === 'source_document' && !allowedDocuments.has(item.source_id))) {
      proposalIssues.push(fieldIssue('DOCUMENT_OUTSIDE_SCOPE', '字段引用了允许集合之外的文档。', proposal.field_id));
    }
    if (proposalEvidence.some((item) => item && item.authority !== 'verified')) {
      proposalIssues.push(fieldIssue('EVIDENCE_NOT_VERIFIED', '字段证据仍是候选，不能当作已确认事实。', proposal.field_id));
    }
    if (proposalEvidence.some((item) => item && item.lifecycle !== 'active')) {
      proposalIssues.push(fieldIssue('SOURCE_NOT_ACTIVE', '字段证据已失效或被替代。', proposal.field_id));
    }
    if (proposalEvidence.some((item) => (
      item && isValidDateTime(cutoff) && (!isValidDateTime(item.observed_at) || Date.parse(item.observed_at) > Date.parse(cutoff))
    ))) {
      proposalIssues.push(fieldIssue('KNOWLEDGE_CUTOFF_VIOLATION', '字段证据晚于知识截止时间。', proposal.field_id));
    }

    const entityType = mapping ? ENTITY_TYPE_BY_FIELD[mapping.canonical] : undefined;
    if (entityType) {
      const ambiguousEntity = snapshot.entities.find((entity) => (
        entity.entity_type === entityType
        && entity.resolution_status === 'ambiguous'
        && (!proposal.stable_id || entity.candidate_ids.includes(proposal.stable_id))
      ));
      if (ambiguousEntity) {
        proposalIssues.push(fieldIssue('ENTITY_AMBIGUOUS', `${mapping?.label || proposal.field_id}存在同名歧义，禁止选择第一个候选。`, proposal.field_id));
      } else if (!proposal.stable_id) {
        proposalIssues.push(fieldIssue('STABLE_ID_MISSING', `${mapping?.label || proposal.field_id}缺少稳定编号，禁止按名称绑定。`, proposal.field_id));
      } else {
        const entity = entityByStableId.get(proposal.stable_id);
        if (!entity || entity.entity_type !== entityType || entity.resolution_status !== 'resolved') {
          proposalIssues.push(fieldIssue('ENTITY_UNRESOLVED', `${mapping?.label || proposal.field_id}未解析为同类型的唯一实体。`, proposal.field_id));
        } else if (normalizeDisplayName(proposal.value) !== normalizeDisplayName(entity.display_name)) {
          proposalIssues.push(fieldIssue('ENTITY_DISPLAY_MISMATCH', `${mapping?.label || proposal.field_id}名称与稳定实体投影不一致。`, proposal.field_id));
        }
      }
    }

    for (const issue of proposalIssues) {
      if (!issues.includes(issue)) issues.push(issue);
    }
    const fieldValid = Boolean(mapping) && proposalIssues.length === 0 && !profileInvalid;
    const confirmed = fieldValid && !globalBlocked && proposal.confirmation_status === 'confirmed';
    let diagnosticState: DataCenterDiagnosticState = 'candidate';
    if (proposal.confirmation_status === 'rejected') diagnosticState = 'rejected';
    else if (!mapping || proposalIssues.some((item) => [
      'UNKNOWN_FIELD',
      'MISSING_EVIDENCE',
      'DOCUMENT_OUTSIDE_SCOPE',
      'SOURCE_NOT_ACTIVE',
      'KNOWLEDGE_CUTOFF_VIOLATION',
      'ENTITY_UNRESOLVED',
      'ENTITY_DISPLAY_MISMATCH',
    ].includes(item.code))) diagnosticState = 'invalid';
    else if (confirmed) diagnosticState = 'confirmed';
    else if (globalBlocked || proposalIssues.some((item) => [
      'STABLE_ID_MISSING',
      'ENTITY_AMBIGUOUS',
      'TASK_OWNER_MISSING',
    ].includes(item.code))) diagnosticState = 'blocked';

    return {
      fieldId: proposal.field_id,
      canonicalField: mapping?.canonical || null,
      label: mapping?.label || proposal.field_id,
      value: proposal.value,
      basis: proposal.basis,
      confidence: proposal.confidence,
      confirmationStatus: proposal.confirmation_status,
      stableId: proposal.stable_id,
      evidenceRefIds: [...proposal.evidence_ref_ids],
      diagnosticState,
      canUseAsConfirmedDraftValue: confirmed,
      issues: proposalIssues,
    };
  });

  const mustDowngradeWholeSnapshot = issues.some((item) => [
    'TASK_OWNER_MISSING',
    'CANONICAL_FIELD_COLLISION',
    'ENTITY_AMBIGUOUS',
    'ENTITY_DISPLAY_MISMATCH',
    'CLIENT_SCOPE_MISMATCH',
    'PROJECT_SCOPE_MISMATCH',
    'PROJECT_CLIENT_RELATION_UNPROVEN',
    'DOCUMENT_OUTSIDE_SCOPE',
    'SOURCE_NOT_ACTIVE',
    'KNOWLEDGE_CUTOFF_VIOLATION',
    'REQUEST_GENERATION_STALE',
    'PERMISSION_VERSION_STALE',
    'CORPUS_VERSION_STALE',
    'DEPENDENCY_FAILED',
  ].includes(item.code));
  if (mustDowngradeWholeSnapshot) {
    for (const field of fields) {
      field.canUseAsConfirmedDraftValue = false;
      if (field.diagnosticState === 'confirmed') field.diagnosticState = 'blocked';
    }
  }

  return {
    contractAccepted,
    contractManifestSha256: DCCR_RELATION_EXTENSION_MANIFEST_SHA256,
    contextState: mustDowngradeWholeSnapshot ? 'blocked' : snapshot.context_state,
    writeGate: 'locked',
    canCommit: false,
    isStale,
    snapshotVersion: snapshot.snapshot_version,
    knowledgeCutoff: snapshot.scope_receipt.knowledge_cutoff,
    fields,
    issues,
    relationAuditDiagnostics: [],
  };
}

/**
 * 消费冻结的 DCCR 请求/响应信封。它不会调用候选路由；调用方必须显式传入收到的值。
 */
export function consumeDataCenterContextResolverResponse(
  requestInput: unknown,
  responseInput: unknown,
  options: ConsumeDataCenterResolverOptions = {},
): DataCenterContextConsumerResult {
  if (!isRecord(requestInput) || !isRecord(responseInput)) return invalidResult();
  if (
    requestInput.contract_id !== DCCR_REQUEST_CONTRACT_ID
    || requestInput.function_contract_id !== SMART_TASK_FUNCTION_CONTRACT_ID
    || requestInput.purpose !== 'read_only_enrichment'
    || typeof requestInput.request_id !== 'string'
    || typeof requestInput.trace_id !== 'string'
    || typeof requestInput.request_generation !== 'number'
    || !isRecord(requestInput.requested_scope)
    || !isStringArray(requestInput.requested_document_ids)
    || !isStringArray(requestInput.requested_fields)
    || !isValidDateTime(requestInput.knowledge_cutoff)
    || responseInput.contract_id !== DCCR_RESPONSE_CONTRACT_ID
    || typeof responseInput.request_id !== 'string'
    || typeof responseInput.trace_id !== 'string'
    || typeof responseInput.request_generation !== 'number'
    || !Array.isArray(responseInput.authority_relation_receipts)
    || !Array.isArray(responseInput.decisions)
    || !responseInput.decisions.every(resolverDecisionShapeValid)
  ) return invalidResult();

  const request = requestInput as unknown as DataCenterContextResolverRequestV0;
  const response = responseInput as unknown as DataCenterContextResolverResponseV0;
  if (
    request.request_id !== response.request_id
    || request.trace_id !== response.trace_id
    || response.request_generation > request.request_generation
  ) {
    const result = invalidResult('解析响应与本次请求身份不一致，已拒绝使用。');
    result.issues.push(globalIssue('RESPONSE_REQUEST_MISMATCH', '请求编号、追踪编号或请求代次不一致。'));
    return result;
  }
  if (response.request_generation < request.request_generation) {
    const result = invalidResult('旧代次解析响应不得覆盖当前请求。');
    result.issues.push(globalIssue('REQUEST_GENERATION_STALE', '旧响应不得更新界面、进入草稿或产生写入。'));
    return result;
  }
  if (!response.snapshot) {
    const result = invalidResult('解析响应没有可验证的上下文快照。');
    result.contextState = response.state;
    result.issues.push(...response.decisions.map((decision) => globalIssue(decision.code, decision.message_zh)));
    return result;
  }
  const result = consumeDataCenterContextSnapshot(response.snapshot, {
    expectedFunctionContractId: request.function_contract_id,
    expectedRequestGeneration: request.request_generation,
    requestedScope: request.requested_scope,
    requestedDocumentIds: request.requested_document_ids,
    expectedKnowledgeCutoff: request.knowledge_cutoff,
    requiredSurface: options.requiredSurface,
    requiredCapability: options.requiredCapability,
  });
  if (response.state !== response.snapshot.context_state) {
    result.contractAccepted = false;
    result.issues.push(globalIssue('RESPONSE_STATE_MISMATCH', '响应信封状态与快照状态不一致。'));
  }
  const relationAuditCode = relationReceiptAudit(
    request,
    response.snapshot,
    response.authority_relation_receipts,
    options,
  );
  const displayMismatch = result.issues.some((issue) => (
    issue.code === 'ENTITY_DISPLAY_MISMATCH'
    && (issue.fieldId === 'project' || issue.fieldId === 'client')
  ));
  if (displayMismatch) result.relationAuditDiagnostics.push('ENTITY_DISPLAY_MISMATCH');
  if (relationAuditCode) {
    result.relationAuditDiagnostics.push(relationAuditCode);
    if (!result.issues.some((issue) => issue.code === 'PROJECT_CLIENT_RELATION_UNPROVEN')) {
      result.issues.push(fieldIssue(
        'PROJECT_CLIENT_RELATION_UNPROVEN',
        '当前项目与客户的服务器权威关系尚未通过验证，不能进入已确认草稿。',
        'project',
      ));
    }
    result.contextState = 'blocked';
    result.fields.forEach((field) => {
      field.canUseAsConfirmedDraftValue = false;
      if (field.diagnosticState === 'confirmed') field.diagnosticState = 'blocked';
      if (field.fieldId === 'project' && !field.issues.some((issue) => issue.code === 'PROJECT_CLIENT_RELATION_UNPROVEN')) {
        field.issues.push(fieldIssue(
          'PROJECT_CLIENT_RELATION_UNPROVEN',
          '缺少当前有效的项目—客户权威关系凭证。',
          'project',
        ));
      }
    });
    if (['DCCR_REL_CONTRACT_UNSUPPORTED', 'DCCR_REL_RECEIPT_MALFORMED', 'DCCR_REL_INTEGRITY_FAILED'].includes(relationAuditCode)) {
      result.contractAccepted = false;
    }
  }
  return result;
}
