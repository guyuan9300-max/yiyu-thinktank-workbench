import React from 'react';
import { AlertTriangle, Database, ShieldCheck } from 'lucide-react';

import type {
  DataCenterContextConsumerResult,
  DataCenterDiagnosticState,
} from '../../../shared/dataCenterContextSnapshot.js';
import {
  SMART_TASK_DOMAIN_CONTRACT_ID,
  SMART_TASK_DOMAIN_CONTRACT_LABEL,
  SMART_TASK_WRITE_GATE,
} from '../../../shared/smartTaskDraft.js';

export interface SmartTaskContextDiagnosticsProps {
  view?: DataCenterContextConsumerResult | null;
}

const STATE_LABELS: Record<DataCenterContextConsumerResult['contextState'], string> = {
  loading: '正在读取',
  ready: '快照就绪',
  empty: '没有可用资料',
  blocked: '需要确认',
  failed: '读取失败',
  invalid: '合同无效',
};

const FIELD_STATE_LABELS: Record<DataCenterDiagnosticState, string> = {
  confirmed: '已确认',
  candidate: '候选',
  blocked: '待确认',
  rejected: '已拒绝',
  invalid: '不可用',
};

function displayValue(value: unknown): string {
  if (Array.isArray(value)) return value.map((item) => String(item)).join('、');
  if (value === null || value === undefined || value === '') return '未提供';
  if (typeof value === 'object') return '结构化内容';
  return String(value);
}

/** 只读展示 DCCS 字段依据，不包含导入或提交动作。 */
export function SmartTaskContextDiagnostics({ view }: SmartTaskContextDiagnosticsProps) {
  if (!view) {
    return (
      <section
        aria-label="数据中心补全状态"
        data-smart-task-context="not-connected"
        data-write-gate={SMART_TASK_WRITE_GATE}
        data-task-domain-contract={SMART_TASK_DOMAIN_CONTRACT_ID}
        className="shrink-0 border-b border-amber-100 bg-amber-50/70 px-5 py-2.5 text-[11px] text-amber-900"
      >
        <div className="flex items-center gap-2 font-semibold">
          <Database size={13} />
          数据中心补全：等待只读接口
        </div>
        <p className="mt-1 text-amber-800/80">
          当前仅依据原文生成；不会扫描数据库，也不会按名称自动绑定。请在文档中确认负责人、客户、项目和日期。
        </p>
        <p className="mt-1 text-amber-800/70">
          {SMART_TASK_DOMAIN_CONTRACT_LABEL} · 正式导入保持锁定
        </p>
      </section>
    );
  }

  const blocked = view.contextState !== 'ready' || view.isStale || !view.contractAccepted;
  return (
    <section
      aria-label="数据中心补全状态"
      data-smart-task-context={view.contextState}
      data-write-gate={SMART_TASK_WRITE_GATE}
      data-context-write-gate={view.writeGate}
      data-task-domain-contract={SMART_TASK_DOMAIN_CONTRACT_ID}
      data-contract-manifest={view.contractManifestSha256}
      className={`shrink-0 border-b px-5 py-2.5 text-[11px] ${
        blocked ? 'border-amber-100 bg-amber-50/70 text-amber-900' : 'border-emerald-100 bg-emerald-50/70 text-emerald-900'
      }`}
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 font-semibold">
        {blocked ? <AlertTriangle size={13} /> : <ShieldCheck size={13} />}
        <span>数据中心补全：{STATE_LABELS[view.contextState]}</span>
        {view.snapshotVersion && <span className="font-normal opacity-70">快照 {view.snapshotVersion}</span>}
        {view.knowledgeCutoff && <span className="font-normal opacity-70">资料截止 {view.knowledgeCutoff}</span>}
        <span className="font-normal opacity-70">{SMART_TASK_DOMAIN_CONTRACT_LABEL}</span>
        <span className="ml-auto font-normal opacity-70">正式导入：锁定</span>
      </div>
      {view.issues.length > 0 && (
        <p className="mt-1 opacity-80">{view.issues[0].message}</p>
      )}
      {view.fields.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-1.5" aria-label="字段补全依据">
          {view.fields.map((field) => (
            <span
              key={field.fieldId}
              title={`依据：${field.basis}；证据：${field.evidenceRefIds.join('、') || '无'}；稳定编号：${field.stableId || '无'}`}
              className="rounded-md border border-current/10 bg-white/70 px-2 py-1"
            >
              {field.label}：{displayValue(field.value)} · {FIELD_STATE_LABELS[field.diagnosticState]}
            </span>
          ))}
        </div>
      )}
    </section>
  );
}

export default SmartTaskContextDiagnostics;
