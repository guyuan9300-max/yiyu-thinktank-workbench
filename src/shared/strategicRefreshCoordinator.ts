export type StrategicRefreshAnalysisStatus =
  | 'completed'
  | 'pending'
  | 'failed';

export type StrategicRefreshBranchStatus = 'completed' | 'failed';

export type StrategicRefreshJob = {
  id: string;
  status: string;
  error?: string | null;
  lastError?: string | null;
};

export type StrategicRefreshResult<TThoughts> = {
  clientId: string;
  stale: boolean;
  analysis: {
    status: StrategicRefreshAnalysisStatus;
    detail: string;
  };
  narrative: {
    status: StrategicRefreshBranchStatus;
    detail: string;
  };
  thoughts: {
    status: StrategicRefreshBranchStatus;
    detail: string;
    value?: TThoughts;
  };
};

type StrategicRefreshDependencies<TThoughts> = {
  clientId: string;
  createAnalysisJob: () => Promise<StrategicRefreshJob>;
  getAnalysisJob: (jobId: string) => Promise<StrategicRefreshJob>;
  regenerateNarrative: () => Promise<unknown>;
  refreshThoughts: () => Promise<TThoughts>;
  isCurrentClient: () => boolean;
  pollIntervalMs?: number;
  timeoutMs?: number;
  sleep?: (milliseconds: number) => Promise<void>;
};

const TERMINAL_FAILURES = new Set(['failed', 'cancelled', 'rolled_back']);

function failureDetail(error: unknown, fallback: string): string {
  return error instanceof Error && error.message.trim()
    ? error.message.trim()
    : fallback;
}

async function waitForAnalysisCompletion(
  initialJob: StrategicRefreshJob,
  getAnalysisJob: (jobId: string) => Promise<StrategicRefreshJob>,
  options: {
    isCurrentClient: () => boolean;
    pollIntervalMs: number;
    timeoutMs: number;
    sleep: (milliseconds: number) => Promise<void>;
  },
): Promise<{ status: StrategicRefreshAnalysisStatus; detail: string }> {
  let job = initialJob;
  const startedAt = Date.now();

  while (true) {
    if (job.status === 'completed') {
      return { status: 'completed', detail: '证据分析已完成' };
    }
    if (TERMINAL_FAILURES.has(job.status)) {
      return {
        status: 'failed',
        detail: job.error || job.lastError || `证据分析已${job.status}`,
      };
    }
    if (!options.isCurrentClient()) {
      return { status: 'pending', detail: '已切换客户，旧请求结果不再写入当前页面' };
    }
    if (Date.now() - startedAt >= options.timeoutMs) {
      return { status: 'pending', detail: '证据分析仍在后台进行' };
    }
    await options.sleep(options.pollIntervalMs);
    job = await getAnalysisJob(job.id);
  }
}

export async function runStrategicRefresh<TThoughts>(
  dependencies: StrategicRefreshDependencies<TThoughts>,
): Promise<StrategicRefreshResult<TThoughts>> {
  const pollIntervalMs = Math.max(0, dependencies.pollIntervalMs ?? 1_000);
  const timeoutMs = Math.max(0, dependencies.timeoutMs ?? 45_000);
  const sleep = dependencies.sleep ?? (
    (milliseconds: number) => new Promise<void>((resolve) => {
      globalThis.setTimeout(resolve, milliseconds);
    })
  );

  const analysisPromise = dependencies.createAnalysisJob()
    .then((job) => waitForAnalysisCompletion(job, dependencies.getAnalysisJob, {
      isCurrentClient: dependencies.isCurrentClient,
      pollIntervalMs,
      timeoutMs,
      sleep,
    }));

  const [analysisSettled, narrativeSettled, thoughtsSettled] = await Promise.allSettled([
    analysisPromise,
    dependencies.regenerateNarrative(),
    dependencies.refreshThoughts(),
  ]);

  const stale = !dependencies.isCurrentClient();
  return {
    clientId: dependencies.clientId,
    stale,
    analysis: analysisSettled.status === 'fulfilled'
      ? analysisSettled.value
      : {
          status: 'failed',
          detail: failureDetail(analysisSettled.reason, '证据分析启动失败'),
        },
    narrative: narrativeSettled.status === 'fulfilled'
      ? { status: 'completed', detail: '客户档案已持久化' }
      : {
          status: 'failed',
          detail: failureDetail(narrativeSettled.reason, '客户档案更新失败'),
        },
    thoughts: thoughtsSettled.status === 'fulfilled'
      ? {
          status: 'completed',
          detail: '判断与思考已更新',
          value: thoughtsSettled.value,
        }
      : {
          status: 'failed',
          detail: failureDetail(thoughtsSettled.reason, '判断与思考更新失败'),
        },
  };
}

export function strategicRefreshMessage(result: StrategicRefreshResult<unknown>): string {
  if (result.stale) {
    return '';
  }
  const failed: string[] = [];
  if (result.analysis.status === 'failed') failed.push(`证据分析：${result.analysis.detail}`);
  if (result.narrative.status === 'failed') failed.push(`客户档案：${result.narrative.detail}`);
  if (result.thoughts.status === 'failed') failed.push(`判断思考：${result.thoughts.detail}`);
  if (failed.length > 0) {
    return `部分未完成；${failed.join('；')}`;
  }
  if (result.analysis.status === 'pending') {
    return '客户档案和判断思考已更新；证据分析仍在后台进行，完成后再刷新查看';
  }
  return '✓ AI 理解已完整刷新：证据分析、客户档案和判断思考均已完成';
}
