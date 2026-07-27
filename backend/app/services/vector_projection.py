"""Durable V2 semantic-vector projection for the Yiyu data highway.

The relational V2 document/chunk tables are authoritative.  Qdrant is a
rebuildable read projection, so source ingestion and vector publication have
separate, honest states.  A generation fence prevents an older build from
publishing after a newer source or authority change.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.db import Database
from app.services.embedding_provider import build_embedding_provider
from app.services.knowledge_base import (
    ensure_qdrant_collection,
    qdrant_client_for,
    qdrant_point_id,
    qdrant_payload_count,
)
from app.services.judgment_projection_authority import (
    current_judgment_projection_predicate,
)
from app.services.lab_runtime_authority import authority_id
from app.services.runtime_schema_contracts import (
    VECTOR_PROJECTION_SCHEMA,
    require_runtime_schema_contract,
)
from app.services.retrieval_model_settings import (
    get_retrieval_model_settings,
    retrieval_embedding_signature,
)

try:
    from qdrant_client.http.models import (
        CreateAlias,
        CreateAliasOperation,
        DeleteAlias,
        DeleteAliasOperation,
        FieldCondition,
        Filter,
        MatchAny,
        MatchValue,
        PointStruct,
    )
except Exception:  # pragma: no cover - runtime dependency guard
    CreateAlias = None  # type: ignore[assignment]
    CreateAliasOperation = None  # type: ignore[assignment]
    DeleteAlias = None  # type: ignore[assignment]
    DeleteAliasOperation = None  # type: ignore[assignment]
    FieldCondition = None  # type: ignore[assignment]
    Filter = None  # type: ignore[assignment]
    MatchAny = None  # type: ignore[assignment]
    MatchValue = None  # type: ignore[assignment]
    PointStruct = None  # type: ignore[assignment]


PROJECTION_QUEUED = "queued"
PROJECTION_BUILDING = "building"
PROJECTION_SWITCHING = "switching"
PROJECTION_READY = "ready"
PROJECTION_READY_EMPTY = "ready_empty"
PROJECTION_DEGRADED = "degraded"
PROJECTION_FAILED_RETRYABLE = "failed_retryable"
PROJECTION_FAILED = "failed"
PROJECTION_SUPERSEDED = "superseded"
TERMINAL_JOB_STATES = {
    PROJECTION_READY,
    PROJECTION_READY_EMPTY,
    PROJECTION_DEGRADED,
    PROJECTION_FAILED,
    PROJECTION_SUPERSEDED,
}
MAX_PROJECTION_ATTEMPTS = 5


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _retry_at(attempt: int) -> str:
    seconds = min(300, max(2, 2 ** max(1, int(attempt))))
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).replace(microsecond=0).isoformat()


def _stable_hash(parts: list[str]) -> str:
    digest = hashlib.sha256()
    for part in parts:
        encoded = str(part).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


@dataclass(frozen=True)
class ProjectionScope:
    organization_id: str
    sandbox_id: str
    client_id: str


@dataclass(frozen=True)
class ProjectionDataset:
    scope: ProjectionScope
    documents: list[dict[str, Any]]
    chunks: list[dict[str, Any]]
    source_set_hash: str
    authority_watermark: str
    acl_generation: str


def ensure_vector_projection_schema(db: Database) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS vector_projection_scopes (
            organization_id TEXT NOT NULL DEFAULT '',
            sandbox_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            desired_generation INTEGER NOT NULL DEFAULT 0,
            active_generation INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'queued',
            configured_signature TEXT NOT NULL DEFAULT '',
            actual_signature TEXT NOT NULL DEFAULT '',
            dimension INTEGER NOT NULL DEFAULT 0,
            authority_watermark TEXT NOT NULL DEFAULT '',
            acl_generation TEXT NOT NULL DEFAULT '',
            source_set_hash TEXT NOT NULL DEFAULT '',
            expected_master_count INTEGER NOT NULL DEFAULT 0,
            expected_chunk_count INTEGER NOT NULL DEFAULT 0,
            actual_master_count INTEGER NOT NULL DEFAULT 0,
            actual_chunk_count INTEGER NOT NULL DEFAULT 0,
            active_master_collection TEXT NOT NULL DEFAULT '',
            active_chunk_collection TEXT NOT NULL DEFAULT '',
            active_fence_token TEXT NOT NULL DEFAULT '',
            current_job_id TEXT,
            error TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(organization_id, sandbox_id, client_id)
        );

        CREATE TABLE IF NOT EXISTS vector_projection_jobs (
            id TEXT PRIMARY KEY,
            organization_id TEXT NOT NULL DEFAULT '',
            sandbox_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'queued',
            configured_signature TEXT NOT NULL DEFAULT '',
            actual_signature TEXT NOT NULL DEFAULT '',
            dimension INTEGER NOT NULL DEFAULT 0,
            authority_watermark TEXT NOT NULL DEFAULT '',
            acl_generation TEXT NOT NULL DEFAULT '',
            source_set_hash TEXT NOT NULL DEFAULT '',
            expected_master_count INTEGER NOT NULL DEFAULT 0,
            expected_chunk_count INTEGER NOT NULL DEFAULT 0,
            actual_master_count INTEGER NOT NULL DEFAULT 0,
            actual_chunk_count INTEGER NOT NULL DEFAULT 0,
            shadow_master_collection TEXT NOT NULL DEFAULT '',
            shadow_chunk_collection TEXT NOT NULL DEFAULT '',
            lease_owner TEXT NOT NULL DEFAULT '',
            lease_token TEXT NOT NULL DEFAULT '',
            lease_until TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            retry_after TEXT,
            error TEXT,
            switch_intent_at TEXT,
            alias_switched_at TEXT,
            confirmed_at TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE(organization_id, sandbox_id, client_id, generation)
        );
        CREATE INDEX IF NOT EXISTS idx_vector_projection_jobs_claim
            ON vector_projection_jobs(status, retry_after, created_at);

        CREATE TABLE IF NOT EXISTS vector_projection_receipts (
            organization_id TEXT NOT NULL DEFAULT '',
            sandbox_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            v2_document_id TEXT NOT NULL,
            content_hash TEXT NOT NULL DEFAULT '',
            configured_signature TEXT NOT NULL DEFAULT '',
            actual_signature TEXT NOT NULL DEFAULT '',
            expected_chunk_count INTEGER NOT NULL DEFAULT 0,
            actual_chunk_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'queued',
            error TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(organization_id, sandbox_id, client_id, generation, v2_document_id)
        );
        CREATE INDEX IF NOT EXISTS idx_vector_projection_receipts_current
            ON vector_projection_receipts(sandbox_id, client_id, generation, status);
        """
    )
    # The experimental database may have created an earlier draft of these
    # tables.  Keep the upgrade additive and recoverable; never rebuild or drop.
    scope_columns = {str(row["name"]) for row in db.fetchall("PRAGMA table_info(vector_projection_scopes)")}
    if "active_fence_token" not in scope_columns:
        db.execute(
            "ALTER TABLE vector_projection_scopes ADD COLUMN active_fence_token TEXT NOT NULL DEFAULT ''"
        )
    job_columns = {str(row["name"]) for row in db.fetchall("PRAGMA table_info(vector_projection_jobs)")}
    if "operation_key" not in job_columns:
        db.execute(
            "ALTER TABLE vector_projection_jobs ADD COLUMN operation_key TEXT NOT NULL DEFAULT ''"
        )
    for column in ("switch_intent_at", "alias_switched_at", "confirmed_at"):
        if column not in job_columns:
            db.execute(f"ALTER TABLE vector_projection_jobs ADD COLUMN {column} TEXT")
    db.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_vector_projection_jobs_operation
        ON vector_projection_jobs(organization_id, sandbox_id, client_id, operation_key)
        WHERE operation_key <> ''
        """
    )
    require_runtime_schema_contract(db, VECTOR_PROJECTION_SCHEMA)


def require_vector_projection_schema(db: Database) -> None:
    """Verify the initialized vector schema without performing DDL."""

    require_runtime_schema_contract(db, VECTOR_PROJECTION_SCHEMA)


def resolve_projection_scope(db: Database, client_id: str) -> ProjectionScope:
    row = db.fetchone(
        """
        SELECT c.id AS client_id,
               COALESCE(c.sandbox_id, '') AS sandbox_id,
               COALESCE(s.organization_id, '') AS organization_id,
               COALESCE(s.status, '') AS sandbox_status
        FROM clients c
        LEFT JOIN sandboxes s ON s.id = c.sandbox_id
        WHERE c.id = ?
        """,
        (client_id,),
    )
    if row is None:
        raise ValueError("vector_projection_client_not_found")
    sandbox_id = str(row["sandbox_id"] or "").strip()
    if not sandbox_id:
        raise ValueError("vector_projection_sandbox_missing")
    if str(row["sandbox_status"] or "") != "active":
        raise ValueError("vector_projection_sandbox_inactive")
    return ProjectionScope(
        organization_id=str(row["organization_id"] or "").strip(),
        sandbox_id=sandbox_id,
        client_id=str(row["client_id"]),
    )


def capture_projection_dataset(db: Database, scope: ProjectionScope) -> ProjectionDataset:
    """Freeze the exact searchable V2 source set for one build generation."""
    documents = [
        dict(row)
        for row in db.fetchall(
            f"""
            SELECT vd.id, vd.document_id, vd.file_name, vd.original_path,
                   vd.managed_path, vd.markdown_path, vd.visible_category,
                   vd.secondary_category, vd.doc_index_text, vd.preview_text,
                   vd.content_hash, vd.updated_at,
                   COALESCE(vd.organization_id, '') AS organization_id,
                   COALESCE(vd.visibility_scope, 'project_public') AS visibility_scope,
                   COALESCE(vd.owner_user_id, '') AS owner_user_id,
                   COALESCE(vd.department_id, '') AS department_id,
                   COALESCE(vd.department_ids_json, '[]') AS department_ids_json,
                   COALESCE(vd.source_entity_type, '') AS source_entity_type,
                   COALESCE(vd.source_entity_id, '') AS source_entity_id
            FROM v2_documents vd
            JOIN documents d ON d.id = vd.document_id AND d.client_id = vd.client_id
            LEFT JOIN knowledge_documents kd
              ON kd.document_id = vd.document_id AND kd.client_id = vd.client_id
            WHERE vd.client_id = ?
              AND (
                COALESCE(vd.organization_id, '') = ''
                OR COALESCE(vd.organization_id, '') = ?
              )
              AND vd.material_layer IN ('evidence', 'external_media_transcript')
              AND vd.parse_status IN ('ready', 'partial_ready')
              AND COALESCE(vd.is_searchable, 1) = 1
              AND COALESCE(d.is_searchable, 1) = 1
              AND COALESCE(NULLIF(vd.lifecycle_status, ''), 'active') = 'active'
              AND COALESCE(NULLIF(d.lifecycle_status, ''), 'active') = 'active'
              AND COALESCE(kd.lifecycle_status, 'current') = 'current'
              AND {current_judgment_projection_predicate("vd")}
              -- A vector projection is a rebuildable consumer, never an
              -- authority source.  Missing registry lineage therefore fails
              -- closed: legacy rows without a currently authorised source
              -- receipt must not silently become searchable again.
              AND EXISTS (
                SELECT 1 FROM source_registry sr_active
                 WHERE sr_active.client_id = vd.client_id
                   AND sr_active.raw_reference = vd.id
                   AND sr_active.status = 'active'
                   AND COALESCE(sr_active.org_id, '') = ?
                   AND COALESCE(sr_active.sandbox_id, '') = ?
              )
            ORDER BY vd.id ASC
            """,
            (
                scope.client_id,
                scope.organization_id,
                scope.organization_id,
                scope.sandbox_id,
            ),
        )
    ]
    document_ids = [str(row["id"]) for row in documents]
    if document_ids:
        placeholders = ",".join("?" for _ in document_ids)
        chunks = [
            dict(row)
            for row in db.fetchall(
                f"""
                SELECT vc.id, vc.v2_document_id, vc.v2_section_id,
                       vc.chunk_index, vc.section_label, vc.content,
                       vc.searchable_text, vc.char_count
                FROM v2_chunks vc
                WHERE vc.v2_document_id IN ({placeholders})
                ORDER BY vc.v2_document_id ASC, vc.chunk_index ASC, vc.id ASC
                """,
                tuple(document_ids),
            )
        ]
    else:
        chunks = []
    source_parts: list[str] = []
    acl_parts: list[str] = []
    watermark = ""
    for row in documents:
        source_parts.extend(
            [
                str(row["id"]),
                str(row["content_hash"] or ""),
                str(row["doc_index_text"] or ""),
                str(row["preview_text"] or ""),
                str(row["file_name"] or ""),
            ]
        )
        watermark = max(watermark, str(row["updated_at"] or ""))
        acl_parts.extend(
            [
                str(row["id"]),
                str(row["organization_id"] or ""),
                str(row["visibility_scope"] or ""),
                str(row["owner_user_id"] or ""),
                str(row["department_id"] or ""),
                str(row["department_ids_json"] or "[]"),
                str(row["source_entity_type"] or ""),
                str(row["source_entity_id"] or ""),
            ]
        )
    for row in chunks:
        source_parts.extend(
            [
                str(row["id"]),
                str(row["v2_document_id"]),
                hashlib.sha256(str(row["searchable_text"] or row["content"] or "").encode("utf-8")).hexdigest(),
            ]
        )
    return ProjectionDataset(
        scope=scope,
        documents=documents,
        chunks=chunks,
        source_set_hash=_stable_hash(source_parts),
        authority_watermark=watermark,
        acl_generation=_stable_hash(acl_parts),
    )


def enqueue_vector_projection(
    db: Database,
    *,
    client_id: str,
    reason: str,
    operation_key: str = "",
) -> dict[str, Any]:
    """Append one desired generation, optionally exactly once per operation.

    ``operation_key`` is deliberately optional so existing source-change calls
    retain their append-only behaviour.  Durable orchestrators pass a stable
    key and can safely retry after a crash between enqueue and local receipt
    persistence: the original generation is returned instead of creating a
    second one.
    """
    require_vector_projection_schema(db)
    scope = resolve_projection_scope(db, client_id)
    timestamp = _now()
    operation_key = str(operation_key or "").strip()

    def _enqueue(conn: Any) -> dict[str, Any]:
        if operation_key:
            idempotent = conn.execute(
                """
                SELECT id, client_id, sandbox_id, organization_id,
                       generation, status
                  FROM vector_projection_jobs
                 WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
                   AND operation_key = ?
                """,
                (
                    scope.organization_id,
                    scope.sandbox_id,
                    scope.client_id,
                    operation_key,
                ),
            ).fetchone()
            if idempotent is not None:
                return {
                    "jobId": str(idempotent["id"]),
                    "clientId": str(idempotent["client_id"]),
                    "sandboxId": str(idempotent["sandbox_id"]),
                    "organizationId": str(idempotent["organization_id"]),
                    "generation": int(idempotent["generation"]),
                    "status": str(idempotent["status"]),
                    "idempotentReplay": True,
                }
        existing = conn.execute(
            """
            SELECT desired_generation FROM vector_projection_scopes
            WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
            """,
            (scope.organization_id, scope.sandbox_id, scope.client_id),
        ).fetchone()
        generation = int(existing["desired_generation"] or 0) + 1 if existing else 1
        job_id = authority_id("vpj", random_length=32)
        conn.execute(
            """
            UPDATE vector_projection_jobs
               SET status = 'superseded', finished_at = ?, updated_at = ?,
                   error = 'superseded_before_claim'
             WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
               AND status = 'queued'
            """,
            (timestamp, timestamp, scope.organization_id, scope.sandbox_id, scope.client_id),
        )
        conn.execute(
            """
            INSERT INTO vector_projection_jobs(
                id, organization_id, sandbox_id, client_id, generation,
                reason, operation_key, status, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
            """,
            (
                job_id,
                scope.organization_id,
                scope.sandbox_id,
                scope.client_id,
                generation,
                str(reason or "source_changed")[:200],
                operation_key,
                timestamp,
                timestamp,
            ),
        )
        conn.execute(
            """
            INSERT INTO vector_projection_scopes(
                organization_id, sandbox_id, client_id, desired_generation,
                active_generation, status, current_job_id, updated_at
            ) VALUES(?, ?, ?, ?, 0, 'queued', ?, ?)
            ON CONFLICT(organization_id, sandbox_id, client_id) DO UPDATE SET
                desired_generation = excluded.desired_generation,
                status = 'queued', current_job_id = excluded.current_job_id,
                error = NULL, updated_at = excluded.updated_at
            """,
            (
                scope.organization_id,
                scope.sandbox_id,
                scope.client_id,
                generation,
                job_id,
                timestamp,
            ),
        )
        return {
            "jobId": job_id,
            "clientId": scope.client_id,
            "sandboxId": scope.sandbox_id,
            "organizationId": scope.organization_id,
            "generation": generation,
            "status": PROJECTION_QUEUED,
        }

    return db.run_in_transaction(_enqueue)


def recover_expired_vector_projection_jobs(db: Database) -> int:
    require_vector_projection_schema(db)
    timestamp = _now()

    def _recover(conn: Any) -> int:
        expired_rows = conn.execute(
            """
            SELECT id, organization_id, sandbox_id, client_id, generation
            FROM vector_projection_jobs
            WHERE status IN ('building', 'switching')
              AND COALESCE(lease_until, '') < ?
            """,
            (timestamp,),
        ).fetchall()
        updated = conn.execute(
            """
            UPDATE vector_projection_jobs
               SET status = 'queued', lease_owner = '', lease_token = '',
                   lease_until = NULL, retry_after = NULL,
                   error = 'worker_lease_expired_requeued', updated_at = ?
             WHERE status IN ('building', 'switching')
               AND COALESCE(lease_until, '') < ?
            """,
            (timestamp, timestamp),
        )
        for row in expired_rows:
            conn.execute(
                """
                UPDATE vector_projection_scopes
                   SET status = 'queued', error = 'worker_lease_expired_requeued', updated_at = ?
                 WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
                   AND desired_generation = ? AND current_job_id = ?
                """,
                (
                    timestamp,
                    str(row["organization_id"]),
                    str(row["sandbox_id"]),
                    str(row["client_id"]),
                    int(row["generation"]),
                    str(row["id"]),
                ),
            )
        return int(updated.rowcount or 0)

    return int(db.run_in_transaction(_recover))


def claim_next_vector_projection_job(
    db: Database,
    *,
    worker_id: str,
    lease_seconds: int = 120,
) -> dict[str, Any] | None:
    require_vector_projection_schema(db)
    # Recovery is part of every claim cycle, not only application startup.  A
    # worker that crashes after Qdrant alias switching must never leave the
    # desired generation permanently stuck in an unconfirmed state.
    recover_expired_vector_projection_jobs(db)
    timestamp = _now()
    lease_until = (datetime.now(timezone.utc) + timedelta(seconds=max(15, lease_seconds))).replace(microsecond=0).isoformat()
    lease_token = uuid.uuid4().hex

    def _claim(conn: Any) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT j.*
            FROM vector_projection_jobs j
            JOIN vector_projection_scopes s
              ON s.organization_id = j.organization_id
             AND s.sandbox_id = j.sandbox_id
             AND s.client_id = j.client_id
             AND s.desired_generation = j.generation
            WHERE j.status IN ('queued', 'failed_retryable')
              AND (j.retry_after IS NULL OR j.retry_after <= ?)
            ORDER BY j.created_at ASC
            LIMIT 1
            """,
            (timestamp,),
        ).fetchone()
        if row is None:
            return None
        updated = conn.execute(
            """
            UPDATE vector_projection_jobs
               SET status = 'building', lease_owner = ?, lease_token = ?,
                   lease_until = ?, attempt_count = attempt_count + 1,
                   started_at = COALESCE(started_at, ?), error = NULL, updated_at = ?
             WHERE id = ? AND generation = ?
               AND status IN ('queued', 'failed_retryable')
            """,
            (
                worker_id,
                lease_token,
                lease_until,
                timestamp,
                timestamp,
                str(row["id"]),
                int(row["generation"]),
            ),
        )
        if updated.rowcount != 1:
            return None
        conn.execute(
            """
            UPDATE vector_projection_scopes
               SET status = 'building', current_job_id = ?, error = NULL, updated_at = ?
             WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
               AND desired_generation = ?
            """,
            (
                str(row["id"]),
                timestamp,
                str(row["organization_id"]),
                str(row["sandbox_id"]),
                str(row["client_id"]),
                int(row["generation"]),
            ),
        )
        claimed = conn.execute("SELECT * FROM vector_projection_jobs WHERE id = ?", (str(row["id"]),)).fetchone()
        return dict(claimed) if claimed is not None else None

    return db.run_in_transaction(_claim)


def mark_vector_projection_failed(
    db: Database,
    *,
    job_id: str,
    lease_token: str,
    error: str,
) -> bool:
    timestamp = _now()

    def _fail(conn: Any) -> bool:
        row = conn.execute("SELECT * FROM vector_projection_jobs WHERE id = ?", (job_id,)).fetchone()
        if (
            row is None
            or str(row["status"]) not in {PROJECTION_BUILDING, PROJECTION_SWITCHING}
            or str(row["lease_token"]) != lease_token
        ):
            return False
        desired = conn.execute(
            """
            SELECT desired_generation FROM vector_projection_scopes
            WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
            """,
            (str(row["organization_id"]), str(row["sandbox_id"]), str(row["client_id"])),
        ).fetchone()
        is_current = bool(desired and int(desired["desired_generation"]) == int(row["generation"]))
        attempt_count = int(row["attempt_count"] or 1)
        retry_allowed = is_current and attempt_count < MAX_PROJECTION_ATTEMPTS
        next_status = (
            PROJECTION_FAILED_RETRYABLE
            if retry_allowed
            else (PROJECTION_FAILED if is_current else PROJECTION_SUPERSEDED)
        )
        retry_after = _retry_at(attempt_count) if retry_allowed else None
        conn.execute(
            """
            UPDATE vector_projection_jobs
               SET status = ?, lease_owner = '', lease_token = '', lease_until = NULL,
                   retry_after = ?, error = ?, finished_at = ?, updated_at = ?
             WHERE id = ? AND lease_token = ? AND status IN ('building', 'switching')
            """,
            (next_status, retry_after, str(error)[:1000], timestamp, timestamp, job_id, lease_token),
        )
        if is_current:
            conn.execute(
                """
                UPDATE vector_projection_scopes
                   SET status = ?, error = ?, updated_at = ?
                 WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
                   AND desired_generation = ?
                """,
                (
                    next_status,
                    str(error)[:1000],
                    timestamp,
                    str(row["organization_id"]),
                    str(row["sandbox_id"]),
                    str(row["client_id"]),
                    int(row["generation"]),
                ),
            )
        return True

    return bool(db.run_in_transaction(_fail))


def renew_vector_projection_lease(
    db: Database,
    *,
    job_id: str,
    lease_token: str,
    lease_seconds: int = 120,
) -> bool:
    timestamp = _now()
    lease_until = (datetime.now(timezone.utc) + timedelta(seconds=max(15, lease_seconds))).replace(
        microsecond=0
    ).isoformat()

    def _renew(conn: Any) -> bool:
        updated = conn.execute(
            """
            UPDATE vector_projection_jobs
               SET lease_until = ?, updated_at = ?
             WHERE id = ? AND lease_token = ? AND status IN ('building', 'switching')
               AND COALESCE(lease_until, '') >= ?
            """,
            (lease_until, timestamp, job_id, lease_token, timestamp),
        )
        return updated.rowcount == 1

    return bool(db.run_in_transaction(_renew))


def _projection_collection_names(
    scope: ProjectionScope,
    *,
    generation: int,
    lease_token: str,
    actual_signature: str,
) -> dict[str, str]:
    scope_hash = _stable_hash(
        [scope.organization_id, scope.sandbox_id, scope.client_id]
    )[:14]
    signature_hash = hashlib.sha256(actual_signature.encode("utf-8")).hexdigest()[:12]
    fence_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()[:12]
    suffix = f"{scope_hash}_{signature_hash}_g{generation}_{fence_hash}"
    return {
        "master": f"yiyu_vp_master_{suffix}",
        "chunk": f"yiyu_vp_chunk_{suffix}",
        "masterAlias": f"yiyu_vp_master_active_{scope_hash}",
        "chunkAlias": f"yiyu_vp_chunk_active_{scope_hash}",
    }


def _embed_projection_texts(
    provider: Any,
    texts: list[str],
    *,
    db: Database,
    job_id: str,
    lease_token: str,
) -> tuple[list[list[float]], Any, bool]:
    vectors: list[list[float]] = []
    actual_meta: Any | None = None
    fallback_used = False
    for offset in range(0, len(texts), 32):
        if not renew_vector_projection_lease(
            db,
            job_id=job_id,
            lease_token=lease_token,
            lease_seconds=180,
        ):
            raise RuntimeError("vector_projection_lease_lost")
        batch_vectors, batch_meta = provider.embed_texts(texts[offset : offset + 32])
        if len(batch_vectors) != len(texts[offset : offset + 32]):
            raise RuntimeError("vector_projection_embedding_count_mismatch")
        if actual_meta is None:
            actual_meta = batch_meta
        elif (
            str(actual_meta.signature) != str(batch_meta.signature)
            or int(actual_meta.dimension) != int(batch_meta.dimension)
        ):
            raise RuntimeError("vector_projection_provider_changed_mid_build")
        if any(len(vector) != int(batch_meta.dimension) for vector in batch_vectors):
            raise RuntimeError("vector_projection_embedding_dimension_mismatch")
        fallback_used = fallback_used or bool(batch_meta.fallbackUsed)
        vectors.extend(batch_vectors)
    if actual_meta is None:
        actual_meta = provider.get_meta()
    return vectors, actual_meta, fallback_used


def _qdrant_exact_payloads(client: Any, collection_name: str) -> dict[str, dict[str, Any]]:
    payloads: dict[str, dict[str, Any]] = {}
    offset: Any | None = None
    while True:
        records, next_offset = client.scroll(
            collection_name=collection_name,
            limit=256,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        payloads.update(
            {
                str(record.id): dict(getattr(record, "payload", {}) or {})
                for record in records
            }
        )
        if next_offset is None:
            break
        offset = next_offset
    return payloads


def _qdrant_exact_ids(client: Any, collection_name: str) -> set[str]:
    return set(_qdrant_exact_payloads(client, collection_name))


def _expected_projection_payloads(
    dataset: ProjectionDataset,
    *,
    generation: int,
    fence_token: str,
    configured_signature: str,
    actual_signature: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    scope = dataset.scope
    common = {
        "organization_id": scope.organization_id,
        "sandbox_id": scope.sandbox_id,
        "client_id": scope.client_id,
        "generation": generation,
        "fence_token": fence_token,
        "configured_signature": configured_signature,
        "actual_signature": actual_signature,
        "source_set_hash": dataset.source_set_hash,
        "acl_generation": dataset.acl_generation,
        "authority_watermark": dataset.authority_watermark,
    }
    master_payloads: dict[str, dict[str, Any]] = {}
    documents_by_id = {str(row["id"]): row for row in dataset.documents}
    for row in dataset.documents:
        master_text = str(
            row.get("doc_index_text") or row.get("preview_text") or row.get("file_name") or ""
        )
        master_payloads[qdrant_point_id("v2_master", str(row["id"]))] = {
            **common,
            "v2_document_id": str(row["id"]),
            "document_id": str(row["document_id"]),
            "content_hash": str(row.get("content_hash") or ""),
            "point_input_hash": _stable_hash(
                [str(row["id"]), str(row.get("content_hash") or ""), master_text]
            ),
            "visibility_scope": str(row.get("visibility_scope") or "project_public"),
            "owner_user_id": str(row.get("owner_user_id") or ""),
            "department_id": str(row.get("department_id") or ""),
            "department_ids_json": str(row.get("department_ids_json") or "[]"),
        }
    chunk_payloads: dict[str, dict[str, Any]] = {}
    for row in dataset.chunks:
        parent = documents_by_id[str(row["v2_document_id"])]
        chunk_text = str(row.get("searchable_text") or row.get("content") or "")
        chunk_payloads[qdrant_point_id("v2_chunk", str(row["id"]))] = {
            **common,
            "v2_document_id": str(row["v2_document_id"]),
            "v2_chunk_id": str(row["id"]),
            "content_hash": str(parent.get("content_hash") or ""),
            "point_input_hash": _stable_hash(
                [
                    str(row["id"]),
                    str(row["v2_document_id"]),
                    str(parent.get("content_hash") or ""),
                    chunk_text,
                ]
            ),
            "visibility_scope": str(parent.get("visibility_scope") or "project_public"),
            "owner_user_id": str(parent.get("owner_user_id") or ""),
            "department_id": str(parent.get("department_id") or ""),
            "department_ids_json": str(parent.get("department_ids_json") or "[]"),
        }
    return master_payloads, chunk_payloads


def _payloads_match_exactly(
    actual: dict[str, dict[str, Any]],
    expected: dict[str, dict[str, Any]],
) -> bool:
    if set(actual) != set(expected):
        return False
    return all(
        all(actual[point_id].get(key) == value for key, value in expected_payload.items())
        for point_id, expected_payload in expected.items()
    )


def _switch_projection_aliases(
    client: Any,
    *,
    master_collection: str,
    chunk_collection: str,
    master_alias: str,
    chunk_alias: str,
) -> None:
    if any(
        item is None
        for item in (CreateAlias, CreateAliasOperation, DeleteAlias, DeleteAliasOperation)
    ):
        raise RuntimeError("qdrant_alias_models_unavailable")
    existing = {str(item.alias_name) for item in client.get_aliases().aliases}
    operations: list[Any] = []
    if master_alias in existing:
        operations.append(
            DeleteAliasOperation(delete_alias=DeleteAlias(alias_name=master_alias))
        )
    if chunk_alias in existing:
        operations.append(
            DeleteAliasOperation(delete_alias=DeleteAlias(alias_name=chunk_alias))
        )
    operations.extend(
        [
            CreateAliasOperation(
                create_alias=CreateAlias(
                    collection_name=master_collection,
                    alias_name=master_alias,
                )
            ),
            CreateAliasOperation(
                create_alias=CreateAlias(
                    collection_name=chunk_collection,
                    alias_name=chunk_alias,
                )
            ),
        ]
    )
    client.update_collection_aliases(change_aliases_operations=operations)


def _projection_alias_targets(client: Any) -> dict[str, str]:
    """Return the exact alias -> physical collection mapping from Qdrant."""
    targets: dict[str, str] = {}
    for item in client.get_aliases().aliases:
        alias_name = str(getattr(item, "alias_name", "") or "")
        collection_name = str(getattr(item, "collection_name", "") or "")
        if alias_name:
            targets[alias_name] = collection_name
    return targets


def _verify_projection_aliases(
    client: Any,
    *,
    master_collection: str,
    chunk_collection: str,
    master_alias: str,
    chunk_alias: str,
) -> None:
    targets = _projection_alias_targets(client)
    if targets.get(master_alias) != master_collection:
        raise RuntimeError("vector_projection_master_alias_mismatch")
    if targets.get(chunk_alias) != chunk_collection:
        raise RuntimeError("vector_projection_chunk_alias_mismatch")


def run_vector_projection_job(
    db: Database,
    *,
    data_dir: Path,
    job: dict[str, Any],
    ai_service: Any | None = None,
) -> dict[str, Any]:
    """Build a fenced shadow projection and publish only after exact parity.

    SQLite and Qdrant cannot share a transaction.  Readers therefore use the
    concrete collection recorded by the confirmed SQLite generation, never an
    unconfirmed alias or a legacy collection.  The alias switch is an atomic
    Qdrant operation; the following SQLite CAS is the publication confirmation.
    """
    job_id = str(job["id"])
    lease_token = str(job.get("lease_token") or "")
    generation = int(job["generation"])
    if not lease_token or str(job.get("status")) != PROJECTION_BUILDING:
        raise RuntimeError("vector_projection_job_not_claimed")
    scope = ProjectionScope(
        organization_id=str(job["organization_id"]),
        sandbox_id=str(job["sandbox_id"]),
        client_id=str(job["client_id"]),
    )
    current_scope = resolve_projection_scope(db, scope.client_id)
    if current_scope != scope:
        raise RuntimeError("vector_projection_scope_changed")
    dataset = capture_projection_dataset(db, scope)
    settings = get_retrieval_model_settings(db)
    configured_signature = retrieval_embedding_signature(settings)
    provider = build_embedding_provider(settings, ai_service=ai_service)
    master_texts = [
        str(row.get("doc_index_text") or row.get("preview_text") or row.get("file_name") or "")
        for row in dataset.documents
    ]
    chunk_texts = [
        str(row.get("searchable_text") or row.get("content") or "")
        for row in dataset.chunks
    ]
    master_vectors, master_meta, master_fallback = _embed_projection_texts(
        provider,
        master_texts,
        db=db,
        job_id=job_id,
        lease_token=lease_token,
    )
    chunk_vectors, chunk_meta, chunk_fallback = _embed_projection_texts(
        provider,
        chunk_texts,
        db=db,
        job_id=job_id,
        lease_token=lease_token,
    )
    if (
        str(master_meta.signature) != str(chunk_meta.signature)
        or int(master_meta.dimension) != int(chunk_meta.dimension)
    ):
        raise RuntimeError("vector_projection_master_chunk_signature_mismatch")
    actual_signature = str(master_meta.signature)
    dimension = int(master_meta.dimension)
    fallback_used = master_fallback or chunk_fallback
    names = _projection_collection_names(
        scope,
        generation=generation,
        lease_token=lease_token,
        actual_signature=actual_signature,
    )
    client = qdrant_client_for(data_dir)
    if client is None or PointStruct is None:
        raise RuntimeError("vector_projection_qdrant_unavailable")
    existing_collections = {item.name for item in client.get_collections().collections}
    for name in (names["master"], names["chunk"]):
        if name in existing_collections:
            client.delete_collection(collection_name=name)
        ensure_qdrant_collection(client, name, vector_size=dimension)
    document_by_id = {str(row["id"]): row for row in dataset.documents}
    master_points = []
    for row, vector in zip(dataset.documents, master_vectors, strict=True):
        master_text = str(row.get("doc_index_text") or row.get("preview_text") or row.get("file_name") or "")
        master_points.append(
            PointStruct(
                id=qdrant_point_id("v2_master", str(row["id"])),
                vector=vector,
                payload={
                    "organization_id": scope.organization_id,
                    "sandbox_id": scope.sandbox_id,
                    "client_id": scope.client_id,
                    "v2_document_id": str(row["id"]),
                    "document_id": str(row["document_id"]),
                    "generation": generation,
                    "fence_token": lease_token,
                    "configured_signature": configured_signature,
                    "actual_signature": actual_signature,
                    "source_set_hash": dataset.source_set_hash,
                    "acl_generation": dataset.acl_generation,
                    "authority_watermark": dataset.authority_watermark,
                    "content_hash": str(row.get("content_hash") or ""),
                    "point_input_hash": _stable_hash(
                        [str(row["id"]), str(row.get("content_hash") or ""), master_text]
                    ),
                    "visibility_scope": str(row.get("visibility_scope") or "project_public"),
                    "owner_user_id": str(row.get("owner_user_id") or ""),
                    "department_id": str(row.get("department_id") or ""),
                    "department_ids_json": str(row.get("department_ids_json") or "[]"),
                },
            )
        )
    chunk_points = []
    for row, vector in zip(dataset.chunks, chunk_vectors, strict=True):
        parent = document_by_id[str(row["v2_document_id"])]
        chunk_text = str(row.get("searchable_text") or row.get("content") or "")
        chunk_points.append(
            PointStruct(
                id=qdrant_point_id("v2_chunk", str(row["id"])),
                vector=vector,
                payload={
                    "organization_id": scope.organization_id,
                    "sandbox_id": scope.sandbox_id,
                    "client_id": scope.client_id,
                    "v2_document_id": str(row["v2_document_id"]),
                    "v2_chunk_id": str(row["id"]),
                    "generation": generation,
                    "fence_token": lease_token,
                    "configured_signature": configured_signature,
                    "actual_signature": actual_signature,
                    "source_set_hash": dataset.source_set_hash,
                    "acl_generation": dataset.acl_generation,
                    "authority_watermark": dataset.authority_watermark,
                    "content_hash": str(parent.get("content_hash") or ""),
                    "point_input_hash": _stable_hash(
                        [
                            str(row["id"]),
                            str(row["v2_document_id"]),
                            str(parent.get("content_hash") or ""),
                            chunk_text,
                        ]
                    ),
                    "visibility_scope": str(parent.get("visibility_scope") or "project_public"),
                    "owner_user_id": str(parent.get("owner_user_id") or ""),
                    "department_id": str(parent.get("department_id") or ""),
                    "department_ids_json": str(parent.get("department_ids_json") or "[]"),
                },
            )
        )
    for offset in range(0, len(master_points), 128):
        client.upsert(
            collection_name=names["master"],
            points=master_points[offset : offset + 128],
            wait=True,
        )
    for offset in range(0, len(chunk_points), 128):
        client.upsert(
            collection_name=names["chunk"],
            points=chunk_points[offset : offset + 128],
            wait=True,
        )
    expected_master_ids = {
        qdrant_point_id("v2_master", str(row["id"])) for row in dataset.documents
    }
    expected_chunk_ids = {
        qdrant_point_id("v2_chunk", str(row["id"])) for row in dataset.chunks
    }
    if qdrant_payload_count(client, names["master"]) != len(expected_master_ids):
        raise RuntimeError("vector_projection_master_count_mismatch")
    if qdrant_payload_count(client, names["chunk"]) != len(expected_chunk_ids):
        raise RuntimeError("vector_projection_chunk_count_mismatch")
    if _qdrant_exact_ids(client, names["master"]) != expected_master_ids:
        raise RuntimeError("vector_projection_master_id_mismatch")
    if _qdrant_exact_ids(client, names["chunk"]) != expected_chunk_ids:
        raise RuntimeError("vector_projection_chunk_id_mismatch")
    expected_master_payloads, expected_chunk_payloads = _expected_projection_payloads(
        dataset,
        generation=generation,
        fence_token=lease_token,
        configured_signature=configured_signature,
        actual_signature=actual_signature,
    )
    if not _payloads_match_exactly(
        _qdrant_exact_payloads(client, names["master"]),
        expected_master_payloads,
    ):
        raise RuntimeError("vector_projection_master_payload_mismatch")
    if not _payloads_match_exactly(
        _qdrant_exact_payloads(client, names["chunk"]),
        expected_chunk_payloads,
    ):
        raise RuntimeError("vector_projection_chunk_payload_mismatch")
    refreshed_scope = resolve_projection_scope(db, scope.client_id)
    refreshed_dataset = capture_projection_dataset(db, refreshed_scope)
    if refreshed_scope != scope or (
        refreshed_dataset.source_set_hash != dataset.source_set_hash
        or refreshed_dataset.acl_generation != dataset.acl_generation
        or refreshed_dataset.authority_watermark != dataset.authority_watermark
    ):
        raise RuntimeError("vector_projection_dataset_changed")
    if not renew_vector_projection_lease(
        db,
        job_id=job_id,
        lease_token=lease_token,
        lease_seconds=180,
    ):
        raise RuntimeError("vector_projection_lease_lost_before_switch")
    timestamp = _now()

    def _record_switch_intent(conn: Any) -> bool:
        current = conn.execute(
            """
            SELECT desired_generation FROM vector_projection_scopes
            WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
            """,
            (scope.organization_id, scope.sandbox_id, scope.client_id),
        ).fetchone()
        if current is None or int(current["desired_generation"]) != generation:
            return False
        updated = conn.execute(
            """
            UPDATE vector_projection_jobs
               SET status = 'switching', configured_signature = ?, actual_signature = ?,
                   dimension = ?, authority_watermark = ?, acl_generation = ?,
                   source_set_hash = ?, expected_master_count = ?, expected_chunk_count = ?,
                   actual_master_count = ?, actual_chunk_count = ?,
                   shadow_master_collection = ?, shadow_chunk_collection = ?,
                   switch_intent_at = ?, updated_at = ?
             WHERE id = ? AND generation = ? AND lease_token = ? AND status = 'building'
               AND COALESCE(lease_until, '') >= ?
            """,
            (
                configured_signature,
                actual_signature,
                dimension,
                dataset.authority_watermark,
                dataset.acl_generation,
                dataset.source_set_hash,
                len(expected_master_ids),
                len(expected_chunk_ids),
                len(expected_master_ids),
                len(expected_chunk_ids),
                names["master"],
                names["chunk"],
                timestamp,
                timestamp,
                job_id,
                generation,
                lease_token,
                timestamp,
            ),
        )
        return updated.rowcount == 1

    if not db.run_in_transaction(_record_switch_intent):
        raise RuntimeError("vector_projection_generation_fence_rejected")
    _switch_projection_aliases(
        client,
        master_collection=names["master"],
        chunk_collection=names["chunk"],
        master_alias=names["masterAlias"],
        chunk_alias=names["chunkAlias"],
    )
    _verify_projection_aliases(
        client,
        master_collection=names["master"],
        chunk_collection=names["chunk"],
        master_alias=names["masterAlias"],
        chunk_alias=names["chunkAlias"],
    )
    if not renew_vector_projection_lease(
        db,
        job_id=job_id,
        lease_token=lease_token,
        lease_seconds=180,
    ):
        raise RuntimeError("vector_projection_lease_lost_after_alias_switch")
    alias_switched_at = _now()
    def _record_alias_receipt(conn: Any) -> bool:
        updated = conn.execute(
            """
            UPDATE vector_projection_jobs SET alias_switched_at = ?, updated_at = ?
            WHERE id = ? AND generation = ? AND lease_token = ? AND status = 'switching'
              AND COALESCE(lease_until, '') >= ?
            """,
            (
                alias_switched_at,
                alias_switched_at,
                job_id,
                generation,
                lease_token,
                alias_switched_at,
            ),
        )
        return updated.rowcount == 1

    if not db.run_in_transaction(_record_alias_receipt):
        raise RuntimeError("vector_projection_alias_receipt_fence_rejected")
    final_status = (
        PROJECTION_READY_EMPTY
        if not expected_master_ids and not expected_chunk_ids
        else (PROJECTION_DEGRADED if fallback_used else PROJECTION_READY)
    )
    confirmed_at = _now()

    def _confirm(conn: Any) -> bool:
        current = conn.execute(
            """
            SELECT desired_generation FROM vector_projection_scopes
            WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
            """,
            (scope.organization_id, scope.sandbox_id, scope.client_id),
        ).fetchone()
        if current is None or int(current["desired_generation"]) != generation:
            return False
        updated = conn.execute(
            """
            UPDATE vector_projection_jobs
               SET status = ?, confirmed_at = ?, finished_at = ?, updated_at = ?,
                   lease_owner = '', lease_token = '', lease_until = NULL, error = ?
             WHERE id = ? AND generation = ? AND lease_token = ? AND status = 'switching'
               AND COALESCE(lease_until, '') >= ?
            """,
            (
                final_status,
                confirmed_at,
                confirmed_at,
                confirmed_at,
                str(master_meta.error or chunk_meta.error or "")[:1000] or None,
                job_id,
                generation,
                lease_token,
                confirmed_at,
            ),
        )
        if updated.rowcount != 1:
            return False
        conn.execute(
            """
            UPDATE vector_projection_scopes
               SET active_generation = ?, status = ?, configured_signature = ?,
                   actual_signature = ?, dimension = ?, authority_watermark = ?,
                   acl_generation = ?, source_set_hash = ?, expected_master_count = ?,
                   expected_chunk_count = ?, actual_master_count = ?, actual_chunk_count = ?,
                   active_master_collection = ?, active_chunk_collection = ?,
                   active_fence_token = ?, current_job_id = ?, error = ?, updated_at = ?
             WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
               AND desired_generation = ?
            """,
            (
                generation,
                final_status,
                configured_signature,
                actual_signature,
                dimension,
                dataset.authority_watermark,
                dataset.acl_generation,
                dataset.source_set_hash,
                len(expected_master_ids),
                len(expected_chunk_ids),
                len(expected_master_ids),
                len(expected_chunk_ids),
                names["master"],
                names["chunk"],
                lease_token,
                job_id,
                str(master_meta.error or chunk_meta.error or "")[:1000] or None,
                confirmed_at,
                scope.organization_id,
                scope.sandbox_id,
                scope.client_id,
                generation,
            ),
        )
        chunk_counts: dict[str, int] = {}
        for chunk in dataset.chunks:
            parent_id = str(chunk["v2_document_id"])
            chunk_counts[parent_id] = chunk_counts.get(parent_id, 0) + 1
        for document in dataset.documents:
            document_id = str(document["id"])
            expected_chunks = chunk_counts.get(document_id, 0)
            conn.execute(
                """
                INSERT INTO vector_projection_receipts(
                    organization_id, sandbox_id, client_id, generation,
                    v2_document_id, content_hash, configured_signature,
                    actual_signature, expected_chunk_count, actual_chunk_count,
                    status, error, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(organization_id, sandbox_id, client_id, generation, v2_document_id)
                DO UPDATE SET content_hash = excluded.content_hash,
                    configured_signature = excluded.configured_signature,
                    actual_signature = excluded.actual_signature,
                    expected_chunk_count = excluded.expected_chunk_count,
                    actual_chunk_count = excluded.actual_chunk_count,
                    status = excluded.status, error = excluded.error,
                    updated_at = excluded.updated_at
                """,
                (
                    scope.organization_id,
                    scope.sandbox_id,
                    scope.client_id,
                    generation,
                    document_id,
                    str(document.get("content_hash") or ""),
                    configured_signature,
                    actual_signature,
                    expected_chunks,
                    expected_chunks,
                    final_status,
                    str(master_meta.error or chunk_meta.error or "")[:1000] or None,
                    confirmed_at,
                ),
            )
        return True

    if not db.run_in_transaction(_confirm):
        raise RuntimeError("vector_projection_confirmation_fence_rejected")
    return {
        "jobId": job_id,
        "clientId": scope.client_id,
        "generation": generation,
        "status": final_status,
        "configuredSignature": configured_signature,
        "actualSignature": actual_signature,
        "fallbackUsed": fallback_used,
        "masterIndexed": len(expected_master_ids),
        "chunkIndexed": len(expected_chunk_ids),
        "masterCollection": names["master"],
        "chunkCollection": names["chunk"],
    }


def process_next_vector_projection_job(
    db: Database,
    *,
    data_dir: Path,
    worker_id: str,
    ai_service: Any | None = None,
) -> dict[str, Any] | None:
    job = claim_next_vector_projection_job(db, worker_id=worker_id, lease_seconds=180)
    if job is None:
        return None
    try:
        return run_vector_projection_job(
            db,
            data_dir=data_dir,
            job=job,
            ai_service=ai_service,
        )
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        if error == "vector_projection_dataset_changed":
            enqueue_vector_projection(
                db,
                client_id=str(job["client_id"]),
                reason="dataset_changed_during_projection",
            )
        mark_vector_projection_failed(
            db,
            job_id=str(job["id"]),
            lease_token=str(job["lease_token"]),
            error=error,
        )
        failed_row = db.fetchone(
            "SELECT status FROM vector_projection_jobs WHERE id = ?",
            (str(job["id"]),),
        )
        return {
            "jobId": str(job["id"]),
            "clientId": str(job["client_id"]),
            "generation": int(job["generation"]),
            "status": str(failed_row["status"] if failed_row is not None else PROJECTION_FAILED_RETRYABLE),
            "error": error,
        }


def get_vector_projection_status(db: Database, *, client_id: str) -> dict[str, Any] | None:
    require_vector_projection_schema(db)
    scope = resolve_projection_scope(db, client_id)
    row = db.fetchone(
        """
        SELECT * FROM vector_projection_scopes
        WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
        """,
        (scope.organization_id, scope.sandbox_id, scope.client_id),
    )
    if row is None:
        return None
    return {
        "organizationId": str(row["organization_id"]),
        "sandboxId": str(row["sandbox_id"]),
        "clientId": str(row["client_id"]),
        "desiredGeneration": int(row["desired_generation"] or 0),
        "activeGeneration": int(row["active_generation"] or 0),
        "status": str(row["status"]),
        "configuredSignature": str(row["configured_signature"] or ""),
        "actualSignature": str(row["actual_signature"] or ""),
        "dimension": int(row["dimension"] or 0),
        "authorityWatermark": str(row["authority_watermark"] or ""),
        "aclGeneration": str(row["acl_generation"] or ""),
        "sourceSetHash": str(row["source_set_hash"] or ""),
        "expectedMasterCount": int(row["expected_master_count"] or 0),
        "expectedChunkCount": int(row["expected_chunk_count"] or 0),
        "actualMasterCount": int(row["actual_master_count"] or 0),
        "actualChunkCount": int(row["actual_chunk_count"] or 0),
        "activeMasterCollection": str(row["active_master_collection"] or ""),
        "activeChunkCollection": str(row["active_chunk_collection"] or ""),
        "activeFenceToken": str(row["active_fence_token"] or ""),
        "currentJobId": str(row["current_job_id"] or "") or None,
        "error": str(row["error"] or "") or None,
        "updatedAt": str(row["updated_at"]),
    }


def _confirmed_projection_read_target(
    db: Database,
    *,
    client_id: str,
) -> tuple[ProjectionScope, ProjectionDataset, dict[str, Any]] | None:
    """Resolve a read target only when SQLite confirms the exact current source set.

    A Qdrant alias is deliberately not a read authority.  It may have moved just
    before a process crash while SQLite still points at the older confirmed
    generation.  Readers use the concrete collection names below and fail back
    to lexical retrieval when sources or ACLs have changed since publication.
    """
    status = get_vector_projection_status(db, client_id=client_id)
    if status is None:
        return None
    if str(status["status"]) not in {
        PROJECTION_READY,
        PROJECTION_READY_EMPTY,
        PROJECTION_DEGRADED,
    }:
        return None
    if int(status["activeGeneration"]) <= 0 or int(status["desiredGeneration"]) != int(
        status["activeGeneration"]
    ):
        return None
    current_configured_signature = retrieval_embedding_signature(
        get_retrieval_model_settings(db)
    )
    if current_configured_signature != str(status["configuredSignature"]):
        return None
    scope = resolve_projection_scope(db, client_id)
    dataset = capture_projection_dataset(db, scope)
    if (
        dataset.source_set_hash != str(status["sourceSetHash"])
        or dataset.acl_generation != str(status["aclGeneration"])
        or dataset.authority_watermark != str(status["authorityWatermark"])
    ):
        return None
    if str(status["status"]) != PROJECTION_READY_EMPTY and (
        not str(status["activeMasterCollection"])
        or not str(status["activeChunkCollection"])
    ):
        return None
    return scope, dataset, status


def validate_confirmed_vector_projection(
    db: Database,
    *,
    data_dir: Path,
    client_id: str,
) -> dict[str, Any]:
    """Prove the confirmed source set and both physical point sets still agree."""
    target = _confirmed_projection_read_target(db, client_id=client_id)
    if target is None:
        return {"ready": False, "reason": "no_confirmed_current_projection"}
    _scope, dataset, status = target
    client = qdrant_client_for(data_dir)
    if client is None:
        return {"ready": False, "reason": "qdrant_unavailable"}
    master_collection = str(status["activeMasterCollection"])
    chunk_collection = str(status["activeChunkCollection"])
    collection_names = {str(item.name) for item in client.get_collections().collections}
    if master_collection not in collection_names or chunk_collection not in collection_names:
        return {"ready": False, "reason": "confirmed_collection_missing"}
    expected_master_ids = {
        qdrant_point_id("v2_master", str(row["id"])) for row in dataset.documents
    }
    expected_chunk_ids = {
        qdrant_point_id("v2_chunk", str(row["id"])) for row in dataset.chunks
    }
    actual_master_payloads = _qdrant_exact_payloads(client, master_collection)
    actual_chunk_payloads = _qdrant_exact_payloads(client, chunk_collection)
    if set(actual_master_payloads) != expected_master_ids:
        return {"ready": False, "reason": "confirmed_master_point_set_mismatch"}
    if set(actual_chunk_payloads) != expected_chunk_ids:
        return {"ready": False, "reason": "confirmed_chunk_point_set_mismatch"}
    expected_master_payloads, expected_chunk_payloads = _expected_projection_payloads(
        dataset,
        generation=int(status["activeGeneration"]),
        fence_token=str(status["activeFenceToken"]),
        configured_signature=str(status["configuredSignature"]),
        actual_signature=str(status["actualSignature"]),
    )
    if not _payloads_match_exactly(actual_master_payloads, expected_master_payloads):
        return {"ready": False, "reason": "confirmed_master_payload_mismatch"}
    if not _payloads_match_exactly(actual_chunk_payloads, expected_chunk_payloads):
        return {"ready": False, "reason": "confirmed_chunk_payload_mismatch"}
    return {
        "ready": True,
        "reason": None,
        "generation": int(status["activeGeneration"]),
        "masterCount": len(expected_master_ids),
        "chunkCount": len(expected_chunk_ids),
    }


def _projection_query_filter(
    scope: ProjectionScope,
    *,
    generation: int,
    allowed_v2_document_ids: list[str],
) -> Any | None:
    if any(item is None for item in (Filter, FieldCondition, MatchValue, MatchAny)):
        return None
    return Filter(
        must=[
            FieldCondition(key="organization_id", match=MatchValue(value=scope.organization_id)),
            FieldCondition(key="sandbox_id", match=MatchValue(value=scope.sandbox_id)),
            FieldCondition(key="client_id", match=MatchValue(value=scope.client_id)),
            FieldCondition(key="generation", match=MatchValue(value=generation)),
            FieldCondition(
                key="v2_document_id",
                match=MatchAny(any=allowed_v2_document_ids),
            ),
        ]
    )


def _query_projection_collection(
    client: Any,
    *,
    collection_name: str,
    vector: list[float],
    query_filter: Any,
    limit: int,
) -> list[Any]:
    if not hasattr(client, "query_points"):
        raise RuntimeError("vector_projection_query_api_unavailable")
    response = client.query_points(
        collection_name=collection_name,
        query=vector,
        query_filter=query_filter,
        limit=max(1, limit),
        with_payload=True,
        with_vectors=False,
    )
    return list(getattr(response, "points", []) or [])


def search_confirmed_vector_projection(
    db: Database,
    *,
    data_dir: Path,
    client_id: str,
    prompt: str,
    allowed_v2_document_ids: set[str] | list[str] | tuple[str, ...],
    limit: int = 24,
    ai_service: Any | None = None,
) -> dict[str, Any]:
    """Search the current fenced V2 projection without legacy/alias fallback."""
    allowed_ids = sorted({str(item).strip() for item in allowed_v2_document_ids if str(item).strip()})
    empty = {
        "status": "unavailable",
        "generation": 0,
        "masterScores": {},
        "chunkScores": {},
        "chunkDocumentIds": {},
        "reason": None,
    }
    if not allowed_ids or not prompt.strip():
        return {**empty, "status": "empty_scope", "reason": "no_authorized_candidates"}
    target = _confirmed_projection_read_target(db, client_id=client_id)
    if target is None:
        return {**empty, "reason": "no_confirmed_current_projection"}
    scope, _dataset, status = target
    if str(status["status"]) == PROJECTION_READY_EMPTY:
        return {
            **empty,
            "status": PROJECTION_READY_EMPTY,
            "generation": int(status["activeGeneration"]),
        }
    settings = get_retrieval_model_settings(db)
    provider = build_embedding_provider(settings, ai_service=ai_service)
    vectors, meta = provider.embed_texts([prompt])
    if len(vectors) != 1 or len(vectors[0]) != int(meta.dimension):
        return {**empty, "reason": "query_embedding_invalid"}
    if (
        str(meta.signature) != str(status["actualSignature"])
        or int(meta.dimension) != int(status["dimension"])
    ):
        return {**empty, "reason": "query_embedding_signature_mismatch"}
    query_filter = _projection_query_filter(
        scope,
        generation=int(status["activeGeneration"]),
        allowed_v2_document_ids=allowed_ids,
    )
    if query_filter is None:
        return {**empty, "reason": "qdrant_filter_models_unavailable"}
    client = qdrant_client_for(data_dir)
    if client is None:
        return {**empty, "reason": "qdrant_unavailable"}
    collection_names = {str(item.name) for item in client.get_collections().collections}
    master_collection = str(status["activeMasterCollection"])
    chunk_collection = str(status["activeChunkCollection"])
    if master_collection not in collection_names or chunk_collection not in collection_names:
        return {**empty, "reason": "confirmed_collection_missing"}
    master_results = _query_projection_collection(
        client,
        collection_name=master_collection,
        vector=vectors[0],
        query_filter=query_filter,
        limit=min(max(1, limit), len(allowed_ids)),
    )
    chunk_results = _query_projection_collection(
        client,
        collection_name=chunk_collection,
        vector=vectors[0],
        query_filter=query_filter,
        limit=max(limit, 24),
    )
    allowed_set = set(allowed_ids)
    master_scores: dict[str, float] = {}
    chunk_scores: dict[str, float] = {}
    chunk_document_ids: dict[str, str] = {}
    for item in master_results:
        payload = getattr(item, "payload", {}) or {}
        v2_document_id = str(payload.get("v2_document_id") or "")
        if (
            v2_document_id in allowed_set
            and str(payload.get("organization_id") or "") == scope.organization_id
            and str(payload.get("sandbox_id") or "") == scope.sandbox_id
            and str(payload.get("client_id") or "") == scope.client_id
            and int(payload.get("generation") or 0) == int(status["activeGeneration"])
        ):
            master_scores[v2_document_id] = float(getattr(item, "score", 0.0))
    for item in chunk_results:
        payload = getattr(item, "payload", {}) or {}
        v2_document_id = str(payload.get("v2_document_id") or "")
        chunk_id = str(payload.get("v2_chunk_id") or "")
        if (
            chunk_id
            and v2_document_id in allowed_set
            and str(payload.get("organization_id") or "") == scope.organization_id
            and str(payload.get("sandbox_id") or "") == scope.sandbox_id
            and str(payload.get("client_id") or "") == scope.client_id
            and int(payload.get("generation") or 0) == int(status["activeGeneration"])
        ):
            chunk_scores[chunk_id] = float(getattr(item, "score", 0.0))
            chunk_document_ids[chunk_id] = v2_document_id
    return {
        "status": str(status["status"]),
        "generation": int(status["activeGeneration"]),
        "masterScores": master_scores,
        "chunkScores": chunk_scores,
        "chunkDocumentIds": chunk_document_ids,
        "reason": None,
    }


def dump_projection_job(job: dict[str, Any]) -> str:
    """Small deterministic diagnostic for evidence reports and tests."""
    keys = ("id", "organization_id", "sandbox_id", "client_id", "generation", "status", "attempt_count")
    return json.dumps({key: job.get(key) for key in keys}, ensure_ascii=False, sort_keys=True)
