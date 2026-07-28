"""[B] 2026-05-27 V2.3 Step 3 · 本地 → 云端 team_documents 同步执行器

设计:
  · 手动触发模式 (不开后台 thread, 减少未知风险)
  · 从 source_registry 扫待同步项 (跨 outbox 路径, 直接基于真权威来源表)
  · batch 50 个/批 POST 到 cloud_backend
  · 已同步: 标 status='synced'
  · 失败 5 次: 标 status='failed' (人工介入)
  · retry-with-backoff: 单次失败立刻 retry, 不挂 worker

入口:
  · run_team_sync_once(db, cloud_request_fn) → 同步一批
  · enqueue_all_unsynced(db) → 把所有 source_registry 待同步项标 'pending'
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from typing import Any, Callable

from app.services.runtime_schema_contracts import (
    TEAM_SYNC_SCHEMA,
    require_runtime_schema_contract,
)

logger = logging.getLogger(__name__)


SYNC_STATE_SETTING_PREFIX = "team_sync:state:"
DEFAULT_BATCH_SIZE = 50
MAX_ATTEMPTS = 5


def _require_sync_scope(
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
) -> tuple[str, str, str]:
    normalized = (
        str(organization_id or "").strip(),
        str(sandbox_id or "").strip(),
        str(cloud_instance_id or "").strip(),
    )
    missing = [
        name
        for name, value in zip(
            ("organization_id", "sandbox_id", "cloud_instance_id"),
            normalized,
            strict=True,
        )
        if not value
    ]
    if missing:
        raise ValueError(f"{', '.join(missing)} is required for team sync")
    return normalized


def _ensure_scope_column(db: Any, table: str, column: str) -> None:
    try:
        rows = db.fetchall(f"PRAGMA table_info({table})")
        names: set[str] = set()
        for row in rows:
            if isinstance(row, dict):
                if "name" not in row:
                    return
                names.add(str(row["name"]))
            elif hasattr(row, "keys"):
                if "name" not in row.keys():
                    return
                names.add(str(row["name"]))
            else:
                names.add(str(row[1]))
        if rows and column not in names:
            db.execute(
                f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
            )
    except Exception:
        # The table may not exist yet in isolated migration probes.
        return


def _table_columns(db: Any, table: str) -> set[str]:
    try:
        rows = db.fetchall(f"PRAGMA table_info({table})")
    except Exception:
        return set()
    names: set[str] = set()
    for row in rows:
        if isinstance(row, dict):
            value = row.get("name")
        elif hasattr(row, "keys") and "name" in row.keys():
            value = row["name"]
        else:
            try:
                value = row[1]
            except (IndexError, KeyError, TypeError):
                value = None
        if value:
            names.add(str(value))
    return names


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    if hasattr(row, "keys") and key in row.keys():
        return row[key]
    return default


def _membership_hash(source_ids: list[str]) -> str:
    canonical = json.dumps(
        sorted(source_ids), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _table_exists(db: Any, table: str) -> bool:
    try:
        return db.fetchone(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ) is not None
    except Exception:
        return False


def _canonical_document_key(db: Any, row: Any) -> tuple[str, str]:
    """Resolve heterogeneous references onto one stable local document key."""
    source_id = str(_row_value(row, "source_id", "") or "").strip()
    raw_reference = str(_row_value(row, "raw_reference", "") or "").strip()
    source_channel = str(_row_value(row, "source_channel", "") or "").strip()
    if source_channel in {"workspace_chat", "mobile_ai_chat"} and raw_reference:
        return f"message:{raw_reference}", "message"
    if raw_reference and _table_exists(db, "v2_documents"):
        direct = db.fetchone(
            "SELECT id FROM v2_documents WHERE id=? OR document_id=? LIMIT 1",
            (raw_reference, raw_reference),
        )
        if direct is not None:
            return str(direct["id"]), "v2_or_legacy_document"
    if (
        raw_reference
        and _table_exists(db, "v2_chunks")
        and _table_exists(db, "v2_documents")
    ):
        chunk = db.fetchone(
            """
            SELECT vd.id
              FROM v2_chunks vc
              JOIN v2_documents vd ON vd.id=vc.v2_document_id
             WHERE vc.id=? LIMIT 1
            """,
            (raw_reference,),
        )
        if chunk is not None:
            return str(chunk["id"]), "v2_chunk"
    if all(
        _table_exists(db, table)
        for table in ("document_chunks", "knowledge_documents", "v2_documents")
    ) and raw_reference:
        legacy_chunk = db.fetchone(
            """
            SELECT vd.id
              FROM document_chunks dc
              JOIN knowledge_documents kd ON kd.id=dc.knowledge_document_id
              JOIN v2_documents vd ON vd.document_id=kd.document_id
             WHERE dc.id=? LIMIT 1
            """,
            (raw_reference,),
        )
        if legacy_chunk is not None:
            return str(legacy_chunk["id"]), "legacy_chunk"
    return f"source:{source_id}", "source"


def ensure_team_sync_schema(db: Any) -> None:
    """加 team_sync_state 表 — 跟踪每个 source_id 是否已同步到云端."""
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS team_sync_state (
            source_id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL DEFAULT '',
            cloud_instance_id TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            cloud_team_doc_id TEXT,
            enqueued_lifecycle_version INTEGER NOT NULL DEFAULT 1,
            synced_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    for table in ("source_registry", "team_sync_state"):
        _ensure_scope_column(db, table, "sandbox_id")
        _ensure_scope_column(db, table, "cloud_instance_id")
    if "enqueued_lifecycle_version" not in _table_columns(db, "team_sync_state"):
        try:
            db.execute(
                "ALTER TABLE team_sync_state ADD COLUMN "
                "enqueued_lifecycle_version INTEGER NOT NULL DEFAULT 1"
            )
        except Exception:
            pass
    try:
        # Backfill only through the authoritative client ownership edge. Same-org
        # rows without a client owner stay unscoped and therefore cannot sync.
        db.execute(
            """
            UPDATE source_registry
               SET sandbox_id = COALESCE((
                       SELECT c.sandbox_id FROM clients c
                        WHERE c.id = source_registry.client_id
                   ), '')
             WHERE COALESCE(sandbox_id, '') = ''
               AND EXISTS (
                   SELECT 1 FROM clients c
                    WHERE c.id = source_registry.client_id
                      AND COALESCE(c.sandbox_id, '') != ''
               )
            """
        )
        db.execute(
            """
            UPDATE source_registry
               SET cloud_instance_id = COALESCE((
                       SELECT s.cloud_instance_id FROM sandboxes s
                        WHERE s.id = source_registry.sandbox_id
                   ), '')
             WHERE COALESCE(cloud_instance_id, '') = ''
               AND COALESCE(sandbox_id, '') != ''
            """
        )
        db.execute(
            """
            UPDATE team_sync_state
               SET sandbox_id = COALESCE((
                       SELECT sr.sandbox_id FROM source_registry sr
                        WHERE sr.source_id = team_sync_state.source_id
                   ), ''),
                   cloud_instance_id = COALESCE((
                       SELECT sr.cloud_instance_id FROM source_registry sr
                        WHERE sr.source_id = team_sync_state.source_id
                   ), '')
             WHERE COALESCE(sandbox_id, '') = ''
                OR COALESCE(cloud_instance_id, '') = ''
            """
        )
    except Exception:
        pass
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_team_sync_state_status ON team_sync_state(status, attempts)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_team_sync_state_client ON team_sync_state(client_id)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_team_sync_state_org_status "
        "ON team_sync_state(organization_id, status, attempts)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_team_sync_state_cloud_scope_status "
        "ON team_sync_state(sandbox_id, cloud_instance_id, organization_id, status, attempts)"
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS team_source_document_lineage (
            source_id TEXT PRIMARY KEY,
            organization_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            cloud_instance_id TEXT NOT NULL,
            document_key TEXT NOT NULL,
            reference_kind TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS team_document_membership (
            organization_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            cloud_instance_id TEXT NOT NULL,
            document_key TEXT NOT NULL,
            membership_revision INTEGER NOT NULL,
            membership_hash TEXT NOT NULL,
            membership_count INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(organization_id, sandbox_id, cloud_instance_id, document_key)
        )
        """
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_team_source_document_lineage_scope "
        "ON team_source_document_lineage(organization_id, sandbox_id, cloud_instance_id, document_key)"
    )
    require_runtime_schema_contract(db, TEAM_SYNC_SCHEMA)


def require_team_sync_schema(db: Any) -> None:
    """Verify the initialized synchronization schema without performing DDL."""

    require_runtime_schema_contract(db, TEAM_SYNC_SCHEMA)


def _refresh_lineage_rows(
    db: Any,
    *,
    rows: list[Any],
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
) -> None:
    """Refresh lineage and membership for a bounded set of source rows."""
    scope = _require_sync_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    now = _now_iso()
    affected_document_keys: set[str] = set()
    for row in rows:
        document_key, reference_kind = _canonical_document_key(db, row)
        affected_document_keys.add(document_key)
        db.execute(
            """
            INSERT INTO team_source_document_lineage(
                source_id, organization_id, sandbox_id, cloud_instance_id,
                document_key, reference_kind, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                organization_id=excluded.organization_id,
                sandbox_id=excluded.sandbox_id,
                cloud_instance_id=excluded.cloud_instance_id,
                document_key=excluded.document_key,
                reference_kind=excluded.reference_kind,
                updated_at=excluded.updated_at
            """,
            (
                str(row["source_id"]),
                *scope,
                document_key,
                reference_kind,
                now,
            ),
        )

    for document_key in sorted(affected_document_keys):
        groups = db.fetchall(
            """
            SELECT source_id
              FROM team_source_document_lineage
             WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
               AND document_key=?
             ORDER BY source_id
            """,
            (*scope, document_key),
        )
        member_ids = [
            str(row["source_id"])
            for row in groups
            if str(_row_value(row, "source_id", "") or "").strip()
        ]
        if not member_ids:
            continue
        digest = _membership_hash(member_ids)
        prior = db.fetchone(
            """
            SELECT membership_revision, membership_hash
              FROM team_document_membership
             WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
               AND document_key=?
            """,
            (*scope, document_key),
        )
        revision = 1
        if prior is not None:
            revision = int(prior["membership_revision"])
            if str(prior["membership_hash"]) != digest:
                revision += 1
        db.execute(
            """
            INSERT INTO team_document_membership(
                organization_id, sandbox_id, cloud_instance_id, document_key,
                membership_revision, membership_hash, membership_count, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(organization_id, sandbox_id, cloud_instance_id, document_key)
            DO UPDATE SET membership_revision=excluded.membership_revision,
                          membership_hash=excluded.membership_hash,
                          membership_count=excluded.membership_count,
                          updated_at=excluded.updated_at
            """,
            (*scope, document_key, revision, digest, len(member_ids), now),
        )


def refresh_selected_source_document_lineage(
    db: Any,
    *,
    source_ids: list[str],
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
) -> None:
    """Hydrate only the sources selected for the current sync batch."""
    normalized_source_ids = sorted(
        {
            str(source_id or "").strip()
            for source_id in source_ids
            if str(source_id or "").strip()
        }
    )
    if not normalized_source_ids:
        return
    scope = _require_sync_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    placeholders = ",".join("?" for _ in normalized_source_ids)
    rows = db.fetchall(
        f"""
        SELECT source_id, source_channel, raw_reference
          FROM source_registry
         WHERE source_id IN ({placeholders})
           AND org_id=? AND sandbox_id=? AND cloud_instance_id=?
         ORDER BY source_id
        """,
        (*normalized_source_ids, *scope),
    )
    _refresh_lineage_rows(
        db,
        rows=rows,
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )


def refresh_source_document_lineage(
    db: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
) -> None:
    """Refresh canonical membership while preserving its monotonic revision."""
    scope = _require_sync_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    require_team_sync_schema(db)
    rows = db.fetchall(
        """
        SELECT source_id, source_channel, raw_reference
          FROM source_registry
         WHERE org_id=? AND sandbox_id=? AND cloud_instance_id=?
         ORDER BY source_id
        """,
        scope,
    )
    now = _now_iso()
    db.execute(
        """
        DELETE FROM team_source_document_lineage
         WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
           AND NOT EXISTS (
               SELECT 1
                 FROM source_registry sr
                WHERE sr.source_id=team_source_document_lineage.source_id
                  AND sr.org_id=? AND sr.sandbox_id=? AND sr.cloud_instance_id=?
           )
        """,
        (*scope, *scope),
    )
    _refresh_lineage_rows(
        db,
        rows=rows,
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )


def stage_source_lifecycle_sync_in_transaction(
    conn: Any,
    *,
    source_ids: list[str] | tuple[str, ...],
) -> int:
    """Durably re-open the outbox in the same transaction as lifecycle writes."""
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_sync_state'"
    ).fetchone()
    normalized = sorted({str(value or "").strip() for value in source_ids if str(value or "").strip()})
    if not normalized:
        return 0
    placeholders = ",".join("?" for _ in normalized)
    rows = conn.execute(
        f"""
        SELECT source_id, client_id, org_id, sandbox_id, cloud_instance_id,
               content_hash, lifecycle_version
          FROM source_registry
         WHERE source_id IN ({placeholders})
        """,
        tuple(normalized),
    ).fetchall()
    remote_rows = [
        row
        for row in rows
        if str(row["org_id"] or "").strip()
        and str(row["sandbox_id"] or "").strip()
        and str(row["cloud_instance_id"] or "").strip()
    ]
    if remote_rows and table is None:
        raise RuntimeError("team sync outbox schema is required for remote lifecycle writes")
    if table is None:
        return 0
    now = _now_iso()
    for row in remote_rows:
        conn.execute(
            """
            INSERT INTO team_sync_state(
                source_id, client_id, organization_id, sandbox_id, cloud_instance_id,
                content_hash, status, attempts, last_error,
                enqueued_lifecycle_version, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, 'pending', 0, '', ?, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                client_id=excluded.client_id,
                organization_id=excluded.organization_id,
                sandbox_id=excluded.sandbox_id,
                cloud_instance_id=excluded.cloud_instance_id,
                content_hash=excluded.content_hash,
                status='pending', attempts=0, last_error='', synced_at=NULL,
                enqueued_lifecycle_version=excluded.enqueued_lifecycle_version,
                updated_at=excluded.updated_at
            """,
            (
                str(row["source_id"]),
                str(row["client_id"] or ""),
                str(row["org_id"]),
                str(row["sandbox_id"]),
                str(row["cloud_instance_id"]),
                str(row["content_hash"] or ""),
                int(row["lifecycle_version"]),
                now,
                now,
            ),
        )
    return len(remote_rows)


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def enqueue_all_unsynced(
    db: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
) -> dict[str, int]:
    """把指定云工作空间尚未入队的 source_registry 项标为 ``pending``."""
    normalized_org_id, normalized_sandbox_id, normalized_cloud_instance_id = _require_sync_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    require_team_sync_schema(db)
    lifecycle_expression = (
        "sr.lifecycle_version"
        if "lifecycle_version" in _table_columns(db, "source_registry")
        else "1"
    )
    rows = db.fetchall(
        f"""
        SELECT sr.source_id, sr.client_id, sr.org_id AS organization_id,
               sr.sandbox_id, sr.cloud_instance_id, sr.content_hash,
               {lifecycle_expression} AS lifecycle_version
        FROM source_registry sr
        LEFT JOIN team_sync_state tss
          ON tss.source_id = sr.source_id
         AND tss.sandbox_id = ?
         AND tss.cloud_instance_id = ?
         AND tss.organization_id = ?
        WHERE tss.source_id IS NULL
          AND sr.org_id IS NOT NULL AND sr.org_id != ''
          AND sr.status = 'active'
          AND sr.org_id = ?
          AND sr.sandbox_id = ?
          AND sr.cloud_instance_id = ?
        """,
        (
            normalized_sandbox_id,
            normalized_cloud_instance_id,
            normalized_org_id,
            normalized_org_id,
            normalized_sandbox_id,
            normalized_cloud_instance_id,
        ),
    )
    refresh_source_document_lineage(
        db,
        organization_id=normalized_org_id,
        sandbox_id=normalized_sandbox_id,
        cloud_instance_id=normalized_cloud_instance_id,
    )
    now = _now_iso()
    inserted = 0
    for row in rows:
        try:
            db.execute(
                """
                INSERT INTO team_sync_state(
                    source_id, client_id, organization_id, sandbox_id, cloud_instance_id, content_hash,
                    status, attempts, last_error, enqueued_lifecycle_version, created_at, updated_at
                )
                VALUES(?, ?, ?, ?, ?, ?, 'pending', 0, '', ?, ?, ?)
                """,
                (
                    row["source_id"],
                    row["client_id"],
                    row["organization_id"],
                    row["sandbox_id"],
                    row["cloud_instance_id"],
                    row["content_hash"],
                    int(_row_value(row, "lifecycle_version", 1) or 1),
                    now,
                    now,
                ),
            )
            inserted += 1
        except Exception as exc:
            logger.warning("enqueue_all_unsynced row %s failed: %s", row["source_id"], exc)
    return {"inserted": inserted, "total_scanned": len(rows)}


def retry_failed_syncs(
    db: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
) -> dict[str, int]:
    """Requeue failed or stale-generation items in one verified workspace scope.

    A server-side authorization or connectivity failure can exhaust the
    automatic retry budget before an administrator repairs the configuration.
    A historical activation bug could also leave an apparently ``synced`` row
    bound to the pre-activation generation.  Requeueing must therefore be
    explicit, scope-bound, and rebound to the source's current lifecycle
    version so a stale payload is never replayed after activate/revoke/restore.
    """

    normalized_org_id, normalized_sandbox_id, normalized_cloud_instance_id = _require_sync_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    require_team_sync_schema(db)
    lifecycle_expression = (
        "sr.lifecycle_version"
        if "lifecycle_version" in _table_columns(db, "source_registry")
        else "1"
    )
    rows = db.fetchall(
        f"""
        SELECT tss.source_id, {lifecycle_expression} AS lifecycle_version
          FROM team_sync_state tss
          JOIN source_registry sr
            ON sr.source_id=tss.source_id
           AND sr.org_id=tss.organization_id
           AND sr.sandbox_id=tss.sandbox_id
           AND sr.cloud_instance_id=tss.cloud_instance_id
         WHERE (tss.status='failed'
                OR tss.enqueued_lifecycle_version != {lifecycle_expression})
           AND tss.organization_id=?
           AND tss.sandbox_id=?
           AND tss.cloud_instance_id=?
        """,
        (
            normalized_org_id,
            normalized_sandbox_id,
            normalized_cloud_instance_id,
        ),
    )
    now = _now_iso()
    retried = 0
    for row in rows:
        db.execute(
            """
            UPDATE team_sync_state
               SET status='pending', attempts=0, last_error='',
                   enqueued_lifecycle_version=?, updated_at=?
             WHERE source_id=?
               AND (status='failed' OR enqueued_lifecycle_version != ?)
               AND organization_id=? AND sandbox_id=? AND cloud_instance_id=?
            """,
            (
                int(row["lifecycle_version"] or 1),
                now,
                str(row["source_id"]),
                int(row["lifecycle_version"] or 1),
                normalized_org_id,
                normalized_sandbox_id,
                normalized_cloud_instance_id,
            ),
        )
        retried += 1
    return {"retried": retried}


def _build_sync_payload(
    db: Any,
    source_id: str,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
    expected_lifecycle_version: int | None = None,
) -> dict[str, Any] | None:
    """构造 1 个 source_registry 项的同步 payload."""
    normalized_org_id, normalized_sandbox_id, normalized_cloud_instance_id = _require_sync_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    lifecycle_expression = (
        "sr.lifecycle_version"
        if "lifecycle_version" in _table_columns(db, "source_registry")
        else "1"
    )
    row = db.fetchone(
        f"""
        SELECT sr.source_id, sr.source_type, sr.source_channel, sr.source_owner,
               sr.client_id, sr.user_id, sr.org_id, sr.source_time, sr.capture_time,
               sr.visibility_scope, sr.content_hash, sr.version_id, sr.source_role,
               sr.initial_confidence, sr.raw_reference, sr.status,
               {lifecycle_expression} AS lifecycle_version,
               tsl.document_key, vd.id AS v2_document_id,
               vd.document_id, vd.file_name, vd.kind,
               vd.content_hash AS file_content_hash, vd.preview_text, vd.markdown_content,
               vd.section_count, vd.chunk_count, vd.parse_status,
               vd.organization_id AS vd_org_id, vd.owner_user_id, vd.department_id,
               vd.department_ids_json, vd.visibility_scope AS vd_visibility_scope,
               vd.content_domain, vd.lifecycle_status, vd.imported_at, vd.updated_at
        FROM source_registry sr
        JOIN team_source_document_lineage tsl
          ON tsl.source_id = sr.source_id
         AND tsl.organization_id = sr.org_id
         AND tsl.sandbox_id = sr.sandbox_id
         AND tsl.cloud_instance_id = sr.cloud_instance_id
        LEFT JOIN v2_documents vd
          ON vd.id = tsl.document_key
         AND vd.organization_id = sr.org_id
        WHERE sr.source_id = ? AND sr.org_id = ?
          AND sr.sandbox_id = ? AND sr.cloud_instance_id = ?
        """,
        (
            source_id,
            normalized_org_id,
            normalized_sandbox_id,
            normalized_cloud_instance_id,
        ),
    )
    if not row:
        return None
    document_key = str(row["document_key"])
    source_rows = db.fetchall(
        f"""
        SELECT sr.source_id, sr.status,
               {lifecycle_expression} AS lifecycle_version
          FROM source_registry sr
          JOIN team_source_document_lineage tsl ON tsl.source_id=sr.source_id
         WHERE tsl.document_key=? AND sr.org_id=?
           AND sr.sandbox_id=? AND sr.cloud_instance_id=?
         ORDER BY sr.source_id
        """,
        (
            document_key,
            normalized_org_id,
            normalized_sandbox_id,
            normalized_cloud_instance_id,
        ),
    )
    membership = db.fetchone(
        """
        SELECT membership_revision, membership_hash, membership_count
          FROM team_document_membership
         WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
           AND document_key=?
        """,
        (
            normalized_org_id,
            normalized_sandbox_id,
            normalized_cloud_instance_id,
            document_key,
        ),
    )
    if membership is None or not source_rows:
        return None
    source_states = [
        {
            "sourceId": str(source_row["source_id"]),
            "status": str(source_row["status"]),
            "lifecycleVersion": int(source_row["lifecycle_version"] or 1),
        }
        for source_row in source_rows
    ]
    current_version = int(row["lifecycle_version"] or 1)
    current_status = str(row["status"] or "")
    closure_reason = ""
    if current_status != "active":
        closure_reason = "queued_source_no_longer_active"
    elif (
        expected_lifecycle_version is not None
        and current_version != int(expected_lifecycle_version)
    ):
        closure_reason = "lifecycle_version_changed_after_enqueue"
    elif any(item["status"] != "active" for item in source_states):
        closure_reason = "related_document_source_inactive"

    payload = {
        "sourceId": row["source_id"],
        "sourceType": row["source_type"],
        "sourceChannel": row["source_channel"],
        "sourceOwner": row["source_owner"],
        "clientId": row["client_id"],
        "userId": row["user_id"],
        "orgId": row["org_id"],
        "sourceTime": row["source_time"],
        "captureTime": row["capture_time"],
        "visibilityScope": row["visibility_scope"],
        "contentHash": row["content_hash"],
        "versionId": row["version_id"],
        "sourceRole": row["source_role"],
        "initialConfidence": row["initial_confidence"],
        "documentKey": document_key,
        "status": current_status,
        "lifecycleVersion": current_version,
        "enqueuedLifecycleVersion": (
            int(expected_lifecycle_version)
            if expected_lifecycle_version is not None
            else current_version
        ),
        "sourceStates": source_states,
        "membershipRevision": int(membership["membership_revision"]),
        "membershipHash": str(membership["membership_hash"]),
        "membershipCount": int(membership["membership_count"]),
        "projectionAction": "close" if closure_reason else "upsert",
        "closureReason": closure_reason or None,
        # v2_documents 真内容字段
        "v2Document": {
            "id": row["v2_document_id"],
            "documentId": row["document_id"],
            "fileName": row["file_name"],
            "kind": row["kind"],
            "fileContentHash": row["file_content_hash"],
            "previewText": (row["preview_text"] or "")[:2000],  # 预览限 2k
            "markdownContent": (row["markdown_content"] or "")[:50000],  # 内容限 50k
            "sectionCount": row["section_count"],
            "chunkCount": row["chunk_count"],
            "parseStatus": row["parse_status"],
            "orgId": row["vd_org_id"],
            "ownerUserId": row["owner_user_id"],
            "departmentId": row["department_id"],
            "departmentIdsJson": row["department_ids_json"],
            "visibilityScope": row["vd_visibility_scope"],
            "contentDomain": row["content_domain"],
            "lifecycleStatus": row["lifecycle_status"],
            "importedAt": row["imported_at"],
            "updatedAt": row["updated_at"],
        } if row["v2_document_id"] and not closure_reason else None,
    }
    return payload


def run_team_sync_once(
    db: Any,
    cloud_request: Callable[..., Any],
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    dry_run: bool = False,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
) -> dict[str, Any]:
    """跑一次 team sync — 扫 pending 项, batch POST 到云端.

    Args:
      cloud_request: 调用云端 API 的 callable, 签名同 main.py 的 cloud_request
                     (method, path, json_body, timeout) → response dict
      dry_run: True 时只构造 payload, 不真 POST
    """
    normalized_org_id, normalized_sandbox_id, normalized_cloud_instance_id = _require_sync_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    require_team_sync_schema(db)

    # 取一批 pending
    rows = db.fetchall(
        """
        SELECT source_id, enqueued_lifecycle_version FROM team_sync_state
        WHERE status = 'pending' AND attempts < ?
          AND organization_id = ?
          AND sandbox_id = ?
          AND cloud_instance_id = ?
        ORDER BY created_at ASC LIMIT ?
        """,
        (
            MAX_ATTEMPTS,
            normalized_org_id,
            normalized_sandbox_id,
            normalized_cloud_instance_id,
            batch_size,
        ),
    )
    if not rows:
        return {"status": "no_pending", "count": 0}

    selected_sources = [
        (
            str(r["source_id"]),
            int(_row_value(r, "enqueued_lifecycle_version", 1) or 1),
        )
        for r in rows
    ]
    selected_source_ids = [source_id for source_id, _version in selected_sources]
    refresh_selected_source_document_lineage(
        db,
        source_ids=selected_source_ids,
        organization_id=normalized_org_id,
        sandbox_id=normalized_sandbox_id,
        cloud_instance_id=normalized_cloud_instance_id,
    )
    source_ids: list[str] = []
    payloads: list[dict[str, Any]] = []
    invalid_source_ids: list[str] = []
    for sid, enqueued_lifecycle_version in selected_sources:
        p = _build_sync_payload(
            db,
            sid,
            organization_id=normalized_org_id,
            sandbox_id=normalized_sandbox_id,
            cloud_instance_id=normalized_cloud_instance_id,
            expected_lifecycle_version=enqueued_lifecycle_version,
        )
        if not isinstance(p, dict) or str(p.get("orgId") or "").strip() != normalized_org_id:
            invalid_source_ids.append(sid)
            continue
        source_ids.append(sid)
        payloads.append(p)

    if invalid_source_ids:
        now = _now_iso()
        for sid in invalid_source_ids:
            db.execute(
                """
                UPDATE team_sync_state
                SET status = 'failed', attempts = ?, last_error = ?, updated_at = ?
                WHERE source_id = ? AND organization_id = ?
                  AND sandbox_id = ? AND cloud_instance_id = ?
                """,
                (
                    MAX_ATTEMPTS,
                    "invalid_team_sync_payload",
                    now,
                    sid,
                    normalized_org_id,
                    normalized_sandbox_id,
                    normalized_cloud_instance_id,
                ),
            )

    if not payloads:
        return {
            "status": "no_valid_payloads",
            "count": 0,
            "invalid": len(invalid_source_ids),
        }

    if dry_run:
        return {
            "status": "dry_run",
            "count": len(payloads),
            "sample": payloads[0] if payloads else None,
            "invalid": len(invalid_source_ids),
        }

    # POST 到云端
    try:
        response = cloud_request(
            "POST",
            "/api/v1/data-center/items/batch",
            json_body={
                "scope": {
                    "organizationId": normalized_org_id,
                    "sandboxId": normalized_sandbox_id,
                    "cloudInstanceId": normalized_cloud_instance_id,
                },
                "items": payloads,
            },
            timeout=30.0,
        )
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        if status_code == 404:
            now = _now_iso()
            message = "当前组织云暂不支持 data-center batch 同步接口，已停止本批队列自动重试。"
            db.execute(
                """
                UPDATE team_sync_state
                   SET last_error=?, updated_at=?, status='cloud_unsupported'
                 WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
                   AND status='pending'
                """,
                (
                    message,
                    now,
                    normalized_org_id,
                    normalized_sandbox_id,
                    normalized_cloud_instance_id,
                ),
            )
            logger.info(
                "run_team_sync_once cloud batch endpoint unsupported (404); "
                "paused pending scope after %d sampled item(s)",
                len(source_ids),
            )
            return {
                "status": "cloud_unsupported",
                "error": message,
                "count": len(source_ids),
            }
        logger.warning("run_team_sync_once cloud POST failed: %s", exc)
        # 把这一批失败计入
        now = _now_iso()
        for sid in source_ids:
            db.execute(
                """
                UPDATE team_sync_state
                SET attempts = attempts + 1, last_error = ?, updated_at = ?,
                    status = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE 'pending' END
                WHERE source_id = ? AND organization_id = ?
                  AND sandbox_id = ? AND cloud_instance_id = ?
                """,
                (
                    str(exc)[:500],
                    now,
                    MAX_ATTEMPTS,
                    sid,
                    normalized_org_id,
                    normalized_sandbox_id,
                    normalized_cloud_instance_id,
                ),
            )
        return {"status": "batch_failed", "error": str(exc), "count": len(source_ids)}

    # 解析云端返回
    if not isinstance(response, dict):
        return {"status": "invalid_response", "count": 0}

    accepted = response.get("accepted") or []
    rejected = response.get("rejected") or []
    duplicates = response.get("duplicates") or []  # 云端按 (org_id, content_hash) 判定已存在

    now = _now_iso()
    accepted_set = {item["sourceId"] for item in accepted if isinstance(item, dict)}
    duplicates_set = {item["sourceId"] for item in duplicates if isinstance(item, dict)}
    rejected_set = {item["sourceId"] for item in rejected if isinstance(item, dict)}
    payload_by_source = {
        str(item.get("sourceId") or ""): item
        for item in payloads
        if isinstance(item, dict) and str(item.get("sourceId") or "")
    }
    stale_generation_sources = {
        source_id
        for source_id, item in payload_by_source.items()
        if item.get("projectionAction") == "close"
        and item.get("closureReason") == "lifecycle_version_changed_after_enqueue"
    }

    # 写回 cloud_team_doc_id (server 给的 id)
    accepted_map = {
        item["sourceId"]: item.get("teamDocId")
        for item in accepted if isinstance(item, dict)
    }
    duplicates_map = {
        item["sourceId"]: item.get("teamDocId")
        for item in duplicates if isinstance(item, dict)
    }

    for sid in source_ids:
        if sid in accepted_set:
            if sid in stale_generation_sources:
                current_version = int(payload_by_source[sid]["lifecycleVersion"])
                db.execute(
                    """
                    UPDATE team_sync_state
                    SET status='pending', attempts=0, cloud_team_doc_id=?,
                        synced_at=NULL,
                        enqueued_lifecycle_version=?,
                        last_error='stale_generation_republish_pending',
                        updated_at=?
                    WHERE source_id=? AND organization_id=?
                      AND sandbox_id=? AND cloud_instance_id=?
                    """,
                    (
                        accepted_map.get(sid, ""),
                        current_version,
                        now,
                        sid,
                        normalized_org_id,
                        normalized_sandbox_id,
                        normalized_cloud_instance_id,
                    ),
                )
                continue
            db.execute(
                """
                UPDATE team_sync_state
                SET status = 'synced', cloud_team_doc_id = ?, synced_at = ?,
                    last_error = '', updated_at = ?
                WHERE source_id = ? AND organization_id = ?
                  AND sandbox_id = ? AND cloud_instance_id = ?
                """,
                (
                    accepted_map.get(sid, ""),
                    now,
                    now,
                    sid,
                    normalized_org_id,
                    normalized_sandbox_id,
                    normalized_cloud_instance_id,
                ),
            )
        elif sid in duplicates_set:
            if sid in stale_generation_sources:
                current_version = int(payload_by_source[sid]["lifecycleVersion"])
                db.execute(
                    """
                    UPDATE team_sync_state
                    SET status='pending', attempts=0, cloud_team_doc_id=?,
                        synced_at=NULL,
                        enqueued_lifecycle_version=?,
                        last_error='stale_generation_republish_pending',
                        updated_at=?
                    WHERE source_id=? AND organization_id=?
                      AND sandbox_id=? AND cloud_instance_id=?
                    """,
                    (
                        duplicates_map.get(sid, ""),
                        current_version,
                        now,
                        sid,
                        normalized_org_id,
                        normalized_sandbox_id,
                        normalized_cloud_instance_id,
                    ),
                )
                continue
            db.execute(
                """
                UPDATE team_sync_state
                SET status = 'synced', cloud_team_doc_id = ?, synced_at = ?,
                    last_error = 'cloud_dedup_reused', updated_at = ?
                WHERE source_id = ? AND organization_id = ?
                  AND sandbox_id = ? AND cloud_instance_id = ?
                """,
                (
                    duplicates_map.get(sid, ""),
                    now,
                    now,
                    sid,
                    normalized_org_id,
                    normalized_sandbox_id,
                    normalized_cloud_instance_id,
                ),
            )
        elif sid in rejected_set:
            error_msg = next(
                (item.get("reason", "rejected") for item in rejected
                 if isinstance(item, dict) and item.get("sourceId") == sid),
                "rejected",
            )
            db.execute(
                """
                UPDATE team_sync_state
                SET attempts = attempts + 1, last_error = ?, updated_at = ?,
                    status = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE 'pending' END
                WHERE source_id = ? AND organization_id = ?
                  AND sandbox_id = ? AND cloud_instance_id = ?
                """,
                (
                    str(error_msg)[:500],
                    now,
                    MAX_ATTEMPTS,
                    sid,
                    normalized_org_id,
                    normalized_sandbox_id,
                    normalized_cloud_instance_id,
                ),
            )

    return {
        "status": "ok",
        "count": len(source_ids),
        "accepted": len(accepted_set),
        "duplicates": len(duplicates_set),
        "rejected": len(rejected_set),
        "requeued": len(
            stale_generation_sources & (accepted_set | duplicates_set)
        ),
    }


def get_sync_stats(
    db: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
) -> dict[str, int]:
    """统计指定云工作空间的 team sync 状态."""
    normalized_org_id, normalized_sandbox_id, normalized_cloud_instance_id = _require_sync_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    require_team_sync_schema(db)
    rows = db.fetchall(
        "SELECT status, COUNT(*) AS n FROM team_sync_state "
        "WHERE organization_id = ? AND sandbox_id = ? AND cloud_instance_id = ? "
        "GROUP BY status",
        (normalized_org_id, normalized_sandbox_id, normalized_cloud_instance_id),
    )
    stats = {row["status"]: int(row["n"]) for row in rows}
    return {
        "pending": stats.get("pending", 0),
        "synced": stats.get("synced", 0),
        "failed": stats.get("failed", 0),
        "total": sum(stats.values()),
    }
