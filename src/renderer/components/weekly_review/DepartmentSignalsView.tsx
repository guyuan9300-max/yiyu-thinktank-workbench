import { useEffect, useState } from 'react';
import { AlertTriangle, ChevronDown, ChevronRight, CircleGauge, RefreshCw } from 'lucide-react';
import { getDepartmentSignals } from '../../lib/api';
import type {
  DepartmentMemberWorkloadSignal,
  DepartmentSignalsResponse,
  DepartmentWorkloadTaskRef,
} from '../../../shared/types';

interface Props {
  weekLabel?: string | null;
  perspective: 'organization' | 'department' | 'mine';
  departmentId?: string | null;
  onOpenTask?: (taskId: string) => void;
}

type MetricKey =
  | 'ongoing'
  | 'dueThisWeek'
  | 'highPriority'
  | 'overdue'
  | 'crossDepartment'
  | 'stalled';

const METRICS: Array<{
  key: MetricKey;
  label: string;
  countKey: keyof DepartmentMemberWorkloadSignal;
  tone: string;
}> = [
  { key: 'ongoing', label: '进行中', countKey: 'ongoingTaskCount', tone: 'text-slate-800' },
  { key: 'dueThisWeek', label: '本周到期', countKey: 'dueThisWeekTaskCount', tone: 'text-blue-700' },
  { key: 'highPriority', label: '高优先级', countKey: 'highPriorityTaskCount', tone: 'text-amber-700' },
  { key: 'overdue', label: '已逾期', countKey: 'overdueTaskCount', tone: 'text-rose-700' },
  { key: 'crossDepartment', label: '跨部门协作', countKey: 'crossDepartmentTaskCount', tone: 'text-violet-700' },
  { key: 'stalled', label: '长期未推进', countKey: 'stalledTaskCount', tone: 'text-orange-700' },
];

function loadBadge(signal: DepartmentMemberWorkloadSignal) {
  if (signal.loadStatus === 'overloaded') {
    return { label: '工作量明显过载', className: 'bg-rose-50 text-rose-700 ring-rose-200' };
  }
  if (signal.loadStatus === 'underloaded') {
    return { label: '工作量明显不足', className: 'bg-slate-50 text-slate-600 ring-slate-200' };
  }
  return { label: '负载平稳', className: 'bg-emerald-50 text-emerald-700 ring-emerald-200' };
}

function TaskRefList({
  tasks,
  onOpenTask,
}: {
  tasks: DepartmentWorkloadTaskRef[];
  onOpenTask?: (taskId: string) => void;
}) {
  if (tasks.length === 0) {
    return <p className="py-3 text-xs text-slate-400">当前没有对应任务。</p>;
  }
  return (
    <div className="divide-y divide-slate-100 rounded-lg border border-slate-100 bg-white">
      {tasks.map((task) => (
        <button
          key={task.id}
          type="button"
          onClick={() => onOpenTask?.(task.id)}
          className="flex w-full items-center gap-3 px-3 py-2.5 text-left transition hover:bg-slate-50"
        >
          <span className="min-w-0 flex-1 truncate text-xs font-medium text-slate-700">{task.title}</span>
          {task.dueDate && <span className="shrink-0 text-[11px] text-slate-400">截止 {task.dueDate.slice(0, 10)}</span>}
          <ChevronRight size={13} className="shrink-0 text-slate-300" />
        </button>
      ))}
    </div>
  );
}

export function DepartmentSignalsView({
  weekLabel,
  perspective,
  departmentId,
  onOpenTask,
}: Props) {
  const [data, setData] = useState<DepartmentSignalsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [expanded, setExpanded] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    async function load() {
      setLoading(true);
      setError('');
      try {
        const next = await getDepartmentSignals({
          weekLabel,
          perspective,
          departmentId,
          signal: controller.signal,
        });
        if (!cancelled) setData(next);
      } catch (reason) {
        if (!cancelled && !controller.signal.aborted) {
          setError(reason instanceof Error ? reason.message : '部门信号暂时不可用');
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    void load();
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [weekLabel, perspective, departmentId]);

  return (
    <section aria-labelledby="department-resource-signals" className="mt-10 border-t border-slate-200 pt-8">
      <div className="mb-5 flex items-start justify-between gap-4">
        <div>
          <div className="flex items-center gap-2">
            <CircleGauge size={17} className="text-slate-500" />
            <h2 id="department-resource-signals" className="text-base font-semibold text-slate-900">
              部门资源信号
            </h2>
          </div>
          <p className="mt-2 max-w-2xl text-xs leading-5 text-slate-500">
            用于资源配置与协作提醒，不是员工绩效排行。每一项读数均来自可追溯的任务记录。
          </p>
        </div>
        {loading && <RefreshCw size={15} className="animate-spin text-slate-400" aria-label="正在更新部门资源信号" />}
      </div>

      {error && (
        <div className="flex items-start gap-2 rounded-lg bg-rose-50 px-4 py-3 text-xs text-rose-700">
          <AlertTriangle size={14} className="mt-0.5 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {!error && !loading && (data?.memberWorkloads?.length ?? 0) === 0 && (
        <div className="rounded-xl border border-dashed border-slate-200 px-5 py-8 text-center text-xs text-slate-400">
          当前范围没有可统计的成员任务。
        </div>
      )}

      <div className="space-y-3">
        {data?.memberWorkloads?.map((member) => {
          const badge = loadBadge(member);
          return (
            <article key={member.userId} className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm shadow-slate-100/40">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h3 className="text-sm font-semibold text-slate-900">{member.userName}</h3>
                  <p className="mt-1 text-[11px] text-slate-400">{member.departmentName || '未设置部门'}</p>
                </div>
                <span className={`rounded-full px-2.5 py-1 text-[11px] font-medium ring-1 ${badge.className}`} title={member.loadStatusReason}>
                  {badge.label}
                </span>
              </div>

              <div className="mt-4 grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
                {METRICS.map((metric) => {
                  const count = Number(member[metric.countKey] || 0);
                  const itemKey = `${member.userId}:${metric.key}`;
                  const isOpen = expanded === itemKey;
                  return (
                    <button
                      key={metric.key}
                      type="button"
                      onClick={() => setExpanded(isOpen ? null : itemKey)}
                      aria-expanded={isOpen}
                      className="rounded-lg bg-slate-50 px-3 py-2.5 text-left transition hover:bg-slate-100"
                    >
                      <span className={`block text-lg font-semibold tabular-nums ${metric.tone}`}>{count}</span>
                      <span className="mt-0.5 flex items-center justify-between gap-2 text-[11px] text-slate-500">
                        {metric.label}
                        <ChevronDown size={12} className={`transition ${isOpen ? 'rotate-180' : ''}`} />
                      </span>
                    </button>
                  );
                })}
              </div>

              {METRICS.map((metric) => {
                const itemKey = `${member.userId}:${metric.key}`;
                if (expanded !== itemKey) return null;
                return (
                  <div key={itemKey} className="mt-3 rounded-lg bg-slate-50 p-3">
                    <p className="mb-2 text-[11px] font-medium text-slate-500">{metric.label} · 来源任务</p>
                    <TaskRefList tasks={member.metricTasks[metric.key] || []} onOpenTask={onOpenTask} />
                  </div>
                );
              })}

              <p className="mt-3 text-[11px] leading-5 text-slate-400">{member.loadStatusReason}</p>
            </article>
          );
        })}
      </div>
    </section>
  );
}
