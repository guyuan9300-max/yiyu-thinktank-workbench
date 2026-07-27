"""FactExtractRunner — 深读 worker 的"事实抽取"阶段(meeting-spine ② 基石)。

把已入库的 v2_document 交给 DocumentLLMExtractor 抽 atomic_facts。因为走的是
IngestPipeline.ingest, 所以:
  - Phase0 的 speaker 解析钩子(speaker_person_id → speaker_entity_id)在此通电;
  - Phase1③ 的客户名册注入(extract prompt)在此通电。
产出 atomic_facts 后, IngestPipeline 末尾的 _v25_maybe_derive 自动派生
commitments / event_line_activities → /next-steps reconcile → 优化下一步, 整链闭合。

task.payload_json: {"source_v2_document_id": "...", "source_client_id": "..."}
成功 return result dict(写入 local_model_tasks.result_json);失败抛异常, 外层
local_model_optimizer 负责 mark_failed + 按 attempts/max_attempts 重试。
幂等: 由入队层 UNIQUE(task_type, knowledge_document_id, input_hash) 保证。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any
from uuid import uuid4

from app.db import Database

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _parse_payload(task: dict[str, object]) -> dict[str, Any]:
    raw = task.get("payload_json") or "{}"
    try:
        payload = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        payload = {}
    return payload if isinstance(payload, dict) else {}


def _freeze_legacy_fact_authority(
    db: Database,
    *,
    v2_document_id: str,
    client_id: str,
) -> tuple[str, int, str, Any]:
    """Freeze the same active/queryable authority used by every reader.

    The legacy per-document lane predates import-batch receipts.  It may still
    run only for an explicitly reconciled legacy document, and it must never
    infer write authority from ``v2_documents.parse_status`` alone.
    """
    from app.services.active_queryable_authority import (
        ActiveQueryableError,
        require_active_queryable_document,
    )

    rows = db.fetchall(
        """
        SELECT d.id AS document_id, d.client_id,
               c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
          FROM v2_documents vd
          JOIN documents d
            ON d.id=vd.document_id AND d.client_id=vd.client_id
          JOIN clients c ON c.id=d.client_id
          JOIN sandboxes s ON s.id=c.sandbox_id
         WHERE vd.id=? AND d.client_id=?
        """,
        (v2_document_id, client_id),
    )
    if len(rows) != 1:
        raise ActiveQueryableError(
            "fact_extract_document_scope_ambiguous",
            "事实抽取资料缺少唯一的组织、沙箱或客户范围，已停止写入",
        )
    scope_row = dict(rows[0])
    document_id = str(scope_row["document_id"] or "").strip()
    actor_scope = {
        "actor_id": "system:legacy-fact-extract-runner",
        "organization_id": str(scope_row["organization_id"] or "").strip(),
        "sandbox_id": str(scope_row["sandbox_id"] or "").strip(),
        "client_id": client_id,
    }
    frozen_receipt = require_active_queryable_document(
        db,
        actor_scope=actor_scope,
        client_id=client_id,
        document_id=document_id,
        require_semantic=False,
    )
    if frozen_receipt.v2_document_id != v2_document_id:
        raise ActiveQueryableError(
            "fact_extract_projection_mismatch",
            "事实抽取资料与统一有效回执不一致，已停止写入",
        )

    source_id = ""
    if frozen_receipt.activation_attempt_id:
        attempt = db.fetchone(
            "SELECT source_registry_id FROM import_activation_attempts WHERE attempt_id=?",
            (frozen_receipt.activation_attempt_id,),
        )
        source_id = str(attempt["source_registry_id"] or "").strip() if attempt else ""
    elif len(frozen_receipt.source_versions) == 1:
        source_id = next(iter(frozen_receipt.source_versions))
    if source_id not in frozen_receipt.source_versions:
        raise ActiveQueryableError(
            "fact_extract_authority_source_ambiguous",
            "事实抽取资料没有唯一、可冻结的权威来源，已停止写入",
        )

    frozen_source_version = int(frozen_receipt.source_versions[source_id])
    source = db.fetchone(
        """
        SELECT content_hash FROM source_registry
         WHERE source_id=? AND client_id=? AND org_id=? AND sandbox_id=?
           AND status='active' AND lifecycle_version=?
        """,
        (
            source_id,
            client_id,
            actor_scope["organization_id"],
            actor_scope["sandbox_id"],
            frozen_source_version,
        ),
    )
    frozen_source_hash = str(source["content_hash"] or "").strip() if source else ""
    if not frozen_source_hash:
        raise ActiveQueryableError(
            "fact_extract_source_hash_missing",
            "事实抽取来源缺少不可变内容指纹，已停止写入",
        )

    def authority_write_guard() -> None:
        current = require_active_queryable_document(
            db,
            actor_scope=actor_scope,
            client_id=client_id,
            document_id=document_id,
            require_semantic=False,
            expected_version_number=frozen_receipt.version_number,
        )
        frozen_identity = (
            frozen_receipt.document_id,
            frozen_receipt.v2_document_id,
            frozen_receipt.knowledge_document_id,
            frozen_receipt.version_chain_id,
            frozen_receipt.version_number,
            frozen_receipt.activation_attempt_id,
            frozen_receipt.activation_generation,
            dict(frozen_receipt.source_versions),
        )
        current_identity = (
            current.document_id,
            current.v2_document_id,
            current.knowledge_document_id,
            current.version_chain_id,
            current.version_number,
            current.activation_attempt_id,
            current.activation_generation,
            dict(current.source_versions),
        )
        source_now = db.fetchone(
            """
            SELECT content_hash FROM source_registry
             WHERE source_id=? AND client_id=? AND org_id=? AND sandbox_id=?
               AND status='active' AND lifecycle_version=?
            """,
            (
                source_id,
                client_id,
                actor_scope["organization_id"],
                actor_scope["sandbox_id"],
                frozen_source_version,
            ),
        )
        if (
            current_identity != frozen_identity
            or source_now is None
            or str(source_now["content_hash"] or "").strip() != frozen_source_hash
        ):
            raise ActiveQueryableError(
                "fact_extract_frozen_authority_changed",
                "事实抽取期间资料版本、来源授权或内容已经变化，已撤销本次写入",
            )

    authority_write_guard()
    return source_id, frozen_source_version, frozen_source_hash, authority_write_guard


def process(
    db: Database,
    ai_service: Any,
    task: dict[str, object],
    *,
    background_work_dispatcher: Any | None = None,
) -> dict[str, object]:
    """供 local_model_optimizer worker dispatch 调用。

    成功返回 result_json dict;失败抛异常(外层 mark_failed + 重试计数)。
    """
    payload = _parse_payload(task)
    v2_document_id = str(
        payload.get("source_v2_document_id") or task.get("knowledge_document_id") or ""
    ).strip()
    client_id = str(payload.get("source_client_id") or task.get("client_id") or "").strip()
    if not v2_document_id:
        raise RuntimeError("fact_extract_runner: payload 缺 source_v2_document_id")

    from app.services.task_runners.router import document_uses_batch_fact_derivation

    if document_uses_batch_fact_derivation(db, v2_document_id):
        return {
            "v2DocumentId": v2_document_id,
            "clientId": client_id,
            "status": "superseded_by_import_batch_derivation",
            "factsWritten": 0,
            "factsSkippedDuplicate": 0,
            "factsSkippedGeneral": 0,
            "factsFailed": 0,
            "updateRelations": {},
            "layerCoverage": {},
            "extractionSummary": "该导入资料由整批事实派生主线统一处理",
            "errors": [],
            "ranAt": _now_iso(),
        }

    if not client_id:
        raise RuntimeError("fact_extract_runner: payload 缺 source_client_id")

    (
        authoritative_source_id,
        authoritative_source_version,
        authoritative_source_hash,
        authority_write_guard,
    ) = _freeze_legacy_fact_authority(
        db,
        v2_document_id=v2_document_id,
        client_id=client_id,
    )

    # 延迟 import 避免循环依赖(document_llm_extractor → ingest_pipeline 链较重)
    from app.services.document_llm_extractor import DocumentLLMExtractor

    extractor = DocumentLLMExtractor(
        db,
        ai_service,
        background_work_dispatcher=background_work_dispatcher,
    )
    ai_session_id = f"deepread_fact_{uuid4().hex[:10]}"
    result = extractor.extract_from_document(
        v2_document_id=v2_document_id,
        ai_session_id=ai_session_id,
        actor_id="deep_read_worker",
        client_id_override=client_id or None,
        authoritative_source_registry_id=authoritative_source_id,
        authoritative_source_lifecycle_version=authoritative_source_version,
        authoritative_source_content_hash=authoritative_source_hash,
        authority_write_guard=authority_write_guard,
    )

    return {
        "v2DocumentId": v2_document_id,
        "clientId": client_id,
        "factsWritten": result.facts_written,
        "factsSkippedDuplicate": result.facts_skipped_duplicate,
        "factsSkippedGeneral": result.facts_skipped_general,
        "factsFailed": result.facts_failed,
        "updateRelations": result.update_relations,
        "layerCoverage": result.layer_coverage,
        "extractionSummary": result.extraction_summary,
        "errors": result.errors[:5],
        "ranAt": _now_iso(),
    }


__all__ = ["process"]
