"""Crash-safe runner for the immutable import-batch derivation root.

Vector projection and per-document fact extraction are executable.  Glossary
synthesis, unified broadcast and DNA remain durably blocked until their
batch-safe contracts exist.  A root therefore never becomes ``completed``
merely because vectors and facts were published.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)
from app.services.import_batch_derivation import (
    JOB_TYPE,
    ImportBatchDerivationError,
    ImportBatchDerivationRoot,
    load_import_batch_derivation_root,
)
from app.services.vector_projection import (
    PROJECTION_DEGRADED,
    PROJECTION_READY,
    capture_projection_dataset,
    enqueue_vector_projection,
    ensure_vector_projection_schema,
    get_vector_projection_status,
    resolve_projection_scope,
    validate_confirmed_vector_projection,
)
from app.services.runtime_schema_contracts import (
    IMPORT_BATCH_DERIVATION_SCHEMA,
    require_runtime_schema_contract,
)


RUNNER_CONTRACT_VERSION = "yiyu.import-batch-derivation-runner.v1"
VECTOR_STAGE = "vector_projection"
FACT_STAGE = "fact_extract"
FACT_CONTRACT_VERSION = "yiyu.import-batch-fact-extract.v1"
BLOCKED_STAGES: Mapping[str, str] = {
    "glossary": "整批术语生成尚未接入批次级唯一回执",
    "unified_broadcast": "统一广播尚未接入批次级唯一回执",
    "organization_dna": "组织 DNA 尚未接入批次级唯一回执",
}


class ImportBatchDerivationRunnerError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ImportBatchDerivationClaim:
    root: ImportBatchDerivationRoot
    lease_owner: str
    lease_token: str
    fencing_token: int


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _now() -> str:
    return _now_dt().isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def ensure_import_batch_derivation_runner_schema(db: Any) -> None:
    ensure_vector_projection_schema(db)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS import_batch_derivation_runs (
            root_job_id TEXT PRIMARY KEY,
            source_set_hash TEXT NOT NULL,
            rule_version TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN (
                'registered', 'running', 'waiting', 'retry', 'blocked', 'completed'
            )),
            lease_owner TEXT NOT NULL DEFAULT '',
            lease_token TEXT NOT NULL DEFAULT '',
            fencing_token INTEGER NOT NULL DEFAULT 0,
            lease_until TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(root_job_id) REFERENCES knowledge_jobs(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_import_batch_derivation_runs_claim
            ON import_batch_derivation_runs(state, lease_until, updated_at);

        CREATE TABLE IF NOT EXISTS import_batch_derivation_stage_receipts (
            root_job_id TEXT NOT NULL,
            source_set_hash TEXT NOT NULL,
            rule_version TEXT NOT NULL,
            stage TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN (
                'pending', 'running', 'waiting', 'blocked', 'completed', 'failed'
            )),
            operation_key TEXT NOT NULL DEFAULT '',
            external_job_id TEXT NOT NULL DEFAULT '',
            external_generation INTEGER NOT NULL DEFAULT 0,
            expected_master_count INTEGER NOT NULL DEFAULT 0,
            expected_chunk_count INTEGER NOT NULL DEFAULT 0,
            actual_master_count INTEGER NOT NULL DEFAULT 0,
            actual_chunk_count INTEGER NOT NULL DEFAULT 0,
            detail_json TEXT NOT NULL DEFAULT '{}',
            error_code TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT,
            PRIMARY KEY(root_job_id, source_set_hash, rule_version, stage),
            FOREIGN KEY(root_job_id) REFERENCES knowledge_jobs(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS import_batch_fact_source_receipts (
            root_job_id TEXT NOT NULL,
            source_set_hash TEXT NOT NULL,
            rule_version TEXT NOT NULL,
            fact_contract_version TEXT NOT NULL,
            source_index INTEGER NOT NULL,
            document_id TEXT NOT NULL,
            v2_document_id TEXT NOT NULL,
            knowledge_document_id TEXT NOT NULL,
            version_chain_id TEXT NOT NULL,
            version_number INTEGER NOT NULL,
            activation_attempt_id TEXT NOT NULL,
            activation_generation INTEGER NOT NULL,
            status TEXT NOT NULL CHECK(status IN (
                'pending', 'running', 'completed', 'failed'
            )),
            claim_fencing_token INTEGER NOT NULL DEFAULT 0,
            invocation_count INTEGER NOT NULL DEFAULT 0,
            facts_written INTEGER NOT NULL DEFAULT 0,
            facts_skipped_duplicate INTEGER NOT NULL DEFAULT 0,
            facts_skipped_general INTEGER NOT NULL DEFAULT 0,
            facts_failed INTEGER NOT NULL DEFAULT 0,
            outcome TEXT NOT NULL DEFAULT '',
            fact_ids_json TEXT NOT NULL DEFAULT '[]',
            extraction_summary TEXT NOT NULL DEFAULT '',
            detail_json TEXT NOT NULL DEFAULT '{}',
            error_code TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT,
            PRIMARY KEY(
                root_job_id, source_set_hash, rule_version,
                document_id, v2_document_id, knowledge_document_id,
                version_chain_id, version_number,
                activation_attempt_id, activation_generation,
                fact_contract_version
            ),
            UNIQUE(root_job_id, source_index),
            FOREIGN KEY(root_job_id) REFERENCES knowledge_jobs(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_import_batch_fact_source_receipts_next
            ON import_batch_fact_source_receipts(root_job_id, status, source_index);
        """
    )
    require_runtime_schema_contract(db, IMPORT_BATCH_DERIVATION_SCHEMA)


def require_import_batch_derivation_runner_schema(db: Any) -> None:
    """Verify the initialized batch-runner schema without performing DDL."""

    require_runtime_schema_contract(db, IMPORT_BATCH_DERIVATION_SCHEMA)


def _ensure_run_rows(conn: Any, root: ImportBatchDerivationRoot, timestamp: str) -> None:
    row = conn.execute(
        "SELECT * FROM import_batch_derivation_runs WHERE root_job_id=?",
        (root.job_id,),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO import_batch_derivation_runs(
                root_job_id, source_set_hash, rule_version, state,
                created_at, updated_at
            ) VALUES(?, ?, ?, 'registered', ?, ?)
            """,
            (root.job_id, root.source_set_hash, root.rule_version, timestamp, timestamp),
        )
    elif (
        str(row["source_set_hash"]) != root.source_set_hash
        or str(row["rule_version"]) != root.rule_version
    ):
        raise ImportBatchDerivationRunnerError(
            "batch_runner_identity_conflict",
            "批次运行回执与冻结来源或规则版本不一致",
        )

    operation_key = (
        f"{RUNNER_CONTRACT_VERSION}:{root.job_id}:"
        f"{root.source_set_hash}:{root.rule_version}:{VECTOR_STAGE}"
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO import_batch_derivation_stage_receipts(
            root_job_id, source_set_hash, rule_version, stage, status,
            operation_key, created_at, updated_at
        ) VALUES(?, ?, ?, ?, 'pending', ?, ?, ?)
        """,
        (
            root.job_id,
            root.source_set_hash,
            root.rule_version,
            VECTOR_STAGE,
            operation_key,
            timestamp,
            timestamp,
        ),
    )
    fact_operation_key = (
        f"{FACT_CONTRACT_VERSION}:{root.job_id}:"
        f"{root.source_set_hash}:{root.rule_version}:{FACT_STAGE}"
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO import_batch_derivation_stage_receipts(
            root_job_id, source_set_hash, rule_version, stage, status,
            operation_key, detail_json, created_at, updated_at
        ) VALUES(?, ?, ?, ?, 'pending', ?, ?, ?, ?)
        """,
        (
            root.job_id,
            root.source_set_hash,
            root.rule_version,
            FACT_STAGE,
            fact_operation_key,
            _json({"factContractVersion": FACT_CONTRACT_VERSION}),
            timestamp,
            timestamp,
        ),
    )
    for source_index, frozen in enumerate(root.sources):
        conn.execute(
            """
            INSERT OR IGNORE INTO import_batch_fact_source_receipts(
                root_job_id, source_set_hash, rule_version, fact_contract_version,
                source_index, document_id, v2_document_id, knowledge_document_id,
                version_chain_id, version_number, activation_attempt_id,
                activation_generation, status, detail_json, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (
                root.job_id,
                root.source_set_hash,
                root.rule_version,
                FACT_CONTRACT_VERSION,
                source_index,
                str(frozen["documentId"]),
                str(frozen["v2DocumentId"]),
                str(frozen["knowledgeDocumentId"]),
                str(frozen["versionChainId"]),
                int(frozen["versionNumber"]),
                str(frozen["activationAttemptId"]),
                int(frozen["activationGeneration"]),
                _json(
                    {
                        "sourceRegistryIds": list(frozen["sourceRegistryIds"]),
                        "sourceLifecycleVersions": dict(
                            frozen["sourceLifecycleVersions"]
                        ),
                        "sourceContentHashes": dict(frozen["sourceContentHashes"]),
                    }
                ),
                timestamp,
                timestamp,
            ),
        )
    for stage, reason in BLOCKED_STAGES.items():
        conn.execute(
            """
            INSERT OR IGNORE INTO import_batch_derivation_stage_receipts(
                root_job_id, source_set_hash, rule_version, stage, status,
                detail_json, error_code, error_message, created_at, updated_at
            ) VALUES(?, ?, ?, ?, 'blocked', ?, 'stage_contract_not_frozen', ?, ?, ?)
            """,
            (
                root.job_id,
                root.source_set_hash,
                root.rule_version,
                stage,
                _json({"runnerContractVersion": RUNNER_CONTRACT_VERSION}),
                reason,
                timestamp,
                timestamp,
            ),
        )


def recover_expired_import_batch_derivation_claims(db: Any) -> int:
    require_import_batch_derivation_runner_schema(db)
    timestamp = _now()

    def recover(conn: Any) -> int:
        rows = conn.execute(
            """
            SELECT root_job_id FROM import_batch_derivation_runs
             WHERE state='running' AND COALESCE(lease_until, '') < ?
            """,
            (timestamp,),
        ).fetchall()
        if not rows:
            return 0
        root_ids = [str(row["root_job_id"]) for row in rows]
        placeholders = ",".join("?" for _ in root_ids)
        conn.execute(
            f"""
            UPDATE import_batch_derivation_runs
               SET state='retry', lease_owner='', lease_token='', lease_until=NULL,
                   last_error='worker_lease_expired_requeued', updated_at=?
             WHERE root_job_id IN ({placeholders}) AND state='running'
            """,
            (timestamp, *root_ids),
        )
        conn.execute(
            f"""
            UPDATE knowledge_jobs
               SET status='registered', last_error='worker_lease_expired_requeued',
                   updated_at=?
             WHERE id IN ({placeholders}) AND job_type=? AND status='running'
            """,
            (timestamp, *root_ids, JOB_TYPE),
        )
        return len(root_ids)

    return int(db.run_in_transaction(recover, mode="IMMEDIATE"))


def claim_next_import_batch_derivation_root(
    db: Any,
    *,
    worker_id: str,
    lease_seconds: int = 120,
) -> ImportBatchDerivationClaim | None:
    require_import_batch_derivation_runner_schema(db)
    recover_expired_import_batch_derivation_claims(db)
    timestamp = _now()
    lease_until = (_now_dt() + timedelta(seconds=max(15, lease_seconds))).isoformat()
    lease_token = uuid.uuid4().hex

    def claim(conn: Any) -> ImportBatchDerivationClaim | None:
        row = conn.execute(
            """
            SELECT j.*
              FROM knowledge_jobs j
              LEFT JOIN import_batch_derivation_runs r ON r.root_job_id=j.id
             WHERE j.job_type=? AND j.status='registered'
               AND (r.root_job_id IS NULL OR r.state IN ('registered', 'waiting', 'retry'))
             ORDER BY j.created_at, j.id
             LIMIT 1
            """,
            (JOB_TYPE,),
        ).fetchone()
        if row is None:
            return None
        root = load_import_batch_derivation_root(db, job_id=str(row["id"]))
        _ensure_run_rows(conn, root, timestamp)
        updated = conn.execute(
            """
            UPDATE import_batch_derivation_runs
               SET state='running', lease_owner=?, lease_token=?,
                   fencing_token=fencing_token+1, lease_until=?,
                   attempt_count=attempt_count+1, last_error=NULL, updated_at=?
             WHERE root_job_id=? AND state IN ('registered', 'waiting', 'retry')
            """,
            (worker_id, lease_token, lease_until, timestamp, root.job_id),
        )
        if int(updated.rowcount or 0) != 1:
            return None
        claimed = conn.execute(
            "SELECT fencing_token FROM import_batch_derivation_runs WHERE root_job_id=?",
            (root.job_id,),
        ).fetchone()
        conn.execute(
            """
            UPDATE knowledge_jobs
               SET status='running', started_at=COALESCE(started_at, ?),
                   last_error=NULL, updated_at=?
             WHERE id=? AND job_type=? AND status='registered'
            """,
            (timestamp, timestamp, root.job_id, JOB_TYPE),
        )
        return ImportBatchDerivationClaim(
            root=root,
            lease_owner=worker_id,
            lease_token=lease_token,
            fencing_token=int(claimed["fencing_token"]),
        )

    return db.run_in_transaction(claim, mode="IMMEDIATE")


def _require_live_claim(conn: Any, claim: ImportBatchDerivationClaim) -> None:
    row = conn.execute(
        """
        SELECT 1 FROM import_batch_derivation_runs
         WHERE root_job_id=? AND state='running' AND lease_owner=?
           AND lease_token=? AND fencing_token=? AND lease_until>=?
        """,
        (
            claim.root.job_id,
            claim.lease_owner,
            claim.lease_token,
            claim.fencing_token,
            _now(),
        ),
    ).fetchone()
    if row is None:
        raise ImportBatchDerivationRunnerError(
            "batch_runner_lease_lost", "批次运行租约已经失效，旧执行者不得继续写回"
        )


def _claim_is_live(db: Any, claim: ImportBatchDerivationClaim) -> bool:
    row = db.fetchone(
        """
        SELECT 1 FROM import_batch_derivation_runs
         WHERE root_job_id=? AND state='running' AND lease_owner=?
           AND lease_token=? AND fencing_token=? AND lease_until>=?
        """,
        (
            claim.root.job_id,
            claim.lease_owner,
            claim.lease_token,
            claim.fencing_token,
            _now(),
        ),
    )
    return row is not None


def _fact_write_guard(db: Any, claim: ImportBatchDerivationClaim) -> None:
    db.run_in_transaction(
        lambda conn: _require_live_claim(conn, claim),
        mode="IMMEDIATE",
    )


def _extend_live_claim(
    db: Any,
    claim: ImportBatchDerivationClaim,
    *,
    lease_seconds: int,
) -> None:
    """Give one document-level model call a bounded lease without changing ownership."""

    timestamp = _now()
    lease_until = (_now_dt() + timedelta(seconds=max(15, lease_seconds))).isoformat()

    def update(conn: Any) -> None:
        _require_live_claim(conn, claim)
        changed = conn.execute(
            """
            UPDATE import_batch_derivation_runs
               SET lease_until=?, updated_at=?
             WHERE root_job_id=? AND state='running' AND lease_owner=?
               AND lease_token=? AND fencing_token=?
            """,
            (
                lease_until,
                timestamp,
                claim.root.job_id,
                claim.lease_owner,
                claim.lease_token,
                claim.fencing_token,
            ),
        )
        if int(changed.rowcount or 0) != 1:
            raise ImportBatchDerivationRunnerError(
                "batch_runner_lease_lost", "事实抽取前续租失败，已拒绝调用大模型"
            )

    db.run_in_transaction(update, mode="IMMEDIATE")


def _canonical_activation_source_id(
    db: Any,
    root: ImportBatchDerivationRoot,
    frozen: Mapping[str, Any],
) -> str:
    row = db.fetchone(
        """
        SELECT source_registry_id, client_id, document_id, v2_document_id,
               knowledge_document_id, generation, state
          FROM import_activation_attempts
         WHERE attempt_id=?
        """,
        (str(frozen["activationAttemptId"]),),
    )
    if row is None or (
        str(row["state"] or "") != "committed"
        or str(row["client_id"] or "") != root.client_id
        or str(row["document_id"] or "") != str(frozen["documentId"])
        or str(row["v2_document_id"] or "") != str(frozen["v2DocumentId"])
        or str(row["knowledge_document_id"] or "")
        != str(frozen["knowledgeDocumentId"])
        or int(row["generation"] or 0) != int(frozen["activationGeneration"])
    ):
        raise ImportBatchDerivationRunnerError(
            "batch_runner_activation_source_changed",
            "事实抽取的原始权威来源与冻结激活回执不一致",
        )
    source_id = str(row["source_registry_id"] or "")
    if source_id not in set(str(value) for value in frozen["sourceRegistryIds"]):
        raise ImportBatchDerivationRunnerError(
            "batch_runner_activation_source_changed",
            "事实抽取的原始权威来源不属于冻结来源集合",
        )
    return source_id


def _validate_frozen_source(
    db: Any,
    root: ImportBatchDerivationRoot,
    frozen: Mapping[str, Any],
) -> int:
    actor_scope = {
        "actor_id": "system:import-batch-derivation-runner",
        "organization_id": root.organization_id,
        "sandbox_id": root.sandbox_id,
        "client_id": root.client_id,
    }
    document_id = str(frozen["documentId"])
    try:
        receipt = require_active_queryable_document(
            db,
            actor_scope=actor_scope,
            client_id=root.client_id,
            document_id=document_id,
            require_semantic=False,
            expected_version_number=int(frozen["versionNumber"]),
        )
    except ActiveQueryableError as exc:
        raise ImportBatchDerivationRunnerError(
            "batch_runner_authority_rejected",
            f"冻结资料已失去读取资格：{document_id}（{exc.code}）",
        ) from exc
    actual_identity = (
        receipt.document_id,
        receipt.v2_document_id,
        receipt.knowledge_document_id,
        receipt.version_chain_id,
        receipt.version_number,
        receipt.activation_attempt_id,
        receipt.activation_generation,
    )
    frozen_identity = (
        str(frozen["documentId"]),
        str(frozen["v2DocumentId"]),
        str(frozen["knowledgeDocumentId"]),
        str(frozen["versionChainId"]),
        int(frozen["versionNumber"]),
        str(frozen["activationAttemptId"]),
        int(frozen["activationGeneration"]),
    )
    if actual_identity != frozen_identity or dict(receipt.source_versions) != dict(
        frozen["sourceLifecycleVersions"]
    ):
        raise ImportBatchDerivationRunnerError(
            "batch_runner_frozen_identity_changed",
            f"冻结资料的版本或来源授权已经变化：{document_id}",
        )
    source_ids = list(frozen["sourceRegistryIds"])
    placeholders = ",".join("?" for _ in source_ids)
    rows = db.fetchall(
        f"SELECT source_id, content_hash FROM source_registry WHERE source_id IN ({placeholders})",
        tuple(source_ids),
    )
    actual_hashes = {
        str(row["source_id"]): str(row["content_hash"] or "") for row in rows
    }
    if actual_hashes != dict(frozen["sourceContentHashes"]):
        raise ImportBatchDerivationRunnerError(
            "batch_runner_frozen_content_changed",
            f"冻结资料的内容指纹已经变化：{document_id}",
        )
    return int(receipt.chunk_count)


def _validate_frozen_sources(db: Any, root: ImportBatchDerivationRoot) -> tuple[int, int]:
    return root.document_count, sum(
        _validate_frozen_source(db, root, frozen) for frozen in root.sources
    )


def _expected_projection_counts(
    db: Any, root: ImportBatchDerivationRoot
) -> tuple[int, int]:
    """Count the whole rebuildable client projection and prove batch inclusion.

    Vector generations are client-scoped, not import-scoped.  For a new
    isolated client these numbers are exactly the batch's 50 masters and 688
    chunks; for a populated client they honestly include earlier active
    documents as well.
    """

    dataset = capture_projection_dataset(db, resolve_projection_scope(db, root.client_id))
    projected_v2_ids = {str(row["id"]) for row in dataset.documents}
    frozen_v2_ids = {str(source["v2DocumentId"]) for source in root.sources}
    if not frozen_v2_ids.issubset(projected_v2_ids):
        missing = sorted(frozen_v2_ids - projected_v2_ids)
        raise ImportBatchDerivationRunnerError(
            "batch_runner_vector_source_missing",
            f"冻结资料未进入向量权威数据集：{','.join(missing[:3])}",
        )
    return len(dataset.documents), len(dataset.chunks)


def _set_waiting(
    db: Any,
    claim: ImportBatchDerivationClaim,
    *,
    job_id: str,
    generation: int,
    expected_master_count: int,
    expected_chunk_count: int,
    status: str,
) -> None:
    timestamp = _now()

    def update(conn: Any) -> None:
        _require_live_claim(conn, claim)
        conn.execute(
            """
            UPDATE import_batch_derivation_stage_receipts
               SET status='waiting', external_job_id=?, external_generation=?,
                   expected_master_count=?, expected_chunk_count=?,
                   detail_json=?, updated_at=?
             WHERE root_job_id=? AND source_set_hash=? AND rule_version=? AND stage=?
            """,
            (
                job_id,
                generation,
                expected_master_count,
                expected_chunk_count,
                _json({"projectionStatus": status}),
                timestamp,
                claim.root.job_id,
                claim.root.source_set_hash,
                claim.root.rule_version,
                VECTOR_STAGE,
            ),
        )
        conn.execute(
            """
            UPDATE import_batch_derivation_runs
               SET state='waiting', lease_owner='', lease_token='', lease_until=NULL,
                   updated_at=? WHERE root_job_id=?
            """,
            (timestamp, claim.root.job_id),
        )
        conn.execute(
            """
            UPDATE knowledge_jobs SET status='registered', updated_at=?
             WHERE id=? AND job_type=? AND status='running'
            """,
            (timestamp, claim.root.job_id, JOB_TYPE),
        )

    db.run_in_transaction(update, mode="IMMEDIATE")


def _fail_claim(
    db: Any,
    claim: ImportBatchDerivationClaim,
    *,
    code: str,
    message: str,
    stage: str = VECTOR_STAGE,
) -> None:
    timestamp = _now()

    def update(conn: Any) -> None:
        _require_live_claim(conn, claim)
        conn.execute(
            """
            UPDATE import_batch_derivation_stage_receipts
               SET status='failed', error_code=?, error_message=?, updated_at=?
             WHERE root_job_id=? AND source_set_hash=? AND rule_version=? AND stage=?
            """,
            (
                code,
                message,
                timestamp,
                claim.root.job_id,
                claim.root.source_set_hash,
                claim.root.rule_version,
                stage,
            ),
        )
        conn.execute(
            """
            UPDATE import_batch_derivation_runs
               SET state='blocked', lease_owner='', lease_token='', lease_until=NULL,
                   last_error=?, updated_at=? WHERE root_job_id=?
            """,
            (f"{code}:{message}", timestamp, claim.root.job_id),
        )
        conn.execute(
            """
            UPDATE knowledge_jobs
               SET status='failed', last_error=?, updated_at=?
             WHERE id=? AND job_type=? AND status='running'
            """,
            (f"{code}:{message}", timestamp, claim.root.job_id, JOB_TYPE),
        )

    db.run_in_transaction(update, mode="IMMEDIATE")


def _complete_vector_and_continue(
    db: Any,
    claim: ImportBatchDerivationClaim,
    *,
    job_id: str,
    generation: int,
    master_count: int,
    chunk_count: int,
    validation: Mapping[str, Any],
) -> None:
    timestamp = _now()
    def update(conn: Any) -> None:
        _require_live_claim(conn, claim)
        conn.execute(
            """
            UPDATE import_batch_derivation_stage_receipts
               SET status='completed', external_job_id=?, external_generation=?,
                   expected_master_count=?, expected_chunk_count=?,
                   actual_master_count=?, actual_chunk_count=?, detail_json=?,
                   error_code='', error_message='', completed_at=?, updated_at=?
             WHERE root_job_id=? AND source_set_hash=? AND rule_version=? AND stage=?
            """,
            (
                job_id,
                generation,
                master_count,
                chunk_count,
                master_count,
                chunk_count,
                _json(dict(validation)),
                timestamp,
                timestamp,
                claim.root.job_id,
                claim.root.source_set_hash,
                claim.root.rule_version,
                VECTOR_STAGE,
            ),
        )
        conn.execute(
            """
            UPDATE import_batch_derivation_runs
               SET state='waiting', lease_owner='', lease_token='', lease_until=NULL,
                   last_error=?, updated_at=? WHERE root_job_id=?
            """,
            (f"pending_required_stage:{FACT_STAGE}", timestamp, claim.root.job_id),
        )
        conn.execute(
            """
            UPDATE knowledge_jobs
               SET status='registered', processed_items=0, last_error=?, updated_at=?
             WHERE id=? AND job_type=? AND status='running'
            """,
            (
                f"pending_required_stage:{FACT_STAGE}",
                timestamp,
                claim.root.job_id,
                JOB_TYPE,
            ),
        )

    db.run_in_transaction(update, mode="IMMEDIATE")


def _next_fact_source_receipt(db: Any, root: ImportBatchDerivationRoot) -> Any | None:
    return db.fetchone(
        """
        SELECT * FROM import_batch_fact_source_receipts
         WHERE root_job_id=? AND source_set_hash=? AND rule_version=?
           AND fact_contract_version=? AND status<>'completed'
         ORDER BY source_index
         LIMIT 1
        """,
        (
            root.job_id,
            root.source_set_hash,
            root.rule_version,
            FACT_CONTRACT_VERSION,
        ),
    )


def _frozen_source_for_receipt(
    root: ImportBatchDerivationRoot, receipt: Any
) -> Mapping[str, Any]:
    source_index = int(receipt["source_index"])
    if source_index < 0 or source_index >= len(root.sources):
        raise ImportBatchDerivationRunnerError(
            "batch_runner_fact_receipt_identity_conflict",
            "事实来源回执指向了不存在的冻结资料",
        )
    frozen = root.sources[source_index]
    expected = (
        str(frozen["documentId"]),
        str(frozen["v2DocumentId"]),
        str(frozen["knowledgeDocumentId"]),
        str(frozen["versionChainId"]),
        int(frozen["versionNumber"]),
        str(frozen["activationAttemptId"]),
        int(frozen["activationGeneration"]),
    )
    actual = (
        str(receipt["document_id"]),
        str(receipt["v2_document_id"]),
        str(receipt["knowledge_document_id"]),
        str(receipt["version_chain_id"]),
        int(receipt["version_number"]),
        str(receipt["activation_attempt_id"]),
        int(receipt["activation_generation"]),
    )
    if actual != expected:
        raise ImportBatchDerivationRunnerError(
            "batch_runner_fact_receipt_identity_conflict",
            "事实来源回执与冻结资料身份不一致",
        )
    return frozen


def _mark_fact_source_running(
    db: Any, claim: ImportBatchDerivationClaim, receipt: Any
) -> None:
    timestamp = _now()

    def update(conn: Any) -> None:
        _require_live_claim(conn, claim)
        changed = conn.execute(
            """
            UPDATE import_batch_fact_source_receipts
               SET status='running', claim_fencing_token=?,
                   invocation_count=invocation_count+1,
                   error_code='', error_message='', updated_at=?
             WHERE root_job_id=? AND source_index=? AND status<>'completed'
            """,
            (
                claim.fencing_token,
                timestamp,
                claim.root.job_id,
                int(receipt["source_index"]),
            ),
        )
        if int(changed.rowcount or 0) != 1:
            raise ImportBatchDerivationRunnerError(
                "batch_runner_fact_source_already_completed",
                "事实来源已被另一个执行者完成",
            )
        conn.execute(
            """
            UPDATE import_batch_derivation_stage_receipts
               SET status='running', error_code='', error_message='', updated_at=?
             WHERE root_job_id=? AND source_set_hash=? AND rule_version=? AND stage=?
            """,
            (
                timestamp,
                claim.root.job_id,
                claim.root.source_set_hash,
                claim.root.rule_version,
                FACT_STAGE,
            ),
        )

    db.run_in_transaction(update, mode="IMMEDIATE")


def _default_fact_extractor(db: Any, ai_service: Any) -> Any:
    from app.services.document_llm_extractor import DocumentLLMExtractor
    from app.services.ingest_pipeline import IngestPipeline

    # Batch extraction must not fan out once per fact.  Later stages own the
    # one-shot derive/conflict/broadcast decisions for the whole frozen batch.
    pipeline = IngestPipeline(
        db,
        ai=None,
        v25_auto_derive=False,
        v25_auto_conflict=False,
    )
    return DocumentLLMExtractor(db, ai_service, ingest_pipeline=pipeline)


def _fail_fact_source(
    db: Any,
    claim: ImportBatchDerivationClaim,
    receipt: Any,
    *,
    code: str,
    message: str,
) -> None:
    timestamp = _now()

    def update(conn: Any) -> None:
        _require_live_claim(conn, claim)
        changed = conn.execute(
            """
            UPDATE import_batch_fact_source_receipts
               SET status='failed', error_code=?, error_message=?, updated_at=?
             WHERE root_job_id=? AND source_index=?
               AND claim_fencing_token=? AND status='running'
            """,
            (
                code,
                message,
                timestamp,
                claim.root.job_id,
                int(receipt["source_index"]),
                claim.fencing_token,
            ),
        )
        if int(changed.rowcount or 0) != 1:
            raise ImportBatchDerivationRunnerError(
                "batch_runner_lease_lost", "旧执行者不得写入事实来源失败回执"
            )
        conn.execute(
            """
            UPDATE import_batch_derivation_stage_receipts
               SET status='failed', error_code=?, error_message=?, updated_at=?
             WHERE root_job_id=? AND source_set_hash=? AND rule_version=? AND stage=?
            """,
            (
                code,
                message,
                timestamp,
                claim.root.job_id,
                claim.root.source_set_hash,
                claim.root.rule_version,
                FACT_STAGE,
            ),
        )
        conn.execute(
            """
            UPDATE import_batch_derivation_runs
               SET state='blocked', lease_owner='', lease_token='', lease_until=NULL,
                   last_error=?, updated_at=? WHERE root_job_id=?
            """,
            (f"{code}:{message}", timestamp, claim.root.job_id),
        )
        conn.execute(
            """
            UPDATE knowledge_jobs
               SET status='failed', processed_items=0, last_error=?, updated_at=?
             WHERE id=? AND job_type=? AND status='running'
            """,
            (f"{code}:{message}", timestamp, claim.root.job_id, JOB_TYPE),
        )

    db.run_in_transaction(update, mode="IMMEDIATE")


def _complete_fact_source(
    db: Any,
    claim: ImportBatchDerivationClaim,
    receipt: Any,
    result: Any,
    *,
    authority_source_id: str,
    source_lifecycle_version: int,
    source_content_hash: str,
) -> int:
    timestamp = _now()
    facts_written = int(getattr(result, "facts_written", 0) or 0)
    duplicate_count = int(getattr(result, "facts_skipped_duplicate", 0) or 0)
    skipped_general = int(getattr(result, "facts_skipped_general", 0) or 0)
    facts_failed = int(getattr(result, "facts_failed", 0) or 0)
    fact_ids = sorted({str(value) for value in getattr(result, "fact_ids", []) if value})
    summary = str(getattr(result, "extraction_summary", "") or "")
    if facts_failed:
        raise ImportBatchDerivationRunnerError(
            "batch_runner_fact_result_failed", "存在写入失败的事实，禁止完成来源回执"
        )
    if facts_written + duplicate_count > 0 and not fact_ids:
        raise ImportBatchDerivationRunnerError(
            "batch_runner_fact_ids_missing", "事实抽取有结果但缺少稳定事实编号"
        )
    if facts_written == 0 and duplicate_count == 0 and not summary.strip():
        raise ImportBatchDerivationRunnerError(
            "batch_runner_zero_fact_summary_missing", "零事实结果缺少可审计摘要"
        )
    outcome = (
        "processed_zero_facts"
        if facts_written == 0 and duplicate_count == 0
        else "processed_with_facts"
    )

    def update(conn: Any) -> int:
        _require_live_claim(conn, claim)
        if fact_ids:
            evidence_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='atomic_fact_source_evidence'"
            ).fetchone()
            if evidence_table is None:
                raise ImportBatchDerivationRunnerError(
                    "batch_runner_fact_effect_receipt_invalid",
                    "事实抽取报告了结果，但权威来源证据账本不存在",
                )
            placeholders = ",".join("?" for _ in fact_ids)
            verified_count = int(
                conn.execute(
                    f"""
                    SELECT COUNT(DISTINCT fact.id)
                      FROM atomic_facts fact
                      JOIN atomic_fact_source_evidence evidence
                        ON evidence.fact_id=fact.id
                      JOIN source_registry source
                        ON source.source_id=evidence.source_registry_id
                     WHERE fact.id IN ({placeholders})
                       AND fact.client_id=? AND fact.status='active'
                       AND evidence.client_id=fact.client_id
                       AND evidence.source_v2_document_id=?
                       AND evidence.source_registry_id=?
                       AND evidence.source_lifecycle_version=?
                       AND evidence.source_content_hash=?
                       AND source.client_id=fact.client_id
                       AND source.status='active'
                       AND source.lifecycle_version=evidence.source_lifecycle_version
                       AND source.content_hash=evidence.source_content_hash
                    """,
                    (
                        *fact_ids,
                        claim.root.client_id,
                        str(receipt["v2_document_id"]),
                        authority_source_id,
                        source_lifecycle_version,
                        source_content_hash,
                    ),
                ).fetchone()[0]
            )
            if verified_count != len(fact_ids):
                raise ImportBatchDerivationRunnerError(
                    "batch_runner_fact_effect_receipt_invalid",
                    "事实编号没有全部绑定到本次冻结资料的有效原始来源",
                )
        changed = conn.execute(
            """
            UPDATE import_batch_fact_source_receipts
               SET status='completed', facts_written=?,
                   facts_skipped_duplicate=?, facts_skipped_general=?,
                   facts_failed=?, outcome=?, fact_ids_json=?,
                   extraction_summary=?, detail_json=?, error_code='',
                   error_message='', completed_at=?, updated_at=?
             WHERE root_job_id=? AND source_index=?
               AND claim_fencing_token=? AND status='running'
            """,
            (
                facts_written,
                duplicate_count,
                skipped_general,
                facts_failed,
                outcome,
                _json(fact_ids),
                summary,
                _json(
                    {
                        "factContractVersion": FACT_CONTRACT_VERSION,
                        "outcome": outcome,
                        "factIds": fact_ids,
                    }
                ),
                timestamp,
                timestamp,
                claim.root.job_id,
                int(receipt["source_index"]),
                claim.fencing_token,
            ),
        )
        if int(changed.rowcount or 0) != 1:
            raise ImportBatchDerivationRunnerError(
                "batch_runner_lease_lost", "旧执行者不得写入事实来源完成回执"
            )
        remaining = int(
            conn.execute(
                """
                SELECT COUNT(1) FROM import_batch_fact_source_receipts
                 WHERE root_job_id=? AND status<>'completed'
                """,
                (claim.root.job_id,),
            ).fetchone()[0]
        )
        conn.execute(
            """
            UPDATE import_batch_derivation_stage_receipts
               SET status='running', detail_json=?, updated_at=?
             WHERE root_job_id=? AND source_set_hash=? AND rule_version=? AND stage=?
            """,
            (
                _json(
                    {
                        "factContractVersion": FACT_CONTRACT_VERSION,
                        "completedSources": claim.root.document_count - remaining,
                        "totalSources": claim.root.document_count,
                    }
                ),
                timestamp,
                claim.root.job_id,
                claim.root.source_set_hash,
                claim.root.rule_version,
                FACT_STAGE,
            ),
        )
        if remaining:
            conn.execute(
                """
                UPDATE import_batch_derivation_runs
                   SET state='waiting', lease_owner='', lease_token='', lease_until=NULL,
                       last_error=?, updated_at=? WHERE root_job_id=?
                """,
                (
                    f"pending_fact_sources:{remaining}",
                    timestamp,
                    claim.root.job_id,
                ),
            )
            conn.execute(
                """
                UPDATE knowledge_jobs
                   SET status='registered', processed_items=0, last_error=?, updated_at=?
                 WHERE id=? AND job_type=? AND status='running'
                """,
                (
                    f"pending_fact_sources:{remaining}",
                    timestamp,
                    claim.root.job_id,
                    JOB_TYPE,
                ),
            )
        return remaining

    return int(db.run_in_transaction(update, mode="IMMEDIATE"))


def _complete_fact_stage_and_block_root(
    db: Any, claim: ImportBatchDerivationClaim
) -> None:
    timestamp = _now()
    pending = ",".join(BLOCKED_STAGES)

    def update(conn: Any) -> None:
        _require_live_claim(conn, claim)
        totals = conn.execute(
            """
            SELECT COUNT(1) AS source_count,
                   SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AS completed_count,
                   SUM(CASE WHEN error_code<>'' OR error_message<>'' THEN 1 ELSE 0 END) AS error_count,
                   COALESCE(SUM(facts_written), 0) AS facts_written,
                   COALESCE(SUM(facts_skipped_duplicate), 0) AS duplicate_count,
                   COALESCE(SUM(CASE WHEN outcome='processed_zero_facts' THEN 1 ELSE 0 END), 0) AS zero_count
              FROM import_batch_fact_source_receipts
             WHERE root_job_id=?
            """,
            (claim.root.job_id,),
        ).fetchone()
        if (
            int(totals["source_count"] or 0) != claim.root.document_count
            or int(totals["completed_count"] or 0) != claim.root.document_count
            or int(totals["error_count"] or 0) != 0
        ):
            raise ImportBatchDerivationRunnerError(
                "batch_runner_fact_stage_incomplete",
                "并非所有冻结资料都形成了无错误事实抽取回执",
            )
        conn.execute(
            """
            UPDATE import_batch_derivation_stage_receipts
               SET status='completed', detail_json=?, error_code='',
                   error_message='', completed_at=?, updated_at=?
             WHERE root_job_id=? AND source_set_hash=? AND rule_version=? AND stage=?
            """,
            (
                _json(
                    {
                        "factContractVersion": FACT_CONTRACT_VERSION,
                        "sourceCount": claim.root.document_count,
                        "factsWritten": int(totals["facts_written"] or 0),
                        "factsSkippedDuplicate": int(totals["duplicate_count"] or 0),
                        "processedZeroFacts": int(totals["zero_count"] or 0),
                    }
                ),
                timestamp,
                timestamp,
                claim.root.job_id,
                claim.root.source_set_hash,
                claim.root.rule_version,
                FACT_STAGE,
            ),
        )
        conn.execute(
            """
            UPDATE import_batch_derivation_runs
               SET state='blocked', lease_owner='', lease_token='', lease_until=NULL,
                   last_error=?, updated_at=? WHERE root_job_id=?
            """,
            (f"pending_required_stages:{pending}", timestamp, claim.root.job_id),
        )
        conn.execute(
            """
            UPDATE knowledge_jobs
               SET status='registered', processed_items=0, last_error=?, updated_at=?
             WHERE id=? AND job_type=? AND status='running'
            """,
            (f"pending_required_stages:{pending}", timestamp, claim.root.job_id, JOB_TYPE),
        )

    db.run_in_transaction(update, mode="IMMEDIATE")


def process_next_import_batch_derivation_root(
    db: Any,
    *,
    data_dir: Path,
    worker_id: str,
    lease_seconds: int = 120,
    fact_lease_seconds: int = 1800,
    ai_service: Any = None,
    fact_extractor_factory: Callable[[Any, Any], Any] = _default_fact_extractor,
    enqueue_projection: Callable[..., Mapping[str, Any]] = enqueue_vector_projection,
    projection_status: Callable[..., Mapping[str, Any] | None] = get_vector_projection_status,
    validate_projection: Callable[..., Mapping[str, Any]] = validate_confirmed_vector_projection,
) -> dict[str, Any] | None:
    """Advance one root by one replay-safe step."""

    claim = claim_next_import_batch_derivation_root(
        db, worker_id=worker_id, lease_seconds=lease_seconds
    )
    if claim is None:
        return None
    root = claim.root
    active_stage = VECTOR_STAGE
    fact_receipt: Any | None = None
    try:
        vector_receipt = db.fetchone(
            """
            SELECT * FROM import_batch_derivation_stage_receipts
             WHERE root_job_id=? AND source_set_hash=? AND rule_version=? AND stage=?
            """,
            (root.job_id, root.source_set_hash, root.rule_version, VECTOR_STAGE),
        )
        if vector_receipt is None:
            raise ImportBatchDerivationRunnerError(
                "batch_runner_vector_receipt_missing", "向量阶段回执不存在"
            )
        if str(vector_receipt["status"] or "") != "completed":
            batch_master_count, batch_chunk_count = _validate_frozen_sources(db, root)
            expected_master_count, expected_chunk_count = _expected_projection_counts(db, root)
            if batch_master_count <= 0 or batch_chunk_count <= 0:
                raise ImportBatchDerivationRunnerError(
                    "batch_runner_empty_batch_rejected",
                    "冻结批次没有可生成向量的正文分块，不能算成功",
                )
            operation_key = str(vector_receipt["operation_key"] or "")
            enqueued = enqueue_projection(
                db,
                client_id=root.client_id,
                reason=f"import_batch_derivation:{root.job_id}",
                operation_key=operation_key,
            )
            job_id = str(enqueued.get("jobId") or "")
            generation = int(enqueued.get("generation") or 0)
            if not job_id or generation <= 0:
                raise ImportBatchDerivationRunnerError(
                    "batch_runner_vector_enqueue_invalid", "向量任务没有返回稳定任务编号和代次"
                )
            status = projection_status(db, client_id=root.client_id)
            status_name = str((status or {}).get("status") or "")
            if status_name in {"queued", "building", "switching", "failed_retryable"}:
                _set_waiting(
                    db,
                    claim,
                    job_id=job_id,
                    generation=generation,
                    expected_master_count=expected_master_count,
                    expected_chunk_count=expected_chunk_count,
                    status=status_name,
                )
                return {
                    "rootJobId": root.job_id,
                    "status": "waiting",
                    "stage": VECTOR_STAGE,
                    "vectorJobId": job_id,
                    "generation": generation,
                }
            if status_name == "ready_empty":
                raise ImportBatchDerivationRunnerError(
                    "batch_runner_ready_empty_rejected",
                    "导入批次包含权威资料，但向量投影为空，不能算成功",
                )
            # ``degraded`` is a confirmed, fenced and queryable projection
            # built with the deterministic fallback embedding provider.  It
            # still has to pass the exact generation/count checks below and
            # the physical Qdrant validation before this stage can complete.
            # Treating it as an unknown terminal state strands otherwise
            # valid imports whenever the preferred embedding runtime is
            # temporarily unavailable.
            if status_name not in {PROJECTION_READY, PROJECTION_DEGRADED}:
                raise ImportBatchDerivationRunnerError(
                    "batch_runner_vector_not_ready",
                    f"向量投影没有形成可确认终态：{status_name or 'missing'}",
                )
            if (
                int(status.get("desiredGeneration") or 0) != generation
                or int(status.get("activeGeneration") or 0) != generation
                or str(status.get("currentJobId") or "") != job_id
                or int(status.get("expectedMasterCount") or 0) != expected_master_count
                or int(status.get("actualMasterCount") or 0) != expected_master_count
                or int(status.get("expectedChunkCount") or 0) != expected_chunk_count
                or int(status.get("actualChunkCount") or 0) != expected_chunk_count
            ):
                raise ImportBatchDerivationRunnerError(
                    "batch_runner_vector_count_mismatch",
                    "向量投影回执的代次、主资料数或分块数与冻结批次不一致",
                )
            validation = validate_projection(
                db, data_dir=Path(data_dir), client_id=root.client_id
            )
            if (
                not bool(validation.get("ready"))
                or int(validation.get("generation") or 0) != generation
                or int(validation.get("masterCount") or 0) != expected_master_count
                or int(validation.get("chunkCount") or 0) != expected_chunk_count
            ):
                raise ImportBatchDerivationRunnerError(
                    "batch_runner_vector_physical_validation_failed",
                    f"向量物理集合未通过逐点核验：{validation.get('reason') or 'count_mismatch'}",
                )
            _validate_frozen_sources(db, root)
            _complete_vector_and_continue(
                db,
                claim,
                job_id=job_id,
                generation=generation,
                master_count=expected_master_count,
                chunk_count=expected_chunk_count,
                validation=validation,
            )
            return {
                "rootJobId": root.job_id,
                "status": "ready_next",
                "completedStage": VECTOR_STAGE,
                "pendingStages": [FACT_STAGE, *BLOCKED_STAGES],
                "masterCount": expected_master_count,
                "chunkCount": expected_chunk_count,
            }

        active_stage = FACT_STAGE
        fact_receipt = _next_fact_source_receipt(db, root)
        if fact_receipt is None:
            _validate_frozen_sources(db, root)
            _complete_fact_stage_and_block_root(db, claim)
            return {
                "rootJobId": root.job_id,
                "status": "blocked",
                "completedStage": FACT_STAGE,
                "pendingStages": list(BLOCKED_STAGES),
            }

        frozen = _frozen_source_for_receipt(root, fact_receipt)
        _validate_frozen_source(db, root, frozen)
        _mark_fact_source_running(db, claim, fact_receipt)
        _extend_live_claim(db, claim, lease_seconds=max(lease_seconds, fact_lease_seconds))
        extractor = fact_extractor_factory(db, ai_service)
        authority_source_id = _canonical_activation_source_id(db, root, frozen)

        def keep_fact_claim_live() -> None:
            _fact_write_guard(db, claim)
            _extend_live_claim(
                db,
                claim,
                lease_seconds=max(lease_seconds, fact_lease_seconds),
            )

        try:
            result = extractor.extract_from_document(
                v2_document_id=str(frozen["v2DocumentId"]),
                ai_session_id=(
                    f"ibdr_fact:{root.job_id}:{int(fact_receipt['source_index'])}:"
                    f"{FACT_CONTRACT_VERSION}"
                ),
                actor_id="system:import-batch-fact-extract",
                client_id_override=root.client_id,
                authoritative_source_registry_id=authority_source_id,
                authoritative_source_lifecycle_version=int(
                    frozen["sourceLifecycleVersions"][authority_source_id]
                ),
                authoritative_source_content_hash=str(
                    frozen["sourceContentHashes"][authority_source_id]
                ),
                authority_write_guard=keep_fact_claim_live,
            )
        except Exception as exc:
            if not _claim_is_live(db, claim):
                return {
                    "rootJobId": root.job_id,
                    "status": "stale",
                    "stage": FACT_STAGE,
                    "errorCode": "batch_runner_lease_lost",
                    "error": "批次运行租约已经失效，旧执行者的整份事实写入已回滚",
                }
            raise ImportBatchDerivationRunnerError(
                "batch_runner_fact_extractor_failed", f"事实抽取执行失败：{exc}"
            ) from exc

        errors = [str(value) for value in getattr(result, "errors", []) if str(value)]
        facts_failed = int(getattr(result, "facts_failed", 0) or 0)
        if errors or facts_failed:
            if not _claim_is_live(db, claim):
                return {
                    "rootJobId": root.job_id,
                    "status": "stale",
                    "stage": FACT_STAGE,
                    "errorCode": "batch_runner_lease_lost",
                    "error": "批次运行租约已经失效，旧执行者不得继续写回",
                }
            detail = errors[0][:300] if errors else ""
            message = (
                f"事实抽取包含 {facts_failed} 条失败、{len(errors)} 个错误"
                + (f"：{detail}" if detail else "")
            )
            _fail_fact_source(
                db,
                claim,
                fact_receipt,
                code="batch_runner_fact_result_failed",
                message=message,
            )
            return {
                "rootJobId": root.job_id,
                "status": "failed",
                "stage": FACT_STAGE,
                "errorCode": "batch_runner_fact_result_failed",
                "error": message,
            }

        # Authorization or version drift while the model was reading must
        # invalidate the entire document result before its durable receipt.
        _validate_frozen_source(db, root, frozen)
        remaining = _complete_fact_source(
            db,
            claim,
            fact_receipt,
            result,
            authority_source_id=authority_source_id,
            source_lifecycle_version=int(
                frozen["sourceLifecycleVersions"][authority_source_id]
            ),
            source_content_hash=str(
                frozen["sourceContentHashes"][authority_source_id]
            ),
        )
        if remaining:
            return {
                "rootJobId": root.job_id,
                "status": "waiting",
                "stage": FACT_STAGE,
                "completedSourceIndex": int(fact_receipt["source_index"]),
                "remainingSources": remaining,
            }
        _validate_frozen_sources(db, root)
        _complete_fact_stage_and_block_root(db, claim)
        return {
            "rootJobId": root.job_id,
            "status": "blocked",
            "completedStage": FACT_STAGE,
            "pendingStages": list(BLOCKED_STAGES),
        }
    except ImportBatchDerivationRunnerError as exc:
        if exc.code == "batch_runner_lease_lost" or not _claim_is_live(db, claim):
            return {
                "rootJobId": root.job_id,
                "status": "stale",
                "stage": active_stage,
                "errorCode": "batch_runner_lease_lost",
                "error": "批次运行租约已经失效，旧执行者不得继续写回",
            }
        if fact_receipt is not None:
            running = db.fetchone(
                "SELECT status, claim_fencing_token FROM import_batch_fact_source_receipts "
                "WHERE root_job_id=? AND source_index=?",
                (root.job_id, int(fact_receipt["source_index"])),
            )
            if (
                running is not None
                and str(running["status"] or "") == "running"
                and int(running["claim_fencing_token"] or 0) == claim.fencing_token
            ):
                _fail_fact_source(db, claim, fact_receipt, code=exc.code, message=str(exc))
            else:
                _fail_claim(db, claim, code=exc.code, message=str(exc), stage=active_stage)
        else:
            _fail_claim(db, claim, code=exc.code, message=str(exc), stage=active_stage)
        return {
            "rootJobId": root.job_id,
            "status": "failed",
            "stage": active_stage,
            "errorCode": exc.code,
            "error": str(exc),
        }
    except ImportBatchDerivationError as exc:
        wrapped = ImportBatchDerivationRunnerError(exc.code, str(exc))
        _fail_claim(db, claim, code=wrapped.code, message=str(wrapped), stage=active_stage)
        return {
            "rootJobId": root.job_id,
            "status": "failed",
            "stage": active_stage,
            "errorCode": wrapped.code,
            "error": str(wrapped),
        }
