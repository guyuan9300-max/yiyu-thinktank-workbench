import type { EvidenceItem, KnowledgeSearchHit, WorkspaceAnswerEvidenceChip } from './types.js';

export type EvidenceSupportLevel = 'strong' | 'reference' | 'background';
export type EvidenceOpenableKind = 'original_file' | 'machine_markdown' | 'system_card' | 'unknown';
export type EvidenceCitationRole = 'direct_quote' | 'direct_support' | 'background';

export type EvidenceBusinessTag =
  | 'direct_support'
  | 'background_support'
  | 'strategy_material'
  | 'meeting_material'
  | 'project_material'
  | 'raw_source'
  | 'summary_source'
  | 'index_source'
  | 'needs_review';

export interface EvidenceCitationSnippet {
  id: string;
  title: string;
  excerpt: string;
  sourceType: string;
  documentId?: string | null;
  chunkId?: string | null;
  documentFamilyId?: string | null;
  canonicalKind?: string | null;
  originType?: string | null;
  originId?: string | null;
  isSearchable?: boolean | null;
  path?: string | null;
  originalPath?: string | null;
  managedPath?: string | null;
  markdownPath?: string | null;
  openableKind: EvidenceOpenableKind;
  sourceAvailability?: string | null;
  originalAvailable?: boolean | null;
  machineReadableAvailable?: boolean | null;
  openOriginalDisabledReason?: string | null;
  score?: number | null;
  sectionLabel?: string | null;
  retrievalStage?: EvidenceItem['retrievalStage'];
  matchedTerms: string[];
  supportLevel: EvidenceSupportLevel;
  citationRole?: EvidenceCitationRole | string | null;
  citationPriority?: number | null;
  citationReason?: string | null;
  businessTags: EvidenceBusinessTag[];
}

export interface EvidenceCitationCard {
  id: string;
  claimTitle: string;
  sourceTitle: string;
  sourcePath?: string | null;
  openPath?: string | null;
  openActionLabel: string;
  openActionDisabledReason?: string | null;
  openableKind: EvidenceOpenableKind;
  sectionLabel?: string | null;
  supportLevel: EvidenceSupportLevel;
  citationRole?: EvidenceCitationRole | string | null;
  citationPriority?: number | null;
  citationReason?: string | null;
  businessTags: EvidenceBusinessTag[];
  primarySnippet: EvidenceCitationSnippet;
  snippets: EvidenceCitationSnippet[];
  maxScore?: number | null;
}

export interface WorkspaceAnswerEvidenceBinding {
  citationId: string | null;
  evidenceId: string | null;
  documentId: string | null;
  knowledgeDocumentId: string | null;
  v2DocumentId: string | null;
  documentFamilyId: string | null;
  originType: string | null;
  originId: string | null;
  /** 仅表示五槽身份可提交给主进程做 citation/evidence_chunk 原子裁决；不是路径权限。 */
  canOpen: boolean;
  authorizedAction: 'view_authorized_evidence_chunk' | null;
  openActionLabel: string;
  disabledReason: string | null;
}

export const EVIDENCE_SUPPORT_LABELS: Record<EvidenceSupportLevel, string> = {
  strong: '强相关',
  reference: '可参考',
  background: '背景材料',
};

export const EVIDENCE_CITATION_ROLE_LABELS: Record<EvidenceCitationRole, string> = {
  direct_quote: '直接依据',
  direct_support: '直接依据',
  background: '相关背景',
};

export const EVIDENCE_BUSINESS_TAG_LABELS: Record<EvidenceBusinessTag, string> = {
  direct_support: '直接支撑',
  background_support: '背景支撑',
  strategy_material: '战略材料',
  meeting_material: '会议资料',
  project_material: '项目材料',
  raw_source: '原文支撑',
  summary_source: '背景摘要',
  index_source: '资料目录',
  needs_review: '待复核',
};

const STAGE_RANK: Record<string, number> = {
  raw_chunk: 0,
  state_pool: 1,
  surrogate: 2,
  master_index: 3,
};

const SOURCE_TITLE_FALLBACK = '未命名资料';
const CLAIM_TITLE_FALLBACK = '这条资料可作为当前回答的背景依据';

function cleanText(value: unknown): string {
  return String(value || '')
    .replace(/^[\s\-*•·、。]+/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

function stableKey(value: unknown): string {
  const cleaned = cleanText(value).toLowerCase();
  return cleaned || 'unknown';
}

function truncateClaim(value: string, maxChars = 42): string {
  const text = cleanText(value);
  if (text.length <= maxChars) return text;
  return `${text.slice(0, maxChars).replace(/[，,、；;：:\s]+$/g, '')}...`;
}

function looksLikeFileName(value: string): boolean {
  return /\.(docx?|pptx?|xlsx?|pdf|md|txt)$/i.test(value.trim());
}

function normalizeOpenableKind(value: unknown): EvidenceOpenableKind {
  if (value === 'original_file' || value === 'machine_markdown' || value === 'system_card') return value;
  return 'unknown';
}

function isMarkdownPath(value: unknown): boolean {
  return cleanText(value).toLowerCase().endsWith('.md');
}

function firstNonMarkdownPath(...values: Array<unknown>): string {
  for (const value of values) {
    const path = cleanText(value);
    if (path && !isMarkdownPath(path)) return path;
  }
  return '';
}

function resolveOpenablePath(item: EvidenceItem): { path: string | null; kind: EvidenceOpenableKind; label: string } {
  if (item.sourceAvailability === 'invalid_source') {
    return { path: null, kind: 'unknown', label: '查看资料' };
  }
  const explicitKind = normalizeOpenableKind(item.openableKind);
  const originalPath = firstNonMarkdownPath(item.originalPath, item.managedPath, item.path);
  if (item.sourceAvailability !== 'machine_readable_only' && explicitKind === 'original_file' && originalPath) {
    return { path: originalPath, kind: 'original_file', label: '查看原文' };
  }
  if (item.sourceAvailability !== 'machine_readable_only' && item.canonicalKind === 'raw_file' && originalPath) {
    return { path: originalPath, kind: 'original_file', label: '查看原文' };
  }
  if (explicitKind === 'system_card') {
    const path = cleanText(item.markdownPath) || cleanText(item.path);
    return { path: path || null, kind: 'system_card', label: '查看系统卡片' };
  }
  const markdownPath = cleanText(item.markdownPath) || (isMarkdownPath(item.path) ? cleanText(item.path) : '');
  if (markdownPath) {
    return { path: markdownPath, kind: 'machine_markdown', label: '查看机读稿' };
  }
  const fallbackPath = cleanText(item.path);
  return { path: fallbackPath || null, kind: explicitKind, label: '查看资料' };
}

export function projectKnowledgeSearchHitToEvidence(
  hit: KnowledgeSearchHit,
  searchId: string,
  index: number,
): EvidenceItem {
  return {
    id: `search_hit_${searchId}_${index}`,
    title: hit.title,
    excerpt: hit.excerpt,
    sourceType: hit.chunkId ? 'knowledge_chunk' : 'knowledge_document',
    documentId: hit.documentId || null,
    chunkId: hit.chunkId || null,
    documentFamilyId: hit.documentFamilyId || null,
    canonicalKind: hit.canonicalKind || null,
    originType: hit.originType || null,
    originId: hit.originId || null,
    isSearchable: hit.isSearchable ?? null,
    path: hit.path ?? null,
    originalPath: hit.originalPath ?? null,
    managedPath: hit.managedPath ?? null,
    markdownPath: hit.markdownPath ?? null,
    openableKind: hit.openableKind || 'unknown',
    sourceAvailability: hit.sourceAvailability || 'unknown',
    originalAvailable: hit.originalAvailable ?? null,
    machineReadableAvailable: hit.machineReadableAvailable ?? null,
    openOriginalDisabledReason: hit.openOriginalDisabledReason ?? null,
    score: hit.score ?? null,
    coverage: hit.coverage ?? null,
    sectionLabel: hit.sectionLabel ?? null,
    retrievalStage: hit.stage,
    matchedTerms: hit.matchedTerms ?? [],
  };
}

function splitInformativeSentences(value: string): string[] {
  const text = cleanText(value);
  if (!text) return [];
  return text
    .split(/[。！？!?；;\n\r]+/)
    .map((part) => cleanText(part))
    .filter((part) => part.length >= 8 && !looksLikeFileName(part));
}

function sourceText(item: EvidenceItem): string {
  return [item.title, item.path, item.sectionLabel, item.sourceType].map(cleanText).join(' ');
}

function addUniqueTag(tags: EvidenceBusinessTag[], tag: EvidenceBusinessTag): void {
  if (!tags.includes(tag)) tags.push(tag);
}

function snippetFromEvidence(item: EvidenceItem): EvidenceCitationSnippet {
  const supportLevel = normalizeEvidenceSupportLevel(item.score);
  const openable = resolveOpenablePath(item);
  return {
    id: item.id,
    title: cleanText(item.title) || SOURCE_TITLE_FALLBACK,
    excerpt: cleanText(item.excerpt),
    sourceType: cleanText(item.sourceType),
    documentId: item.documentId,
    chunkId: item.chunkId,
    documentFamilyId: item.documentFamilyId,
    canonicalKind: item.canonicalKind,
    originType: item.originType,
    originId: item.originId,
    isSearchable: item.isSearchable,
    path: item.path,
    originalPath: item.originalPath,
    managedPath: item.managedPath,
    markdownPath: item.markdownPath,
    openableKind: openable.kind,
    sourceAvailability: item.sourceAvailability,
    originalAvailable: item.originalAvailable,
    machineReadableAvailable: item.machineReadableAvailable,
    openOriginalDisabledReason: item.openOriginalDisabledReason,
    score: item.score,
    sectionLabel: item.sectionLabel,
    retrievalStage: item.retrievalStage,
    matchedTerms: Array.isArray(item.matchedTerms) ? item.matchedTerms : [],
    supportLevel,
    citationRole: item.citationRole || null,
    citationPriority: typeof item.citationPriority === 'number' ? item.citationPriority : null,
    citationReason: item.citationReason || null,
    businessTags: deriveEvidenceBusinessTags(item),
  };
}

function rankSnippet(snippet: EvidenceCitationSnippet): [number, number, number, number] {
  const priorityRank = -(typeof snippet.citationPriority === 'number' ? snippet.citationPriority : 0);
  const stageRank = STAGE_RANK[String(snippet.retrievalStage || '')] ?? 9;
  const scoreRank = typeof snippet.score === 'number' ? -snippet.score : 0;
  const excerptRank = -cleanText(snippet.excerpt).length;
  return [priorityRank, stageRank, scoreRank, excerptRank];
}

function compareSnippets(a: EvidenceCitationSnippet, b: EvidenceCitationSnippet): number {
  const left = rankSnippet(a);
  const right = rankSnippet(b);
  for (let index = 0; index < left.length; index += 1) {
    if (left[index] !== right[index]) return left[index] - right[index];
  }
  return cleanText(a.title).localeCompare(cleanText(b.title), 'zh-Hans-CN');
}

function mergeTags(snippets: EvidenceCitationSnippet[], supportLevel: EvidenceSupportLevel): EvidenceBusinessTag[] {
  const tags: EvidenceBusinessTag[] = [];
  addUniqueTag(tags, supportLevel === 'strong' ? 'direct_support' : 'background_support');
  for (const snippet of snippets) {
    for (const tag of snippet.businessTags) {
      if (tag === 'direct_support' || tag === 'background_support') continue;
      addUniqueTag(tags, tag);
    }
  }
  return tags.slice(0, 5);
}

export function normalizeEvidenceSupportLevel(score?: number | null): EvidenceSupportLevel {
  if (typeof score !== 'number' || Number.isNaN(score)) return 'background';
  if (score >= 3) return 'strong';
  if (score >= 1) return 'reference';
  return 'background';
}

export function deriveEvidenceClaimTitle(item: EvidenceItem): string {
  const excerpt = cleanText(item.excerpt);
  const sentences = splitInformativeSentences(excerpt);
  const firstUsefulSentence = sentences[0] || excerpt;
  if (firstUsefulSentence) return truncateClaim(firstUsefulSentence);
  const title = cleanText(item.title);
  return title ? truncateClaim(title) : CLAIM_TITLE_FALLBACK;
}

export function deriveEvidenceBusinessTags(item: EvidenceItem): EvidenceBusinessTag[] {
  const tags: EvidenceBusinessTag[] = [];
  const supportLevel = normalizeEvidenceSupportLevel(item.score);
  addUniqueTag(tags, supportLevel === 'strong' ? 'direct_support' : 'background_support');

  if (item.retrievalStage === 'raw_chunk' && item.openableKind !== 'system_card') addUniqueTag(tags, 'raw_source');
  if (item.retrievalStage === 'surrogate' || item.retrievalStage === 'state_pool') addUniqueTag(tags, 'summary_source');
  if (item.retrievalStage === 'master_index') addUniqueTag(tags, 'index_source');

  const text = sourceText(item);
  if (/战略|规划|陪伴|定位/.test(text)) addUniqueTag(tags, 'strategy_material');
  if (/会议|纪要|访谈|沟通/.test(text)) addUniqueTag(tags, 'meeting_material');
  if (/项目|服务|产品|方案/.test(text)) addUniqueTag(tags, 'project_material');
  if (item.isFallback) addUniqueTag(tags, 'needs_review');
  if (item.openableKind === 'system_card') addUniqueTag(tags, 'needs_review');

  return tags;
}

export function buildEvidenceGroupKey(item: EvidenceItem, anonymousIndex?: number): string {
  // “命中了几个章节”不等于“找到了几份资料”。
  // 只有“对象类型 + 稳定资料编号”都相同时才能折叠为一张主卡；
  // 资料家族只是浏览归类，绝不代表原文和 AI 衍生结论在语义上等价。
  const objectKind = stableKey(item.canonicalKind || item.sourceType || 'unknown');
  if (cleanText(item.documentId)) return `document:${objectKind}:${stableKey(item.documentId)}`;
  if (cleanText(item.originType) && cleanText(item.originId)) {
    return `origin:${objectKind}:${stableKey(item.originType)}:${stableKey(item.originId)}`;
  }
  // 缺少稳定资料编号时宁可独立展示，也不使用家族、路径或标题模糊合并。
  if (cleanText(item.id)) return `evidence:${objectKind}:${stableKey(item.id)}`;
  return `anonymous:${objectKind}:${anonymousIndex ?? 'standalone'}`;
}

export function buildEvidenceCitationCards(evidence: EvidenceItem[]): EvidenceCitationCard[] {
  const identityKindsByDocument = new Map<string, Set<string>>();
  for (const item of evidence) {
    const documentId = cleanText(item.documentId);
    if (!documentId || item.sourceAvailability === 'invalid_source') continue;
    const objectKind = stableKey(item.canonicalKind || item.sourceType || 'unknown');
    const kinds = identityKindsByDocument.get(documentId) || new Set<string>();
    kinds.add(objectKind);
    identityKindsByDocument.set(documentId, kinds);
  }
  const conflictedDocumentIds = new Set(
    Array.from(identityKindsByDocument.entries())
      .filter(([, kinds]) => kinds.size > 1)
      .map(([documentId]) => documentId),
  );
  const groups = new Map<string, EvidenceItem[]>();
  evidence.forEach((item, index) => {
    if (item.sourceAvailability === 'invalid_source') return;
    if (cleanText(item.documentId) && conflictedDocumentIds.has(cleanText(item.documentId))) return;
    const key = buildEvidenceGroupKey(item, index);
    const bucket = groups.get(key) || [];
    bucket.push(item);
    groups.set(key, bucket);
  });

  return Array.from(groups.entries())
    .map<EvidenceCitationCard | null>(([id, items]) => {
      const sortedItems = [...items].sort((a, b) => compareSnippets(snippetFromEvidence(a), snippetFromEvidence(b)));
      const snippets = sortedItems.map(snippetFromEvidence);
      const primarySnippet = snippets[0];
      if (!primarySnippet) return null;
      const maxScore = snippets.reduce<number | null>((current, snippet) => {
        if (typeof snippet.score !== 'number' || Number.isNaN(snippet.score)) return current;
        return current === null ? snippet.score : Math.max(current, snippet.score);
      }, null);
      const supportLevel = normalizeEvidenceSupportLevel(maxScore);
      const openable = resolveOpenablePath(sortedItems[0]);
      const citationPriority = typeof primarySnippet.citationPriority === 'number' ? primarySnippet.citationPriority : null;
      const citationRole = primarySnippet.citationRole || null;
      return {
        id,
        claimTitle: deriveEvidenceClaimTitle(sortedItems[0]),
        sourceTitle: primarySnippet?.title || SOURCE_TITLE_FALLBACK,
        sourcePath: primarySnippet?.path,
        openPath: openable.path,
        openActionLabel: openable.label,
        openActionDisabledReason: sortedItems[0].openOriginalDisabledReason || null,
        openableKind: openable.kind,
        sectionLabel: primarySnippet?.sectionLabel,
        supportLevel,
        citationRole,
        citationPriority,
        citationReason: primarySnippet.citationReason || null,
        businessTags: mergeTags(snippets, supportLevel),
        primarySnippet,
        snippets,
        maxScore,
      };
    })
    .filter((card): card is EvidenceCitationCard => card !== null)
    .sort((a, b) => compareSnippets(a.primarySnippet, b.primarySnippet));
}

/**
 * Bind a rendered answer chip back to the exact evidence receipt that produced it.
 *
 * This deliberately refuses title/path matching: two same-name documents must never
 * become interchangeable. A reference can open only when both the evidence id and
 * document id match exactly and the server-projected searchable state is explicitly
 * true. Missing legacy identity therefore remains visible but fails closed.
 */
export function resolveWorkspaceAnswerEvidenceBinding(
  chip: WorkspaceAnswerEvidenceChip,
  evidence: EvidenceItem[],
): WorkspaceAnswerEvidenceBinding {
  const citationId = cleanText(chip.id) || null;
  const evidenceId = cleanText(chip.chunkId) || null;
  const documentId = cleanText(chip.documentId) || null;
  const knowledgeDocumentId = cleanText(chip.knowledgeDocumentId) || null;
  const v2DocumentId = cleanText(chip.v2DocumentId) || null;
  const blocked = (reason: string): WorkspaceAnswerEvidenceBinding => ({
    citationId,
    evidenceId,
    documentId,
    knowledgeDocumentId,
    v2DocumentId,
    documentFamilyId: null,
    originType: null,
    originId: null,
    canOpen: false,
    authorizedAction: null,
    openActionLabel: '查看引用证据',
    disabledReason: reason,
  });

  if (!citationId) return blocked('引用缺少稳定引用编号，无法安全打开');
  if (!evidenceId) return blocked('引用缺少稳定证据切块编号，无法安全打开');
  if (!documentId) return blocked('引用缺少稳定文档编号，无法安全打开');
  if (!/^doc_[A-Za-z0-9_.:-]+$/.test(documentId)) {
    return blocked('引用主文档槽位不是 documents 稳定编号，已阻止错槽打开');
  }
  if (!knowledgeDocumentId || !/^kd_[A-Za-z0-9_.:-]+$/.test(knowledgeDocumentId)) {
    return blocked('引用缺少独立的知识版本编号，无法证明版本归属');
  }
  if (!v2DocumentId || !/^v2doc_[A-Za-z0-9_.:-]+$/.test(v2DocumentId)) {
    return blocked('引用缺少独立的二代文档编号，无法证明切块归属');
  }
  if (new Set([citationId, evidenceId, documentId, knowledgeDocumentId, v2DocumentId]).size !== 5) {
    return blocked('引用、切块和三类文档编号发生错槽复用，已阻止打开');
  }

  const exactMatches = evidence.filter((item) => (
    cleanText(item.id) === citationId
    && cleanText(item.chunkId) === evidenceId
    && cleanText(item.documentId) === documentId
    && cleanText(item.knowledgeDocumentId) === knowledgeDocumentId
    && cleanText(item.v2DocumentId) === v2DocumentId
  ));
  if (exactMatches.length !== 1) {
    return blocked(exactMatches.length > 1
      ? '引用身份发生冲突，已停止打开'
      : '引用身份与回答证据不一致，已停止打开');
  }

  const item = exactMatches[0];
  const identity = {
    citationId,
    evidenceId,
    documentId,
    knowledgeDocumentId,
    v2DocumentId,
    documentFamilyId: cleanText(item.documentFamilyId) || null,
    originType: cleanText(item.originType) || null,
    originId: cleanText(item.originId) || null,
  };
  const deny = (reason: string): WorkspaceAnswerEvidenceBinding => ({
    ...identity,
    canOpen: false,
    authorizedAction: null,
    openActionLabel: '查看引用证据',
    disabledReason: reason,
  });

  if (item.isSearchable !== true || item.sourceAvailability === 'invalid_source') {
    return deny(item.openOriginalDisabledReason || '引用资料已被撤销、移出当前范围或尚未获得检索授权');
  }
  if (item.openOriginalDisabledReason) return deny(item.openOriginalDisabledReason);

  return {
    ...identity,
    canOpen: true,
    authorizedAction: 'view_authorized_evidence_chunk',
    openActionLabel: '查看引用证据',
    disabledReason: null,
  };
}
