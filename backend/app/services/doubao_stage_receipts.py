"""豆包多阶段加工的持久、最小化、可审计运行回执。

回执的目标是证明“哪个冻结版本、使用哪些授权来源、经过哪个指令版本和模型、得到
什么结构化结果状态”，不会保存原文、完整提示词或模型正文。它属于控制与审计平面，
永远不能成为第二套业务真值，也不能把模型输出自动升级成客观事实。

当前 v1 仍是观察性回执：``completed`` 尚未强制要求非空组织/沙箱、来源生命周期版本、
指令版本、模型版本和质量门，运行编号也不是业务幂等键，``input_manifest_hash`` 只覆盖
来源清单。因此缺少任一严格字段的记录只能解释为 ``legacy_unverified/partial``，不能
作为生产阶段完成、同源 A/B 或数据写回正确的认证证据。

尚不能把回执与业务发布放入同一事务的调用方可以使用
``try_record_doubao_stage_run``，但这种回执只能用于观察，不能改变业务成功与否。
未来优化指令时必须保留阶段编号、指令版本、输入来源清单、输出哈希和质量门，才能
完成旧版/新版同源 A/B，而不是凭感觉调参。

长期导航见 ``docs/益语智库数据库高速公路-中文维护导航.md``。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping


logger = logging.getLogger(__name__)

CONTRACT_VERSION = "doubao-stage-run-receipt-v1"
VALID_STATUSES = {"completed", "partial", "fallback", "refused", "failed"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def content_hash(value: Any) -> str:
    """Return a stable SHA-256 without persisting the underlying content."""

    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _clean_ids(values: Iterable[Any] | None) -> list[str]:
    return sorted({str(value).strip() for value in (values or []) if str(value).strip()})


def _normalise_sources(values: Iterable[Mapping[str, Any]] | None) -> list[dict[str, str]]:
    sources: list[dict[str, str]] = []
    for value in values or []:
        source_id = str(value.get("source_id") or value.get("id") or "").strip()
        source_version = str(value.get("source_version") or value.get("version") or "").strip()
        if not source_id:
            continue
        sources.append(
            {
                "source_type": str(value.get("source_type") or value.get("type") or "unknown").strip(),
                "source_id": source_id,
                "source_version": source_version,
                "lifecycle_version": str(value.get("lifecycle_version") or "").strip(),
                "content_hash": str(value.get("content_hash") or "").strip(),
            }
        )
    return sorted(sources, key=lambda item: (item["source_type"], item["source_id"], item["source_version"]))


def ensure_doubao_stage_receipt_schema(db: Any) -> None:
    # Use individual statements so callers already inside a business
    # transaction are not accidentally committed by sqlite ``executescript``.
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS doubao_stage_run_receipts (
            run_id TEXT PRIMARY KEY,
            contract_version TEXT NOT NULL,
            stage_id TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            template_version TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT '',
            model_name TEXT NOT NULL DEFAULT '',
            model_snapshot TEXT NOT NULL DEFAULT '',
            sandbox_id TEXT NOT NULL DEFAULT '',
            organization_id TEXT NOT NULL DEFAULT '',
            client_id TEXT NOT NULL DEFAULT '',
            project_scope_json TEXT NOT NULL DEFAULT '[]',
            person_scope_json TEXT NOT NULL DEFAULT '[]',
            time_scope_json TEXT NOT NULL DEFAULT '{}',
            scope_summary_json TEXT NOT NULL DEFAULT '{}',
            input_sources_json TEXT NOT NULL DEFAULT '[]',
            input_manifest_hash TEXT NOT NULL,
            output_hash TEXT NOT NULL DEFAULT '',
            quality_gate_status TEXT NOT NULL DEFAULT '',
            quality_gate_json TEXT NOT NULL DEFAULT '{}',
            write_action TEXT NOT NULL DEFAULT 'none',
            write_status TEXT NOT NULL DEFAULT 'not_applicable',
            write_receipt_json TEXT NOT NULL DEFAULT '{}',
            duration_ms INTEGER,
            input_tokens INTEGER,
            output_tokens INTEGER,
            total_tokens INTEGER,
            cost_amount REAL,
            cost_currency TEXT,
            status TEXT NOT NULL,
            error_code TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            parent_run_id TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL,
            completed_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            CHECK(status IN ('completed', 'partial', 'fallback', 'refused', 'failed'))
        )
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_doubao_stage_receipts_scope
            ON doubao_stage_run_receipts(sandbox_id, organization_id, client_id, stage_id, created_at DESC)
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_doubao_stage_receipts_parent
            ON doubao_stage_run_receipts(parent_run_id, created_at DESC)
        """
    )


def resolve_client_scope(db: Any, client_id: str) -> tuple[str, str]:
    """Resolve sandbox and organisation without inventing a missing scope."""

    normalized_client_id = str(client_id or "").strip()
    if not normalized_client_id:
        return "", ""
    row = db.fetchone("SELECT sandbox_id FROM clients WHERE id=?", (normalized_client_id,))
    sandbox_id = str(row["sandbox_id"] or "").strip() if row else ""
    if not sandbox_id:
        return "", ""
    try:
        sandbox = db.fetchone("SELECT organization_id FROM sandboxes WHERE id=?", (sandbox_id,))
        organization_id = str(sandbox["organization_id"] or "").strip() if sandbox else ""
    except Exception:
        organization_id = ""
    return sandbox_id, organization_id


def model_identity(ai_service: Any | None) -> tuple[str, str, str]:
    if ai_service is None:
        return "", "", ""
    try:
        health = ai_service.get_health() if hasattr(ai_service, "get_health") else None
        provider = str(getattr(health, "provider", "") or "")
        model = str(getattr(health, "model", "") or "")
        snapshot = str(getattr(health, "fingerprint", "") or "")
        if provider or model:
            return provider, model, snapshot
    except Exception:
        pass
    provider = str(ai_service.current_provider() if hasattr(ai_service, "current_provider") else "")
    model = str(ai_service.current_model() if hasattr(ai_service, "current_model") else "")
    return provider, model, ""


def record_doubao_stage_run(
    db: Any,
    *,
    stage_id: str,
    prompt_version: str,
    template_version: str,
    ai_service: Any | None = None,
    provider: str = "",
    model_name: str = "",
    model_snapshot: str = "",
    sandbox_id: str = "",
    organization_id: str = "",
    client_id: str = "",
    project_ids: Iterable[Any] | None = None,
    person_ids: Iterable[Any] | None = None,
    time_scope: Mapping[str, Any] | None = None,
    input_sources: Iterable[Mapping[str, Any]] | None = None,
    output: Any | None = None,
    output_hash: str = "",
    quality_gate_status: str = "",
    quality_gate: Mapping[str, Any] | None = None,
    write_action: str = "none",
    write_status: str = "not_applicable",
    write_receipt: Mapping[str, Any] | None = None,
    status: str,
    error_code: str = "",
    error_message: str = "",
    parent_run_id: str = "",
    started_at: str | None = None,
    started_monotonic: float | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    total_tokens: int | None = None,
    cost_amount: float | None = None,
    cost_currency: str | None = None,
) -> str:
    normalized_status = str(status or "").strip()
    if normalized_status not in VALID_STATUSES:
        raise ValueError(f"invalid Doubao stage status: {normalized_status}")
    if not str(stage_id or "").strip():
        raise ValueError("stage_id is required")

    ensure_doubao_stage_receipt_schema(db)
    resolved_sandbox, resolved_org = resolve_client_scope(db, client_id)
    sandbox_id = str(sandbox_id or resolved_sandbox).strip()
    organization_id = str(organization_id or resolved_org).strip()
    identity = model_identity(ai_service)
    provider = str(provider or identity[0]).strip()
    model_name = str(model_name or identity[1]).strip()
    model_snapshot = str(model_snapshot or identity[2]).strip()
    sources = _normalise_sources(input_sources)
    projects = _clean_ids(project_ids)
    persons = _clean_ids(person_ids)
    time_value = dict(time_scope or {})
    scope_summary = {
        "project_count": len(projects),
        "person_count": len(persons),
        "has_time_scope": bool(time_value),
        "input_source_count": len(sources),
    }
    completed_at = _now()
    duration_ms = None
    if started_monotonic is not None:
        duration_ms = max(0, round((time.perf_counter() - started_monotonic) * 1000))
    run_id = f"dsr_{uuid.uuid4().hex}"
    resolved_output_hash = str(output_hash or "").strip()
    if not resolved_output_hash and output is not None:
        resolved_output_hash = content_hash(output)
    db.execute(
        """
        INSERT INTO doubao_stage_run_receipts(
            run_id, contract_version, stage_id, prompt_version, template_version,
            provider, model_name, model_snapshot, sandbox_id, organization_id, client_id,
            project_scope_json, person_scope_json, time_scope_json, scope_summary_json,
            input_sources_json, input_manifest_hash, output_hash,
            quality_gate_status, quality_gate_json, write_action, write_status,
            write_receipt_json, duration_ms, input_tokens, output_tokens, total_tokens,
            cost_amount, cost_currency, status, error_code, error_message, parent_run_id,
            started_at, completed_at, created_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id, CONTRACT_VERSION, str(stage_id).strip(), str(prompt_version or "").strip(),
            str(template_version or "").strip(), provider, model_name, model_snapshot,
            sandbox_id, organization_id, str(client_id or "").strip(), _canonical_json(projects),
            _canonical_json(persons), _canonical_json(time_value), _canonical_json(scope_summary),
            _canonical_json(sources), content_hash(sources), resolved_output_hash,
            str(quality_gate_status or "").strip(), _canonical_json(dict(quality_gate or {})),
            str(write_action or "none").strip(), str(write_status or "not_applicable").strip(),
            _canonical_json(dict(write_receipt or {})), duration_ms, input_tokens, output_tokens,
            total_tokens, cost_amount, cost_currency, normalized_status, str(error_code or "").strip(),
            str(error_message or "")[:1000], str(parent_run_id or "").strip(),
            str(started_at or completed_at), completed_at, completed_at,
        ),
    )
    return run_id


def try_record_doubao_stage_run(db: Any, **kwargs: Any) -> str | None:
    """Best-effort bridge for pre-transactional callers.

    This deliberately never turns an otherwise valid user-facing operation
    into a failure.  Memory-writing stages must later promote this call into
    their publication transaction before claiming full P0 compliance.
    """

    try:
        return record_doubao_stage_run(db, **kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[doubao-stage-receipt] write failed for %s: %s", kwargs.get("stage_id"), exc)
        return None
