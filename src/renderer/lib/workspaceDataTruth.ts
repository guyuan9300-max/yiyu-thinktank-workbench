import type { DocumentRecord, KnowledgeJob, KnowledgeJobEvent } from '../../shared/types';

const HIDDEN_SYSTEM_DOCUMENT_SOURCES = new Set([
  'answer_memory_doc',
  'consultation_knowledge_memory',
  'auto_repair',
  'internet_enrichment',
  'readiness_action',
]);

const HIDDEN_SYSTEM_CANONICAL_KINDS = new Set([
  'task_doc',
  'meeting_doc',
  'review_doc',
  'event_line_doc',
  'project_doc',
  'judgment_doc',
  'calendar_doc',
  'internet_fact_card',
  'internet_source_doc',
  'wechat_article_excerpt',
  'project_enrichment_doc',
]);

const SYSTEM_OVERVIEW_PATTERN = /(?:client[_\s-]*overview|客户概览|客户概况判断)/i;

type WorkspaceDocumentLike = Pick<DocumentRecord, 'id' | 'title' | 'path' | 'kind' | 'source'> & {
  canonicalKind?: string | null;
};

export interface WorkspaceDocumentTruth<T extends WorkspaceDocumentLike> {
  visibleUserDocuments: T[];
  systemOverviewCount: number;
  hiddenSystemDocumentCount: number;
}

function normalizeDocumentPath(path: string): string {
  const normalized = path.trim().replace(/\\/g, '/').replace(/\/{2,}/g, '/');
  return normalized.length > 1 ? normalized.replace(/\/+$/, '') : normalized;
}

function isHiddenSystemDocument(document: WorkspaceDocumentLike): boolean {
  if (HIDDEN_SYSTEM_DOCUMENT_SOURCES.has(document.source)) return true;
  if (document.canonicalKind && HIDDEN_SYSTEM_CANONICAL_KINDS.has(document.canonicalKind)) return true;
  const path = normalizeDocumentPath(document.path || '');
  if (path.includes('/_imports/imp_') || path.includes('/_v2_meta/')) return true;
  return false;
}

function isSystemOverviewDocument(document: WorkspaceDocumentLike): boolean {
  if (!isHiddenSystemDocument(document)) return false;
  return SYSTEM_OVERVIEW_PATTERN.test(`${document.title || ''} ${document.path || ''}`);
}

export function summarizeWorkspaceDocuments<T extends WorkspaceDocumentLike>(
  documents: readonly T[],
): WorkspaceDocumentTruth<T> {
  const visibleUserDocuments: T[] = [];
  let systemOverviewCount = 0;
  let hiddenSystemDocumentCount = 0;
  const seenDocumentIds = new Set<string>();
  const seenDocumentPaths = new Set<string>();

  for (const document of documents) {
    const documentId = document.id.trim();
    const documentPath = normalizeDocumentPath(document.path || '');
    if ((documentId && seenDocumentIds.has(documentId))
      || (documentPath && seenDocumentPaths.has(documentPath))) {
      continue;
    }
    if (documentId) seenDocumentIds.add(documentId);
    if (documentPath) seenDocumentPaths.add(documentPath);

    if (!isHiddenSystemDocument(document)) {
      visibleUserDocuments.push(document);
      continue;
    }
    hiddenSystemDocumentCount += 1;
    if (isSystemOverviewDocument(document)) systemOverviewCount += 1;
  }

  return { visibleUserDocuments, systemOverviewCount, hiddenSystemDocumentCount };
}

type KnowledgeJobLike = Pick<KnowledgeJob, 'jobType' | 'status' | 'totalItems' | 'processedItems'>
  & Partial<Pick<KnowledgeJob,
    | 'lastError'
    | 'currentItemLabel'
    | 'lastEventMessage'
    | 'recentEvents'
    | 'queuedItemLabels'
    | 'createdAt'
    | 'updatedAt'
  >>;

type LinkImportRunLike = {
  status?: string | null;
  progress?: number | null;
  stage?: string | null;
  title?: string | null;
};

export interface KnowledgeJobProgressInput {
  knowledgeJobs: readonly KnowledgeJobLike[];
  pendingJobs: number;
  runningJobs: number;
  isImportSubmitting?: boolean;
  isTemplateFilling?: boolean;
  isLinkImporting?: boolean;
  latestLinkImportRun?: LinkImportRunLike | null;
}

export interface KnowledgeJobProgressView {
  visible: boolean;
  isFailure: boolean;
  processed: number;
  total: number;
  percent: number;
  phaseLabel: string;
  statusLabel: string;
  currentItemLabel: string | null;
  lastEventMessage: string | null;
  recentEvents: KnowledgeJobEvent[];
  queuedItemLabels: string[];
  status: string;
}

function knowledgeJobTime(job: KnowledgeJobLike): number | null {
  const rawTime = job.updatedAt || job.createdAt;
  if (!rawTime) return null;
  const timestamp = Date.parse(rawTime);
  return Number.isFinite(timestamp) ? timestamp : null;
}

function selectLatestKnowledgeJob(
  jobs: readonly KnowledgeJobLike[],
  accepts: (job: KnowledgeJobLike) => boolean,
  preferFailureAtSameInstant = false,
): KnowledgeJobLike | null {
  let selected: KnowledgeJobLike | null = null;
  let selectedTime: number | null = null;

  for (const job of jobs) {
    if (!accepts(job)) continue;
    const jobTime = knowledgeJobTime(job);
    if (!selected) {
      selected = job;
      selectedTime = jobTime;
      continue;
    }
    if (jobTime !== null && (selectedTime === null || jobTime > selectedTime)) {
      selected = job;
      selectedTime = jobTime;
      continue;
    }
    if (jobTime === null || selectedTime === null || jobTime !== selectedTime) continue;
    if (preferFailureAtSameInstant && job.status === 'failed' && selected.status !== 'failed') {
      selected = job;
      selectedTime = jobTime;
    }
  }

  return selected;
}

export function buildKnowledgeJobProgressView(input: KnowledgeJobProgressInput): KnowledgeJobProgressView {
  if (input.isLinkImporting && input.latestLinkImportRun) {
    const run = input.latestLinkImportRun;
    const percent = Math.max(0, Math.min(100, Math.round(run.progress ?? 0)));
    return {
      visible: true,
      isFailure: false,
      processed: 0,
      total: 0,
      percent,
      phaseLabel: run.stage || '正在转写链接资料',
      statusLabel: `${percent}%`,
      currentItemLabel: run.title || '链接转写',
      lastEventMessage: null,
      recentEvents: [],
      queuedItemLabels: [],
      status: run.status || 'running',
    };
  }

  const activeJob = selectLatestKnowledgeJob(
    input.knowledgeJobs,
    (job) => job.status === 'queued' || job.status === 'running',
  );
  const localActivity = Boolean(input.isImportSubmitting || input.isTemplateFilling || input.isLinkImporting);
  const reportedActivity = input.pendingJobs + input.runningJobs > 0;
  const hasActiveWork = localActivity || reportedActivity || Boolean(activeJob);
  const selectedJob = activeJob || (hasActiveWork
    ? null
    : selectLatestKnowledgeJob(
      input.knowledgeJobs,
      (job) => job.status === 'completed' || job.status === 'failed',
      true,
    ));
  const isFailure = selectedJob?.status === 'failed';

  if (isFailure && selectedJob) {
    const lastEventMessage = selectedJob.lastEventMessage || null;
    const processed = Math.max(0, selectedJob.processedItems || 0);
    const total = Math.max(0, selectedJob.totalItems || 0);
    const isPartial = total > 0 && processed > 0 && processed < total;
    const percent = total > 0
      ? Math.max(0, Math.min(100, Math.round((processed / total) * 100)))
      : 0;
    return {
      visible: true,
      isFailure: true,
      processed,
      total,
      percent,
      phaseLabel: selectedJob.jobType === 'generate_client_dna_candidates'
        ? (isPartial ? '候选资料部分完成' : '候选资料生成失败')
        : (isPartial ? '资料处理部分完成' : '资料处理失败'),
      statusLabel: isPartial ? `${processed}/${total} 成功` : '失败',
      currentItemLabel: selectedJob.lastError || selectedJob.currentItemLabel || lastEventMessage || '处理失败，请稍后重试',
      lastEventMessage,
      recentEvents: selectedJob.recentEvents || [],
      queuedItemLabels: selectedJob.queuedItemLabels || [],
      status: 'failed',
    };
  }

  if (
    selectedJob?.status === 'completed'
    && selectedJob.jobType === 'generate_client_dna_candidates'
  ) {
    const processed = Math.max(0, selectedJob.processedItems || 0);
    const total = Math.max(0, selectedJob.totalItems || 0);
    const percent = total > 0
      ? Math.max(0, Math.min(100, Math.round((processed / total) * 100)))
      : 100;
    return {
      visible: true,
      isFailure: false,
      processed,
      total,
      percent,
      phaseLabel: '候选资料生成完成',
      statusLabel: total > 0 ? `${processed}/${total} 成功` : '已完成',
      currentItemLabel: total > 0 && processed >= total
        ? '四份 DNA 候选资料已更新'
        : selectedJob.lastEventMessage || 'DNA 候选资料已更新',
      lastEventMessage: selectedJob.lastEventMessage || null,
      recentEvents: selectedJob.recentEvents || [],
      queuedItemLabels: selectedJob.queuedItemLabels || [],
      status: 'completed',
    };
  }

  const processed = activeJob?.processedItems || 0;
  const total = activeJob?.totalItems || 0;
  const ratio = total > 0 ? Math.max(0, Math.min(1, processed / total)) : hasActiveWork ? 0.12 : 0;
  const percent = total > 0 ? Math.round(ratio * 100) : hasActiveWork ? 12 : 0;
  const currentItemLabel = activeJob?.currentItemLabel
    || activeJob?.recentEvents?.find((event) => event.itemLabel)?.itemLabel
    || activeJob?.queuedItemLabels?.[processed]
    || null;
  const completed = total > 0 && processed >= total;
  const phaseLabel = input.isLinkImporting
    ? input.latestLinkImportRun?.stage || '正在转写链接资料'
    : input.isTemplateFilling
      ? '正在填写模板'
      : !hasActiveWork
        ? ''
        : total <= 0
          ? '正在准备资料队列'
          : activeJob && completed
            ? '正在收尾建库'
            : activeJob
              ? `正在处理 ${Math.min(processed + 1, total)}/${total}`
              : '正在同步资料状态';

  return {
    visible: hasActiveWork,
    isFailure: false,
    processed,
    total,
    percent,
    phaseLabel,
    statusLabel: total > 0 ? `${processed}/${total}` : activeJob?.lastEventMessage || '准备中',
    currentItemLabel,
    lastEventMessage: activeJob?.lastEventMessage || null,
    recentEvents: activeJob?.recentEvents || [],
    queuedItemLabels: activeJob?.queuedItemLabels || [],
    status: activeJob?.status || (hasActiveWork ? 'running' : 'completed'),
  };
}
