"""Immutable root contract for one import batch's derived processing.

The document activation outbox is deliberately document-scoped.  Expensive
derived work, however, must be scheduled once for the *whole import* rather
than once per document.  This module establishes that boundary without
executing any AI, broadcast, or projection work.

It reuses ``knowledge_jobs`` as the sole durable job transport.  A newly
registered root stays in ``registered`` (and is therefore invisible to the
existing generic ``queued`` worker) until a future batch runner explicitly
adopts this contract.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)
from app.services.import_activation_attempts import (
    require_import_activation_attempt_schema,
)
from app.services.document_activation_outbox import (
    DOCUMENT_ACTIVATION_LOCAL_BRANCHES,
)


CONTRACT_VERSION = "yiyu.import-batch-derivation-root.v1"
JOB_TYPE = "import_batch_derivation_root_v1"
RULE_VERSION_DEFAULT = "data-highway-derived-memory-v1"
REGISTERED_STATUS = "registered"
KNOWN_STATUSES = frozenset(
    {"registered", "queued", "running", "completed", "failed", "canceled"}
)
NOT_READY_CODES = frozenset(
    {
        "batch_derivation_import_not_completed",
        "batch_derivation_no_activation_receipts",
        "batch_derivation_activation_unsettled",
        "batch_derivation_no_authoritative_documents",
        "batch_derivation_import_count_mismatch",
        "batch_derivation_local_branches_missing",
        "batch_derivation_local_branches_incomplete",
        "batch_derivation_document_not_authoritative",
    }
)

_IDENTITY_FIELDS = frozenset(
    {
        "organizationId",
        "sandboxId",
        "clientId",
        "importId",
        "sourceSetHash",
        "ruleVersion",
    }
)
_SOURCE_FIELDS = frozenset(
    {
        "documentId",
        "v2DocumentId",
        "knowledgeDocumentId",
        "versionChainId",
        "versionNumber",
        "activationAttemptId",
        "activationGeneration",
        "sourceRegistryIds",
        "sourceLifecycleVersions",
        "sourceContentHashes",
    }
)
_PAYLOAD_FIELDS = frozenset(
    {"contractVersion", "rootJobId", "identityHash", "identity", "sources"}
)


class ImportBatchDerivationError(RuntimeError):
    """The batch cannot be proven safe to register."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ImportBatchDerivationIdentityConflict(ImportBatchDerivationError):
    """The same import root was replayed with different immutable inputs."""


@dataclass(frozen=True)
class ImportBatchDerivationRoot:
    job_id: str
    status: str
    organization_id: str
    sandbox_id: str
    client_id: str
    import_id: str
    source_set_hash: str
    rule_version: str
    document_count: int
    sources: tuple[Mapping[str, Any], ...]


class _ConnectionView:
    """Expose the read helpers expected by the shared authority gate."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def execute(self, query: str, params: Sequence[Any] = ()) -> Any:
        return self.conn.execute(query, tuple(params))

    def fetchone(self, query: str, params: Sequence[Any] = ()) -> Any | None:
        return self.conn.execute(query, tuple(params)).fetchone()

    def fetchall(self, query: str, params: Sequence[Any] = ()) -> list[Any]:
        return list(self.conn.execute(query, tuple(params)).fetchall())

    def scalar(self, query: str, params: Sequence[Any] = ()) -> Any:
        row = self.fetchone(query, params)
        return None if row is None else row[0]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _required(value: Any, *, code: str, label: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ImportBatchDerivationError(code, f"{label}不能为空")
    return normalized


def ensure_schema(db: Any) -> None:
    """Ensure only existing shared job/activation infrastructure.

    No queue or business table is created by this module.  The additive
    activation ledger is reused so the root can be based solely on committed
    documents.
    """

    require_import_activation_attempt_schema(db)
    row = db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_jobs'"
    )
    if row is None:
        raise ImportBatchDerivationError(
            "batch_derivation_job_schema_missing",
            "统一任务表尚未初始化，不能登记批次派生任务",
        )


def _root_job_id(identity_base: Mapping[str, str]) -> str:
    # The logical row is unique per organization/sandbox/client/import.  The
    # source set and rule version live in the frozen identity and therefore
    # conflict on replay instead of silently creating a second root.
    digest = _sha256({"contractVersion": CONTRACT_VERSION, **identity_base})
    return f"ibdr_{digest[:40]}"


def _scope_and_import(
    view: _ConnectionView,
    *,
    organization_id: str,
    sandbox_id: str,
    client_id: str,
    import_id: str,
) -> Any:
    row = view.fetchone(
        """
        SELECT i.id AS import_id, i.status AS import_status,
               COALESCE(i.imported_count, 0) AS imported_count,
               i.client_id, c.sandbox_id,
               COALESCE(s.organization_id, '') AS organization_id,
               s.status AS sandbox_status
          FROM imports i
          JOIN clients c ON c.id=i.client_id
          JOIN sandboxes s ON s.id=c.sandbox_id
         WHERE i.id=?
        """,
        (import_id,),
    )
    if row is None:
        raise ImportBatchDerivationError(
            "batch_derivation_import_missing", "找不到需要派生的导入批次"
        )
    if str(row["client_id"] or "") != client_id:
        raise ImportBatchDerivationError(
            "batch_derivation_client_mismatch", "导入批次不属于指定客户"
        )
    if str(row["sandbox_id"] or "") != sandbox_id:
        raise ImportBatchDerivationError(
            "batch_derivation_sandbox_mismatch", "导入批次不属于指定沙箱"
        )
    if str(row["organization_id"] or "") != organization_id:
        raise ImportBatchDerivationError(
            "batch_derivation_organization_mismatch", "导入批次不属于指定组织"
        )
    if str(row["sandbox_status"] or "") != "active":
        raise ImportBatchDerivationError(
            "batch_derivation_sandbox_inactive", "当前沙箱已停用，不能登记派生任务"
        )
    if str(row["import_status"] or "") != "completed":
        raise ImportBatchDerivationError(
            "batch_derivation_import_not_completed", "导入批次尚未形成成功终态"
        )
    return row


def _committed_attempts(view: _ConnectionView, *, client_id: str, import_id: str) -> list[Any]:
    rows = view.fetchall(
        """
        SELECT *
          FROM import_activation_attempts
         WHERE import_id=? AND client_id=?
         ORDER BY document_id, generation
        """,
        (import_id, client_id),
    )
    if not rows:
        raise ImportBatchDerivationError(
            "batch_derivation_no_activation_receipts",
            "导入批次没有任何可核验的资料激活回执",
        )
    unsettled = [
        str(row["document_id"])
        for row in rows
        if str(row["state"] or "")
        in {"preparing", "prepared", "committing", "compensating"}
    ]
    if unsettled:
        raise ImportBatchDerivationError(
            "batch_derivation_activation_unsettled",
            "导入批次仍有资料处于准备或补偿过程，不能启动整批派生",
        )
    committed = [row for row in rows if str(row["state"] or "") == "committed"]
    if not committed:
        raise ImportBatchDerivationError(
            "batch_derivation_no_authoritative_documents",
            "导入批次没有已提交且可查询的权威资料",
        )
    return committed


def _require_completed_local_branches(
    view: _ConnectionView,
    *,
    import_id: str,
    attempts: Sequence[Any],
) -> None:
    """Prove every committed document completed every deterministic branch.

    The import terminal row alone is not sufficient: each outbox row is the
    durable receipt for one exact activation generation.  Missing, stale, or
    non-completed receipts keep the batch root unregistered.
    """

    outbox_table = view.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='document_activation_outbox'"
    )
    if outbox_table is None:
        raise ImportBatchDerivationError(
            "batch_derivation_local_branches_missing",
            "文档激活发布回执表尚未初始化",
        )
    placeholders = ",".join("?" for _ in DOCUMENT_ACTIVATION_LOCAL_BRANCHES)
    rows = view.fetchall(
        f"""
        SELECT attempt_id, activation_generation, branch, state,
               document_id, v2_document_id, knowledge_document_id,
               source_registry_id
          FROM document_activation_outbox
         WHERE import_id=? AND branch IN ({placeholders})
         ORDER BY attempt_id, activation_generation, branch_order, branch
        """,
        (import_id, *DOCUMENT_ACTIVATION_LOCAL_BRANCHES),
    )
    expected_attempts = {
        (str(attempt["attempt_id"] or ""), int(attempt["generation"] or 0)): attempt
        for attempt in attempts
    }
    observed: dict[tuple[str, int], dict[str, Any]] = {}
    for row in rows:
        key = (str(row["attempt_id"] or ""), int(row["activation_generation"] or 0))
        attempt = expected_attempts.get(key)
        if attempt is None:
            raise ImportBatchDerivationError(
                "batch_derivation_local_branch_scope_mismatch",
                "导入批次包含不属于当前已提交资料的发布回执",
            )
        if str(row["state"] or "") != "completed":
            raise ImportBatchDerivationError(
                "batch_derivation_local_branches_incomplete",
                "导入批次仍有资料发布分支未完成",
            )
        if (
            str(row["document_id"] or "") != str(attempt["document_id"] or "")
            or str(row["v2_document_id"] or "") != str(attempt["v2_document_id"] or "")
            or str(row["knowledge_document_id"] or "")
            != str(attempt["knowledge_document_id"] or "")
            or str(row["source_registry_id"] or "")
            != str(attempt["source_registry_id"] or "")
        ):
            raise ImportBatchDerivationError(
                "batch_derivation_local_branch_identity_mismatch",
                "文档发布回执与激活回执身份不一致",
            )
        observed.setdefault(key, {})[str(row["branch"] or "")] = row

    expected_branches = set(DOCUMENT_ACTIVATION_LOCAL_BRANCHES)
    for key in expected_attempts:
        if set(observed.get(key, {})) != expected_branches:
            raise ImportBatchDerivationError(
                "batch_derivation_local_branches_missing",
                "已提交资料缺少完整的本地发布回执",
            )


def _build_source_manifest(
    view: _ConnectionView,
    *,
    organization_id: str,
    sandbox_id: str,
    client_id: str,
    attempts: Sequence[Any],
) -> tuple[dict[str, Any], ...]:
    actor_scope = {
        "actor_id": "system:import-batch-derivation",
        "organization_id": organization_id,
        "sandbox_id": sandbox_id,
        "client_id": client_id,
    }
    manifest: list[dict[str, Any]] = []
    for attempt in attempts:
        document_id = str(attempt["document_id"] or "")
        try:
            receipt = require_active_queryable_document(
                view,
                actor_scope=actor_scope,
                client_id=client_id,
                document_id=document_id,
                require_semantic=False,
            )
        except ActiveQueryableError as exc:
            raise ImportBatchDerivationError(
                "batch_derivation_document_not_authoritative",
                f"导入批次包含尚不可查询的资料：{document_id}（{exc.code}）",
            ) from exc

        expected_source_id = str(attempt["source_registry_id"] or "")
        if not expected_source_id or expected_source_id not in receipt.source_versions:
            raise ImportBatchDerivationError(
                "batch_derivation_attempt_source_mismatch",
                "导入激活回执与当前来源授权不一致",
            )
        source_ids = sorted(str(item) for item in receipt.source_versions)
        placeholders = ",".join("?" for _ in source_ids)
        hash_rows = view.fetchall(
            f"""
            SELECT source_id, content_hash
              FROM source_registry
             WHERE source_id IN ({placeholders})
             ORDER BY source_id
            """,
            tuple(source_ids),
        )
        content_hashes = {
            str(row["source_id"]): str(row["content_hash"] or "") for row in hash_rows
        }
        if set(content_hashes) != set(source_ids) or any(not value for value in content_hashes.values()):
            raise ImportBatchDerivationError(
                "batch_derivation_source_hash_incomplete",
                "权威来源缺少完整的内容指纹，不能冻结整批输入",
            )
        manifest.append(
            {
                "documentId": receipt.document_id,
                "v2DocumentId": receipt.v2_document_id,
                "knowledgeDocumentId": receipt.knowledge_document_id,
                "versionChainId": receipt.version_chain_id,
                "versionNumber": receipt.version_number,
                "activationAttemptId": receipt.activation_attempt_id,
                "activationGeneration": receipt.activation_generation,
                "sourceRegistryIds": source_ids,
                "sourceLifecycleVersions": {
                    source_id: int(receipt.source_versions[source_id])
                    for source_id in source_ids
                },
                "sourceContentHashes": content_hashes,
            }
        )
    manifest.sort(key=lambda item: (item["documentId"], item["knowledgeDocumentId"]))
    return tuple(manifest)


def _decode_payload(payload_json: str) -> dict[str, Any]:
    try:
        payload = json.loads(str(payload_json or ""))
    except (TypeError, ValueError) as exc:
        raise ImportBatchDerivationError(
            "batch_derivation_payload_invalid", "批次派生任务载荷不是有效 JSON"
        ) from exc
    if not isinstance(payload, dict) or frozenset(payload) != _PAYLOAD_FIELDS:
        raise ImportBatchDerivationError(
            "batch_derivation_payload_invalid", "批次派生任务载荷字段不完整"
        )
    if payload.get("contractVersion") != CONTRACT_VERSION:
        raise ImportBatchDerivationError(
            "batch_derivation_contract_mismatch", "批次派生任务合同版本不匹配"
        )
    identity = payload.get("identity")
    sources = payload.get("sources")
    if not isinstance(identity, dict) or frozenset(identity) != _IDENTITY_FIELDS:
        raise ImportBatchDerivationError(
            "batch_derivation_identity_invalid", "批次派生任务身份字段不完整"
        )
    if any(not isinstance(identity[field], str) for field in _IDENTITY_FIELDS):
        raise ImportBatchDerivationError(
            "batch_derivation_identity_invalid", "批次派生任务身份格式错误"
        )
    if any(
        not identity[field]
        for field in ("sandboxId", "clientId", "importId", "sourceSetHash", "ruleVersion")
    ):
        raise ImportBatchDerivationError(
            "batch_derivation_identity_invalid", "批次派生任务稳定身份存在空值"
        )
    if not isinstance(sources, list) or not sources:
        raise ImportBatchDerivationError(
            "batch_derivation_sources_empty", "批次派生任务没有冻结来源"
        )
    if any(not isinstance(item, dict) or frozenset(item) != _SOURCE_FIELDS for item in sources):
        raise ImportBatchDerivationError(
            "batch_derivation_sources_invalid", "批次派生任务来源清单格式错误"
        )
    document_keys: list[tuple[str, str]] = []
    for item in sources:
        text_fields = (
            "documentId",
            "v2DocumentId",
            "knowledgeDocumentId",
            "versionChainId",
            "activationAttemptId",
        )
        if any(not isinstance(item[field], str) or not item[field] for field in text_fields):
            raise ImportBatchDerivationError(
                "batch_derivation_sources_invalid", "批次派生任务来源身份存在空值"
            )
        for field in ("versionNumber", "activationGeneration"):
            value = item[field]
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ImportBatchDerivationError(
                    "batch_derivation_sources_invalid", "批次派生任务来源版本格式错误"
                )
        source_ids = item["sourceRegistryIds"]
        lifecycle_versions = item["sourceLifecycleVersions"]
        content_hashes = item["sourceContentHashes"]
        if (
            not isinstance(source_ids, list)
            or not source_ids
            or any(not isinstance(source_id, str) or not source_id for source_id in source_ids)
            or source_ids != sorted(set(source_ids))
            or not isinstance(lifecycle_versions, dict)
            or not isinstance(content_hashes, dict)
            or set(lifecycle_versions) != set(source_ids)
            or set(content_hashes) != set(source_ids)
            or any(
                isinstance(value, bool) or not isinstance(value, int) or value <= 0
                for value in lifecycle_versions.values()
            )
            or any(not isinstance(value, str) or not value for value in content_hashes.values())
        ):
            raise ImportBatchDerivationError(
                "batch_derivation_sources_invalid", "批次派生任务来源授权清单格式错误"
            )
        document_keys.append((item["documentId"], item["knowledgeDocumentId"]))
    if document_keys != sorted(set(document_keys)):
        raise ImportBatchDerivationError(
            "batch_derivation_sources_invalid", "批次派生任务来源清单重复或顺序不稳定"
        )
    if identity["sourceSetHash"] != _sha256(sources):
        raise ImportBatchDerivationError(
            "batch_derivation_source_set_tampered", "批次派生任务来源清单已发生变化"
        )
    if str(payload.get("identityHash") or "") != _sha256(identity):
        raise ImportBatchDerivationError(
            "batch_derivation_identity_tampered", "批次派生任务稳定身份已发生变化"
        )
    return payload


def _root_from_row(row: Any) -> ImportBatchDerivationRoot:
    if str(row["job_type"] or "") != JOB_TYPE:
        raise ImportBatchDerivationIdentityConflict(
            "batch_derivation_job_type_conflict", "同一批次编号已被其他任务类型占用"
        )
    status = str(row["status"] or "")
    if status not in KNOWN_STATUSES:
        raise ImportBatchDerivationError(
            "batch_derivation_status_invalid", "批次派生任务处于未知状态"
        )
    payload = _decode_payload(str(row["payload_json"] or ""))
    identity = payload["identity"]
    expected_root = _root_job_id(
        {
            "organizationId": identity["organizationId"],
            "sandboxId": identity["sandboxId"],
            "clientId": identity["clientId"],
            "importId": identity["importId"],
        }
    )
    if str(row["id"] or "") != expected_root or payload["rootJobId"] != expected_root:
        raise ImportBatchDerivationError(
            "batch_derivation_root_identity_invalid", "批次派生根任务编号与稳定身份不一致"
        )
    if str(row["client_id"] or "") != identity["clientId"] or str(
        row["sandbox_id"] or ""
    ) != identity["sandboxId"]:
        raise ImportBatchDerivationError(
            "batch_derivation_row_scope_invalid", "批次派生任务数据库归属与冻结身份不一致"
        )
    if int(row["total_items"] or 0) != len(payload["sources"]):
        raise ImportBatchDerivationError(
            "batch_derivation_total_mismatch", "批次派生任务资料数量与冻结清单不一致"
        )
    return ImportBatchDerivationRoot(
        job_id=expected_root,
        status=status,
        organization_id=identity["organizationId"],
        sandbox_id=identity["sandboxId"],
        client_id=identity["clientId"],
        import_id=identity["importId"],
        source_set_hash=identity["sourceSetHash"],
        rule_version=identity["ruleVersion"],
        document_count=len(payload["sources"]),
        sources=tuple(payload["sources"]),
    )


def register_import_batch_derivation_root(
    db: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    client_id: str,
    import_id: str,
    rule_version: str = RULE_VERSION_DEFAULT,
) -> ImportBatchDerivationRoot:
    """Freeze exactly one authoritative derived-work root for an import.

    Exact replay returns the original row.  Any change to the source set or
    rule version is an identity conflict and never overwrites the first root.
    """

    organization_id = str(organization_id or "").strip()
    sandbox_id = _required(
        sandbox_id, code="batch_derivation_sandbox_missing", label="沙箱编号"
    )
    client_id = _required(
        client_id, code="batch_derivation_client_missing", label="客户编号"
    )
    import_id = _required(
        import_id, code="batch_derivation_import_missing", label="导入批次编号"
    )
    rule_version = _required(
        rule_version, code="batch_derivation_rule_missing", label="派生规则版本"
    )
    ensure_schema(db)

    def register(conn: Any) -> ImportBatchDerivationRoot:
        view = _ConnectionView(conn)
        import_row = _scope_and_import(
            view,
            organization_id=organization_id,
            sandbox_id=sandbox_id,
            client_id=client_id,
            import_id=import_id,
        )
        attempts = _committed_attempts(view, client_id=client_id, import_id=import_id)
        if int(import_row["imported_count"] or 0) != len(attempts):
            raise ImportBatchDerivationError(
                "batch_derivation_import_count_mismatch",
                "导入成功数量与已提交权威资料数量不一致",
            )
        _require_completed_local_branches(
            view,
            import_id=import_id,
            attempts=attempts,
        )
        sources = _build_source_manifest(
            view,
            organization_id=organization_id,
            sandbox_id=sandbox_id,
            client_id=client_id,
            attempts=attempts,
        )
        source_set_hash = _sha256(list(sources))
        identity = {
            "organizationId": organization_id,
            "sandboxId": sandbox_id,
            "clientId": client_id,
            "importId": import_id,
            "sourceSetHash": source_set_hash,
            "ruleVersion": rule_version,
        }
        identity_base = {
            key: identity[key]
            for key in ("organizationId", "sandboxId", "clientId", "importId")
        }
        root_job_id = _root_job_id(identity_base)
        payload = {
            "contractVersion": CONTRACT_VERSION,
            "rootJobId": root_job_id,
            "identityHash": _sha256(identity),
            "identity": identity,
            "sources": list(sources),
        }
        existing = view.fetchone("SELECT * FROM knowledge_jobs WHERE id=?", (root_job_id,))
        if existing is not None:
            existing_root = _root_from_row(existing)
            existing_payload = _decode_payload(str(existing["payload_json"] or ""))
            if _canonical_json(existing_payload) != _canonical_json(payload):
                raise ImportBatchDerivationIdentityConflict(
                    "batch_derivation_identity_conflict",
                    "同一导入批次已经冻结为另一组来源或派生规则",
                )
            return existing_root

        timestamp = _now()
        conn.execute(
            """
            INSERT INTO knowledge_jobs(
                id, client_id, sandbox_id, job_type, status, payload_json,
                total_items, processed_items, last_error,
                created_at, started_at, finished_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, NULL, NULL, ?)
            """,
            (
                root_job_id,
                client_id,
                sandbox_id,
                JOB_TYPE,
                REGISTERED_STATUS,
                _canonical_json(payload),
                len(sources),
                timestamp,
                timestamp,
            ),
        )
        conn.execute(
            """
            INSERT INTO knowledge_job_events(
                id, job_id, level, message, detail_json, created_at
            ) VALUES(?, ?, 'info', ?, ?, ?)
            """,
            (
                f"kje_{_sha256({'jobId': root_job_id, 'event': 'registered'})[:32]}",
                root_job_id,
                "整批派生根任务已冻结，尚未进入执行队列",
                _canonical_json(
                    {
                        "contractVersion": CONTRACT_VERSION,
                        "documentCount": len(sources),
                        "sourceSetHash": source_set_hash,
                        "ruleVersion": rule_version,
                    }
                ),
                timestamp,
            ),
        )
        inserted = view.fetchone("SELECT * FROM knowledge_jobs WHERE id=?", (root_job_id,))
        if inserted is None:
            raise ImportBatchDerivationError(
                "batch_derivation_registration_lost", "批次派生根任务未能持久化"
            )
        return _root_from_row(inserted)

    return db.run_in_transaction(register, mode="IMMEDIATE")


def try_register_import_batch_derivation_root(
    db: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    client_id: str,
    import_id: str,
    rule_version: str = RULE_VERSION_DEFAULT,
) -> ImportBatchDerivationRoot | None:
    """Register when ready; return ``None`` for ordinary in-flight states.

    Identity conflicts and corrupted receipts still raise.  Publishers can
    therefore probe after every branch completion without turning normal
    out-of-order delivery into an error or masking an integrity defect.
    """

    try:
        return register_import_batch_derivation_root(
            db,
            organization_id=organization_id,
            sandbox_id=sandbox_id,
            client_id=client_id,
            import_id=import_id,
            rule_version=rule_version,
        )
    except ImportBatchDerivationError as exc:
        if exc.code in NOT_READY_CODES:
            return None
        raise


def load_import_batch_derivation_root(db: Any, *, job_id: str) -> ImportBatchDerivationRoot:
    """Strictly load one persisted root without repairing or executing it."""

    row = db.fetchone("SELECT * FROM knowledge_jobs WHERE id=?", (str(job_id or ""),))
    if row is None:
        raise ImportBatchDerivationError(
            "batch_derivation_root_missing", "找不到批次派生根任务"
        )
    return _root_from_row(row)
