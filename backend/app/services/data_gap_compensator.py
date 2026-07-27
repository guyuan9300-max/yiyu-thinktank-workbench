"""[A] V2.6 R3-M4 · DataGapCompensator + ExternalEvidenceCardWriter

顾源源 5/23 R3 场景 4:
> 用户或 AI 在数据中心发现: '客户内部资料显示项目预算已调整,
>   但外部官网/媒体可能仍沿用旧口径.'
> 系统应该调用资讯情报站补证, 写入 external_evidence_cards.
> 但**外部信息不能直接覆盖内部权威事实**, 只能作为支持/冲突/滞后/待确认.

设计:
  · detect_data_gaps(client_id)        — 找客户事实里需要外部补证的 gap
  · find_intelligence_candidates(client_id, gap) — 从 intelligence_candidate_items 找相关
  · DataGapEvidenceStore.create(item, authority_command)
                                       — 携完整来源、范围、ACL 与权威回执写入证据卡
  · evaluate_external_relation(external_value, internal_value)
                                       — 判 supports/conflicts/lags/needs_confirm

L1/L2/L3 来源分级:
  · L1 — 客户官网 / 政府部门官网 (高可信)
  · L2 — 主流媒体 / 行业新闻 (中可信)
  · L3 — 自媒体 / 论坛 / 一般网络 (低可信)
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Protocol

from app.services.data_gap_compensation_contract import (
    DataGapCompensationContractError,
    DataGapCompensationRequest,
    DataGapExecutionContext,
    FrozenDataGapAuthorityReceipt,
    capture_current_write_authority,
)
from app.services.data_gap_evidence_store import (
    DataGapEvidenceCommand,
    DataGapEvidenceReceipt,
    DataGapEvidenceStore,
)

logger = logging.getLogger(__name__)


class _DbLike(Protocol):
    def execute(self, sql: str, params: tuple = ...) -> Any: ...
    def fetchone(self, sql: str, params: tuple = ...) -> Any: ...
    def fetchall(self, sql: str, params: tuple = ...) -> Any: ...
    def run_in_transaction(self, callback: Any, mode: str = "IMMEDIATE") -> Any: ...


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


ExternalRelation = Literal["supports", "conflicts", "lags", "needs_confirm", "unrelated"]
SourceLevel = Literal["L1", "L2", "L3"]


class DataGapCompensationError(RuntimeError):
    """A stable, truthful failure from the compensation pipeline."""

    def __init__(self, code: str, message: str, *, item_results: list[dict] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.item_results = item_results or []


class PersistentDataGapIdempotencyAuthority:
    """Fixed claim + operation + completion protocol for isolated candidates.

    The table is a reviewed physical prerequisite; this class never creates or
    upgrades it.  Claim, business writes and the replayable completion receipt
    are committed by one database transaction.
    """

    __slots__ = ("_db", "_lock", "executions")

    def __init__(self, db: _DbLike) -> None:
        self._db = db
        self._lock = threading.RLock()
        self.executions = 0

    def is_bound_to(self, db: _DbLike) -> bool:
        return self._db is db

    def _execute_once(
        self,
        *,
        request: DataGapCompensationRequest,
        execution_context: DataGapExecutionContext,
        request_hash: str,
        action: str,
        operation: Callable[[], dict],
        replay_authority_validator: Callable[[], None],
    ) -> dict:
        transaction_runner = getattr(self._db, "run_in_transaction", None)
        if not callable(transaction_runner):
            raise DataGapCompensationError(
                "ATOMIC_TRANSACTION_UNAVAILABLE",
                "persistent idempotency requires one database transaction boundary",
            )
        scope = request.scope_claim

        def _run(_connection: Any) -> dict:
            try:
                existing = self._db.fetchone(
                    """SELECT sandbox_id, organization_id, client_id, project_id,
                              action, request_hash, contract_version, state, result_json
                         FROM idempotency_keys_v25 WHERE key=?""",
                    (execution_context.idempotency_key,),
                )
            except Exception as exc:
                raise DataGapCompensationError(
                    "IDEMPOTENCY_AUTHORITY_UNAVAILABLE",
                    "the persistent idempotency ledger is unavailable",
                ) from exc
            expected = {
                "sandbox_id": scope.sandbox_id,
                "organization_id": scope.organization_id,
                "client_id": scope.client_id,
                "project_id": scope.project_id,
                "action": action,
                "request_hash": request_hash,
                "contract_version": scope.contract_version,
            }
            if existing is not None:
                row = dict(existing)
                if any(str(row.get(key) or "") != value for key, value in expected.items()):
                    raise DataGapCompensationError(
                        "IDEMPOTENCY_KEY_CONFLICT",
                        "idempotency key was already claimed for another request",
                    )
                if str(row.get("state") or "") != "completed":
                    raise DataGapCompensationError(
                        "IDEMPOTENCY_INCOMPLETE",
                        "idempotency claim has no committed completion receipt",
                    )
                try:
                    replay = json.loads(str(row.get("result_json") or ""))
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise DataGapCompensationError(
                        "IDEMPOTENCY_RECEIPT_INVALID",
                        "stored idempotency completion receipt is invalid",
                    ) from exc
                if not isinstance(replay, dict):
                    raise DataGapCompensationError(
                        "IDEMPOTENCY_RECEIPT_INVALID",
                        "stored idempotency completion receipt is invalid",
                    )
                replay_authority_validator()
                return replay

            try:
                self._db.execute(
                    """INSERT INTO idempotency_keys_v25(
                           key, sandbox_id, organization_id, client_id, project_id,
                           action, request_hash, contract_version, state, agent_run_id,
                           result_json, completed_at
                       ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, NULL, NULL)""",
                    (
                        execution_context.idempotency_key,
                        scope.sandbox_id,
                        scope.organization_id,
                        scope.client_id,
                        scope.project_id,
                        action,
                        request_hash,
                        scope.contract_version,
                        execution_context.authenticated_actor_id,
                    ),
                )
            except Exception as exc:
                raise DataGapCompensationError(
                    "IDEMPOTENCY_CLAIM_FAILED", "persistent idempotency claim failed"
                ) from exc

            self.executions += 1
            result = operation()
            if not isinstance(result, dict):
                raise DataGapCompensationError(
                    "IDEMPOTENCY_RECEIPT_INVALID",
                    "business operation returned an invalid completion receipt",
                )
            if not _transaction_is_active(self._db):
                raise DataGapCompensationError(
                    "TRANSACTION_BOUNDARY_BROKEN",
                    "business operation ended the idempotency transaction",
                )
            result_json = json.dumps(
                result, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            cursor = self._db.execute(
                """UPDATE idempotency_keys_v25
                      SET state='completed', result_json=?, completed_at=?
                    WHERE key=? AND state='running' AND request_hash=? AND action=?""",
                (
                    result_json,
                    _now_iso(),
                    execution_context.idempotency_key,
                    request_hash,
                    action,
                ),
            )
            if int(getattr(cursor, "rowcount", 0)) != 1:
                raise DataGapCompensationError(
                    "IDEMPOTENCY_COMPLETION_FAILED",
                    "idempotency completion receipt was not committed exactly once",
                )
            completed = self._db.fetchone(
                "SELECT state, result_json FROM idempotency_keys_v25 WHERE key=?",
                (execution_context.idempotency_key,),
            )
            if (
                completed is None
                or str(dict(completed).get("state") or "") != "completed"
                or str(dict(completed).get("result_json") or "") != result_json
            ):
                raise DataGapCompensationError(
                    "IDEMPOTENCY_COMPLETION_FAILED",
                    "idempotency completion receipt could not be verified",
                )
            return json.loads(result_json)

        with self._lock:
            return transaction_runner(_run, mode="IMMEDIATE")


@dataclass
class DataGap:
    """一个数据 gap (缺外部证据或外部口径滞后)."""
    gap_type: str  # "version_diff_vs_external" / "no_external_evidence" / "outdated_external"
    subject: str
    internal_value: str | None = None
    external_value: str | None = None
    related_fact_ids: list[str] = field(default_factory=list)
    severity: str = "medium"
    suggested_action: str = ""


@dataclass
class ExternalEvidenceItem:
    title: str
    snippet: str
    url: str | None = None
    source_level: SourceLevel = "L2"
    relation_to_internal: ExternalRelation = "needs_confirm"
    related_internal_fact_id: str | None = None
    confidence: float = 0.5


# ─── schema ───────────────────────────────────────────


def ensure_external_evidence_schema(db: _DbLike) -> None:
    """V2.6 R3-M4 — external_evidence_cards 沿用 prod 现有 schema, 仅建 data_gaps 表."""
    # external_evidence_cards 是 prod 已存在表, 不重建; 这里只加 R3 兼容列
    for sql in [
        # 现有 schema 用 source_tier (L1/L2/L3), 不重建表
        "ALTER TABLE external_evidence_cards ADD COLUMN relation_to_internal TEXT DEFAULT 'needs_confirm'",
        "ALTER TABLE external_evidence_cards ADD COLUMN related_internal_fact_id TEXT",
    ]:
        try:
            db.execute(sql)
        except Exception:
            pass  # 列已存在
    for sql in [
        """CREATE TABLE IF NOT EXISTS data_gaps (
            id TEXT PRIMARY KEY,
            client_id TEXT,
            gap_type TEXT NOT NULL,
            subject TEXT NOT NULL,
            internal_value TEXT,
            external_value TEXT,
            related_fact_ids_json TEXT NOT NULL DEFAULT '[]',
            severity TEXT NOT NULL DEFAULT 'medium',
            suggested_action TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            detected_at TEXT NOT NULL
        )""",
        """CREATE INDEX IF NOT EXISTS idx_data_gaps_client
           ON data_gaps(client_id, status, detected_at DESC)""",
    ]:
        try:
            db.execute(sql)
        except Exception as exc:
            logger.warning("ensure_external_evidence_schema failed: %s", exc)


# ─── detect gaps ──────────────────────────────────────


def detect_data_gaps(db: _DbLike, client_id: str) -> list[DataGap]:
    """检测客户数据缺口 (需要外部补证).

    场景:
      A. atomic_facts 有 v2 新值 + atomic_facts 也有旧 internet_media 值 → outdated_external
      B. fact_contradictions 含 media_lag 类型 → outdated_external
      C. atomic_facts 高 confidence 但无任何 internet_* 来源 → no_external_evidence
    """
    gaps: list[DataGap] = []

    # A. media_lag 冲突
    try:
        rows = db.fetchall(
            """SELECT fc.id, fc.fact_a_id, fc.fact_b_id,
                      fa.subject_text AS a_subj, fa.value_text AS a_val, fa.source_type AS a_src,
                      fb.subject_text AS b_subj, fb.value_text AS b_val, fb.source_type AS b_src
               FROM fact_contradictions fc
               LEFT JOIN atomic_facts fa ON fa.id = fc.fact_a_id
               LEFT JOIN atomic_facts fb ON fb.id = fc.fact_b_id
               WHERE fc.client_id = ? AND fc.contradiction_type = 'media_lag'""",
            (client_id,),
        )
        for r in rows[:10]:
            d = dict(r)
            gaps.append(DataGap(
                gap_type="outdated_external",
                subject=d["a_subj"] or "",
                internal_value=d.get("b_val") if d.get("b_src", "").startswith("client_") else d.get("a_val"),
                external_value=d.get("a_val") if d.get("a_src", "") == "internet_media" else d.get("b_val"),
                related_fact_ids=[d["fact_a_id"], d["fact_b_id"]],
                severity="medium",
                suggested_action="向客户确认外部口径是否需要同步",
            ))
    except Exception as exc:
        raise DataGapCompensationError(
            "DATA_GAP_DETECTION_QUERY_FAILED",
            "media-lag authority query failed",
        ) from exc

    # B. atomic_facts 缺外部证据 (高 confidence 但无 internet_* 来源)
    try:
        subjs = db.fetchall(
            """SELECT subject_text, COUNT(DISTINCT source_type) AS src_diversity,
                      SUM(CASE WHEN source_type LIKE 'internet_%' THEN 1 ELSE 0 END) AS has_external
               FROM atomic_facts WHERE client_id = ? AND status = 'active' AND confidence >= 0.85
               GROUP BY subject_text
               HAVING has_external = 0 AND src_diversity >= 1
               LIMIT 10""",
            (client_id,),
        )
        for s in subjs:
            d = dict(s)
            gaps.append(DataGap(
                gap_type="no_external_evidence",
                subject=d["subject_text"],
                internal_value=None, external_value=None,
                severity="low",
                suggested_action=f"检索外部官网/媒体确认 {d['subject_text']} 的对外口径",
            ))
    except Exception as exc:
        raise DataGapCompensationError(
            "DATA_GAP_DETECTION_QUERY_FAILED",
            "external-evidence coverage authority query failed",
        ) from exc

    return gaps


def persist_data_gap(db: _DbLike, gap: DataGap, client_id: str) -> str:
    """持久化 gap."""
    gid = f"gap_{uuid.uuid4().hex[:24]}"
    db.execute(
        """INSERT INTO data_gaps (
            id, client_id, gap_type, subject, internal_value, external_value,
            related_fact_ids_json, severity, suggested_action, status, detected_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)""",
        (gid, client_id, gap.gap_type, gap.subject, gap.internal_value, gap.external_value,
         json.dumps(gap.related_fact_ids, ensure_ascii=False),
         gap.severity, gap.suggested_action, _now_iso()),
    )
    return gid


# ─── external evidence card 写入 ────────────────────


def _classify_source_level(source: str, url: str | None = None) -> SourceLevel:
    """L1 (官网/政府) / L2 (主流媒体) / L3 (自媒体)."""
    s = (source or "").lower() + " " + (url or "").lower()
    if any(k in s for k in ["官网", "official", "gov.cn", ".gov.", "政府", "教育部",
                            "民政部", "财政部", "基金会官网"]):
        return "L1"
    if any(k in s for k in ["新华", "人民", "央视", "media", "新闻", "日报", "周刊"]):
        return "L2"
    return "L3"


def _evaluate_relation(external_text: str, internal_value: str | None) -> ExternalRelation:
    """判 supports/conflicts/lags/needs_confirm."""
    if not internal_value:
        return "needs_confirm"
    # 简单规则: 数字命中
    ext_nums = set(re.findall(r"\d+", external_text or ""))
    int_nums = set(re.findall(r"\d+", internal_value or ""))
    if not ext_nums or not int_nums:
        return "needs_confirm"
    if ext_nums & int_nums:
        return "supports"
    # 数字完全不同 → 可能 conflicts 或 lags
    # 简化: 假设内部为最新, 外部为旧 → lags
    return "lags"


# Compatibility alias for focused tests and older internal imports.  Business
# logic below calls the independent persistence-layer type directly.
_EvidenceCardCreator = DataGapEvidenceStore


def _transaction_is_active(db: _DbLike) -> bool:
    connection = getattr(db, "conn", None)
    active = getattr(connection, "in_transaction", None)
    if not isinstance(active, bool):
        raise DataGapCompensationError(
            "TRANSACTION_STATE_UNVERIFIABLE",
            "database transaction state cannot be verified",
        )
    return active


def _harvest_intelligence_for_client(
    db: _DbLike,
    request: DataGapCompensationRequest,
    authority: FrozenDataGapAuthorityReceipt,
    *,
    limit: int = 10,
) -> dict:
    """Consume one strictly parsed request and verify persisted lineage.

    The caller's candidate-to-source binding is only a claim.  A candidate is
    eligible only when the existing canonical document and active source
    registry rows independently prove the same relation.
    """
    if type(authority) is not FrozenDataGapAuthorityReceipt or authority.action_policy is None:
        raise DataGapCompensationError(
            "ACTION_POLICY_RECEIPT_REQUIRED",
            "an exact frozen action policy receipt is required before evidence writes",
        )
    client_id = request.scope_claim.client_id
    candidate_ids = request.candidate_item_ids
    if len(candidate_ids) > max(1, int(limit)):
        raise DataGapCompensationError(
            "CANDIDATE_LIMIT_EXCEEDED", "candidate selection exceeds the bounded request limit"
        )
    if request.scope_claim.project_id:
        # The legacy candidate table only has project_module_id.  The frozen
        # product term is event-line and no authoritative event-line binding is
        # present on this projection yet.  Do not silently revive that alias.
        raise DataGapCompensationError(
            "EVENT_LINE_CANDIDATE_RELATION_UNAVAILABLE",
            "candidate projection has no authoritative event-line relation",
        )
    bindings = {
        item.candidate_item_id: item.source_id
        for item in request.candidate_source_bindings
    }
    placeholders = ",".join("?" for _ in candidate_ids)

    try:
        rows = db.fetchall(
            f"""SELECT candidate.id, candidate.title, candidate.snippet,
                       candidate.url, candidate.data_center_ingest_event_id,
                       source.source_id AS authoritative_source_id,
                       source.lifecycle_version AS source_lifecycle_version,
                       source.content_hash AS source_content_hash,
                       source.org_id AS source_organization_id,
                       source.sandbox_id AS source_sandbox_id
                  FROM intelligence_candidate_items AS candidate
                  JOIN documents AS document
                    ON document.id=candidate.data_center_ingest_event_id
                   AND document.client_id=candidate.client_id
                   AND document.origin_type='intelligence_candidate'
                   AND document.origin_id=candidate.id
                   AND document.lifecycle_status='active'
                   AND document.is_searchable=1
                  JOIN source_registry AS source
                    ON source.raw_reference=('v2doc_' || document.id)
                   AND source.client_id=candidate.client_id
                   AND source.status='active'
                 WHERE candidate.id IN ({placeholders})
                   AND candidate.client_id=?
                   AND candidate.scope_type='client'
                   AND candidate.scope_id=?""",
            (*candidate_ids, client_id, client_id),
        )
    except Exception as exc:
        raise DataGapCompensationError(
            "CANDIDATE_SOURCE_AUTHORITY_UNAVAILABLE",
            "candidate source authority query failed",
        ) from exc

    authority_rows: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        materialized = dict(row)
        authority_rows.setdefault(str(materialized.get("id") or ""), []).append(materialized)
    authority_failures: list[dict[str, Any]] = []
    frozen_sources = {item.source_id: item for item in authority.sources}
    frozen_candidates = {item.candidate_item_id: item for item in authority.candidates}
    for candidate_id in candidate_ids:
        candidates = authority_rows.get(candidate_id, [])
        actual_sources = {
            str(item.get("authoritative_source_id") or "") for item in candidates
        }
        source_id = bindings[candidate_id]
        frozen_source = frozen_sources.get(source_id)
        frozen_candidate = frozen_candidates.get(candidate_id)
        row = candidates[0] if len(candidates) == 1 else {}
        if (
            len(candidates) != 1
            or actual_sources != {source_id}
            or frozen_source is None
            or frozen_candidate is None
            or frozen_candidate.source_id != source_id
            or str(row.get("data_center_ingest_event_id") or "") != frozen_candidate.document_id
            or int(row.get("source_lifecycle_version") or 0) != frozen_source.lifecycle_version
            or str(row.get("source_content_hash") or "") != frozen_source.content_hash
            or str(row.get("source_organization_id") or "") != authority.organization_id
            or str(row.get("source_sandbox_id") or "") != authority.sandbox_id
        ):
            authority_failures.append({
                "candidate_item_id": candidate_id,
                "source_id": bindings[candidate_id],
                "status": "failed",
                "reason": "CANDIDATE_SOURCE_AUTHORITY_MISMATCH",
            })
    if authority_failures:
        raise DataGapCompensationError(
            "CANDIDATE_SOURCE_AUTHORITY_MISMATCH",
            "persisted candidate lineage does not prove the claimed source",
            item_results=authority_failures,
        )

    rows_by_id = {candidate_id: rows[0] for candidate_id, rows in authority_rows.items()}
    evidence_creator = DataGapEvidenceStore(db)
    card_ids: list[str] = []
    item_results: list[dict[str, Any]] = []
    for index, candidate_id in enumerate(candidate_ids):
        r = rows_by_id[candidate_id]
        d = dict(r)
        level = _classify_source_level(d.get("title", "") + " " + (d.get("snippet") or ""), d.get("url"))
        relation = "needs_confirm"  # 默认待确认
        item = ExternalEvidenceItem(
            title=d.get("title", "")[:200],
            snippet=(d.get("snippet") or "")[:500],
            url=d.get("url"),
            source_level=level,
            relation_to_internal=relation,
            confidence=0.5 if level == "L3" else (0.7 if level == "L2" else 0.85),
        )
        savepoint = f"data_gap_candidate_{index}"
        before_count = int(db.fetchone(
            "SELECT COUNT(*) AS count FROM external_evidence_cards"
        )["count"])
        expected_card_id = f"eec_{uuid.uuid4().hex[:24]}"
        source = frozen_sources[str(d["authoritative_source_id"])]
        policy = authority.action_policy
        command = DataGapEvidenceCommand(
            expected_card_id=expected_card_id,
            client_id=client_id,
            candidate_item_id=candidate_id,
            data_center_document_id=str(d["data_center_ingest_event_id"]),
            source_registry_id=source.source_id,
            source_lifecycle_version=source.lifecycle_version,
            organization_id=authority.organization_id,
            sandbox_id=authority.sandbox_id,
            acl_generation=authority.acl_generation,
            knowledge_cutoff=authority.knowledge_cutoff,
            content_hash=source.content_hash,
            authority_receipt_id=authority.authority_receipt_id,
            authority_receipt_version=authority.authority_receipt_version,
            action_policy_receipt_id=policy.policy_receipt_id,
            action_policy_version=policy.policy_version,
        )
        db.execute(f"SAVEPOINT {savepoint}")
        try:
            receipt = evidence_creator.create(item, command)
            if not _transaction_is_active(db):
                raise DataGapCompensationError(
                    "TRANSACTION_BOUNDARY_BROKEN",
                    "evidence writer ended the enclosing transaction",
                )
            if type(receipt) is not DataGapEvidenceReceipt:
                raise RuntimeError("evidence writer returned no exact persistence receipt")
            card_id = receipt.card_id
            if card_id != expected_card_id:
                raise RuntimeError("evidence writer returned an unbound card id")
            committed_row = db.fetchone(
                """SELECT id AS card_id, client_id,
                          topic_candidate_id AS candidate_item_id,
                          data_center_ingest_event_id AS data_center_document_id,
                          source_registry_id, source_lifecycle_version,
                          organization_id, sandbox_id, acl_generation,
                          knowledge_cutoff, content_hash, authority_receipt_id,
                          authority_receipt_version, action_policy_receipt_id,
                          action_policy_version, status
                     FROM external_evidence_cards WHERE id=?""",
                (card_id,),
            )
            if committed_row is None or dict(committed_row) != receipt.__dict__:
                raise RuntimeError("evidence writer returned a mismatched persistence receipt")
            after_count = int(db.fetchone(
                "SELECT COUNT(*) AS count FROM external_evidence_cards"
            )["count"])
            if after_count != before_count + 1:
                raise RuntimeError("evidence writer did not add exactly one physical row")
            db.execute(f"RELEASE SAVEPOINT {savepoint}")
            card_ids.append(card_id)
            item_results.append({
                "candidate_item_id": candidate_id,
                "source_id": str(d["authoritative_source_id"]),
                "status": "committed",
                "external_evidence_card_id": card_id,
                "authority_receipt_id": receipt.authority_receipt_id,
                "authority_receipt_version": receipt.authority_receipt_version,
                "action_policy_receipt_id": receipt.action_policy_receipt_id,
            })
        except DataGapCompensationError as exc:
            if exc.code == "TRANSACTION_BOUNDARY_BROKEN":
                raise
            if not _transaction_is_active(db):
                raise DataGapCompensationError(
                    "TRANSACTION_BOUNDARY_BROKEN",
                    "evidence writer ended the enclosing transaction",
                ) from exc
            db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.execute(f"RELEASE SAVEPOINT {savepoint}")
            logger.warning("evidence card creation failed: %s", exc)
            item_results.append({
                "candidate_item_id": candidate_id,
                "source_id": str(d["authoritative_source_id"]),
                "status": "failed",
                "reason": "EXTERNAL_EVIDENCE_WRITE_FAILED",
            })
        except Exception as exc:
            if not _transaction_is_active(db):
                raise DataGapCompensationError(
                    "TRANSACTION_BOUNDARY_BROKEN",
                    "evidence writer ended the enclosing transaction",
                ) from exc
            db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.execute(f"RELEASE SAVEPOINT {savepoint}")
            logger.warning("evidence card creation failed: %s", exc)
            item_results.append({
                "candidate_item_id": candidate_id,
                "source_id": str(d["authoritative_source_id"]),
                "status": "failed",
                "reason": "EXTERNAL_EVIDENCE_WRITE_FAILED",
            })

    cards_written = len(card_ids)
    failed_count = sum(1 for item in item_results if item["status"] == "failed")
    if cards_written == 0:
        raise DataGapCompensationError(
            "ALL_CANDIDATE_WRITES_FAILED",
            "no candidate evidence card was committed",
            item_results=item_results,
        )
    status = "partial" if failed_count else "success"

    return {
        "status": status,
        "items_found": len(rows_by_id),
        "cards_written": cards_written,
        "cards_failed": failed_count,
        "card_ids": card_ids,
        "item_results": item_results,
        "selection_mode": "stable_candidate_ids",
    }


def _idempotency_request_hash(
    request: DataGapCompensationRequest,
    execution_context: DataGapExecutionContext,
    *,
    action: str,
    limit: int,
) -> str:
    canonical = {
        "action": action,
        "request_content_hash": request.request_content_hash,
        "path_client_id": execution_context.path_client_id,
        "authenticated_actor_id": execution_context.authenticated_actor_id,
        "active_sandbox_id": execution_context.active_sandbox_id,
        "candidate_limit": max(1, int(limit)),
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _execute_idempotently(
    authority: PersistentDataGapIdempotencyAuthority | None,
    db: _DbLike,
    request: DataGapCompensationRequest,
    execution_context: DataGapExecutionContext,
    *,
    action: str,
    limit: int,
    operation: Callable[[], dict],
    replay_authority_validator: Callable[[], None],
) -> dict:
    if (
        type(authority) is not PersistentDataGapIdempotencyAuthority
        or not authority.is_bound_to(db)
    ):
        raise DataGapCompensationError(
            "IDEMPOTENCY_AUTHORITY_UNAVAILABLE",
            "a persistent atomic idempotency authority is required",
        )
    # Deliberately private: only the reviewed service boundary may supply the
    # callback.  This reduces accidental extension points, but is not a Python
    # process security boundary; the formal route therefore remains locked.
    result = authority._execute_once(
        request=request,
        execution_context=execution_context,
        request_hash=_idempotency_request_hash(
            request, execution_context, action=action, limit=limit
        ),
        action=action,
        operation=operation,
        replay_authority_validator=replay_authority_validator,
    )
    if not isinstance(result, dict):
        raise DataGapCompensationError(
            "IDEMPOTENCY_RECEIPT_INVALID",
            "idempotency authority returned an invalid replay result",
        )
    return result


def _capture_authority_receipt(
    db: _DbLike,
    request: DataGapCompensationRequest,
    execution_context: DataGapExecutionContext,
) -> FrozenDataGapAuthorityReceipt:
    return capture_current_write_authority(
        db,
        request,
        path_client_id=execution_context.path_client_id,
        authenticated_actor_id=execution_context.authenticated_actor_id,
        active_sandbox_id=execution_context.active_sandbox_id,
    )


def _assert_authority_unchanged(
    db: _DbLike,
    request: DataGapCompensationRequest,
    execution_context: DataGapExecutionContext,
    before: FrozenDataGapAuthorityReceipt,
) -> None:
    try:
        after = _capture_authority_receipt(db, request, execution_context)
    except DataGapCompensationContractError as exc:
        raise DataGapCompensationError(
            "AUTHORITY_RECEIPT_CHANGED_DURING_WRITE",
            "authority became invalid during the write transaction",
        ) from exc
    if after != before:
        raise DataGapCompensationError(
            "AUTHORITY_RECEIPT_CHANGED_DURING_WRITE",
            "authority changed during the write transaction",
        )


def _assert_replay_authority_still_current(
    db: _DbLike,
    request: DataGapCompensationRequest,
    execution_context: DataGapExecutionContext,
) -> None:
    try:
        _capture_authority_receipt(db, request, execution_context)
    except DataGapCompensationContractError as exc:
        raise DataGapCompensationError(
            "IDEMPOTENCY_REPLAY_AUTHORITY_CHANGED",
            "stored idempotency result cannot be replayed because current authority changed",
        ) from exc


def harvest_intelligence_for_client(
    db: _DbLike,
    request: DataGapCompensationRequest,
    execution_context: DataGapExecutionContext,
    *,
    limit: int = 10,
    idempotency_authority: PersistentDataGapIdempotencyAuthority | None = None,
) -> dict:
    """Public entry: revalidate authority inside its own BEGIN IMMEDIATE boundary."""
    if not isinstance(request, DataGapCompensationRequest):
        raise TypeError("request must be a strictly parsed DataGapCompensationRequest")
    if not isinstance(execution_context, DataGapExecutionContext):
        raise TypeError("execution_context must be a server-derived DataGapExecutionContext")
    def _run(_connection: Any) -> dict:
        before = _capture_authority_receipt(db, request, execution_context)
        result = _harvest_intelligence_for_client(db, request, before, limit=limit)
        _assert_authority_unchanged(db, request, execution_context, before)
        return result

    return _execute_idempotently(
        idempotency_authority,
        db,
        request,
        execution_context,
        action="harvest_external_evidence",
        limit=limit,
        operation=lambda: _run(None),
        replay_authority_validator=lambda: _assert_replay_authority_still_current(
            db, request, execution_context
        ),
    )


# ─── 主入口 ──────────────────────────────────────────


def run_data_gap_pipeline(
    db: _DbLike,
    request: DataGapCompensationRequest,
    execution_context: DataGapExecutionContext,
    *,
    idempotency_authority: PersistentDataGapIdempotencyAuthority | None = None,
) -> dict:
    """Detect and compensate within one existing database transaction.

    A total evidence-write failure raises from inside this boundary, so both
    newly detected gaps and evidence writes roll back together.  A genuine
    partial result commits only the successful cards and returns item receipts.
    """
    if not isinstance(request, DataGapCompensationRequest):
        raise TypeError("request must be a strictly parsed DataGapCompensationRequest")
    if not isinstance(execution_context, DataGapExecutionContext):
        raise TypeError("execution_context must be a server-derived DataGapExecutionContext")
    def _run(_connection: Any) -> dict:
        before = _capture_authority_receipt(db, request, execution_context)
        client_id = request.scope_claim.client_id
        gaps = detect_data_gaps(db, client_id)
        gap_ids = [persist_data_gap(db, gap, client_id) for gap in gaps]
        harvest = _harvest_intelligence_for_client(db, request, before)
        result = {
            "status": "partial" if harvest.get("status") == "partial" else "success",
            "gaps_detected": len(gaps),
            "gap_ids": gap_ids,
            "gap_details": [
                {
                    "type": gap.gap_type,
                    "subject": gap.subject,
                    "internal": gap.internal_value,
                    "external": gap.external_value,
                    "action": gap.suggested_action,
                }
                for gap in gaps
            ],
            "external_harvest": harvest,
        }
        _assert_authority_unchanged(db, request, execution_context, before)
        return result

    return _execute_idempotently(
        idempotency_authority,
        db,
        request,
        execution_context,
        action="run_data_gap_pipeline",
        limit=10,
        operation=lambda: _run(None),
        replay_authority_validator=lambda: _assert_replay_authority_still_current(
            db, request, execution_context
        ),
    )
