"""Durable post-activation publication intents for imported documents.

The outbox row is created in the same transaction that commits the import.
Workers may only publish a branch while the exact activation attempt and
source lifecycle generation frozen here remain authoritative.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from uuid import uuid4


DOCUMENT_ACTIVATION_BRANCHES = (
    "workspace_files_publish",
    "fact_publish_and_contradiction",
    "local_inference_route",
    "search_master_index",
    "event_line_link",
    "strategic_refresh_signal",
    "judgment_reevaluation",
    "client_profile_review",
    "glossary_extract",
    "narrative_invalidate",
    "unified_broadcast",
)

# Per-document activation is deliberately limited to deterministic local work.
# Corpus-wide AI/glossary and broadcast work belongs to a separate import-batch
# pipeline, otherwise every document holds the database transaction across a
# network call and multiplies one corpus refresh N times.
DOCUMENT_ACTIVATION_BATCH_BRANCHES = (
    "glossary_extract",
    "unified_broadcast",
)
DOCUMENT_ACTIVATION_LOCAL_BRANCHES = tuple(
    branch
    for branch in DOCUMENT_ACTIVATION_BRANCHES
    if branch not in DOCUMENT_ACTIVATION_BATCH_BRANCHES
)


@dataclass(frozen=True)
class DocumentActivationOutboxClaim:
    outbox_id: str
    branch: str
    attempt_id: str
    activation_generation: int
    import_id: str
    organization_id: str
    sandbox_id: str
    client_id: str
    project_id: str
    document_id: str
    v2_document_id: str
    knowledge_document_id: str
    source_registry_id: str
    source_content_hash: str
    source_lifecycle_version: int
    lease_owner: str
    fencing_token: int
    payload: dict[str, Any]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_document_activation_outbox_schema(db: Any) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS document_activation_outbox (
            outbox_id TEXT PRIMARY KEY,
            root_event_id TEXT NOT NULL,
            branch TEXT NOT NULL,
            branch_order INTEGER NOT NULL,
            attempt_id TEXT NOT NULL,
            activation_generation INTEGER NOT NULL,
            import_id TEXT NOT NULL,
            organization_id TEXT NOT NULL DEFAULT '',
            sandbox_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            project_id TEXT NOT NULL DEFAULT '',
            document_id TEXT NOT NULL,
            v2_document_id TEXT NOT NULL,
            knowledge_document_id TEXT NOT NULL,
            source_registry_id TEXT NOT NULL,
            source_content_hash TEXT NOT NULL,
            source_lifecycle_version INTEGER NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}',
            state TEXT NOT NULL CHECK(state IN (
                'pending', 'leased', 'completed', 'retry', 'cancelled', 'dead_letter'
            )),
            lease_owner TEXT NOT NULL DEFAULT '',
            fencing_token INTEGER NOT NULL DEFAULT 0,
            lease_expires_at TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            cancelled_at TEXT,
            updated_at TEXT NOT NULL DEFAULT '',
            UNIQUE(attempt_id, activation_generation, branch),
            FOREIGN KEY(attempt_id) REFERENCES import_activation_attempts(attempt_id)
                ON DELETE CASCADE
        )
        """
    )
    columns = {str(row[1]) for row in db.fetchall("PRAGMA table_info(document_activation_outbox)")}
    if "branch_order" not in columns:
        db.execute(
            "ALTER TABLE document_activation_outbox ADD COLUMN branch_order INTEGER NOT NULL DEFAULT 0"
        )
    if "updated_at" not in columns:
        db.execute(
            "ALTER TABLE document_activation_outbox ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"
        )
    # Keep branch dependency order deterministic across additive upgrades.
    for order, branch in enumerate(DOCUMENT_ACTIVATION_BRANCHES):
        db.execute(
            "UPDATE document_activation_outbox SET branch_order=? WHERE branch=?",
            (order, branch),
        )
    # Rows created by older builds may still contain the corpus-wide branches.
    # They must never be resumed by the per-document worker: both branches now
    # belong to the import-batch derivation pipeline and used to perform slow
    # model/network work while an IMMEDIATE transaction was held.
    placeholders = ",".join("?" for _ in DOCUMENT_ACTIVATION_BATCH_BRANCHES)
    db.execute(
        f"""
        UPDATE document_activation_outbox
           SET state='cancelled', lease_owner='', lease_expires_at=NULL,
               next_attempt_at=NULL, cancelled_at=?,
               last_error='superseded_by_import_batch_derivation'
         WHERE branch IN ({placeholders})
           AND state IN ('pending','retry','leased')
        """,
        (_now(), *DOCUMENT_ACTIVATION_BATCH_BRANCHES),
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_document_activation_outbox_ready
        ON document_activation_outbox(state, next_attempt_at, created_at)
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_document_activation_outbox_source
        ON document_activation_outbox(source_registry_id, source_lifecycle_version, state)
        """
    )
    require_document_activation_outbox_schema(db)


def require_document_activation_outbox_schema(db: Any) -> None:
    """Read-only runtime gate for post-activation publication intents."""

    from .runtime_schema_contracts import (
        DOCUMENT_ACTIVATION_OUTBOX_SCHEMA,
        require_runtime_schema_contract,
    )

    require_runtime_schema_contract(db, DOCUMENT_ACTIVATION_OUTBOX_SCHEMA)


def register_document_activation_outbox_in_transaction(
    conn: Any,
    *,
    attempt: Any,
    organization_id: str,
    sandbox_id: str,
    project_id: str,
    source_lifecycle_version: int,
    payload: dict[str, Any],
    branches: Iterable[str] = DOCUMENT_ACTIVATION_LOCAL_BRANCHES,
) -> str:
    """Register every derivative branch before the activation transaction commits."""

    attempt_id = str(getattr(attempt, "attempt_id", "") or "").strip()
    generation = int(getattr(attempt, "generation", 0) or 0)
    if not attempt_id or generation <= 0:
        raise RuntimeError("document_activation_outbox_attempt_missing")
    if str(getattr(attempt, "state", "") or "") != "committing":
        raise RuntimeError("document_activation_outbox_attempt_not_committing")
    source_registry_id = str(getattr(attempt, "source_registry_id", "") or "").strip()
    source_content_hash = str(getattr(attempt, "source_content_hash", "") or "").strip()
    if not source_registry_id or not source_content_hash or source_lifecycle_version <= 0:
        raise RuntimeError("document_activation_outbox_source_receipt_missing")
    normalized_branches = tuple(dict.fromkeys(str(branch or "").strip() for branch in branches))
    if not normalized_branches or any(branch not in DOCUMENT_ACTIVATION_BRANCHES for branch in normalized_branches):
        raise RuntimeError("document_activation_outbox_branch_invalid")
    if any(branch in DOCUMENT_ACTIVATION_BATCH_BRANCHES for branch in normalized_branches):
        raise RuntimeError("document_activation_outbox_batch_branch_forbidden")
    if (
        str(organization_id or "").strip()
        != str(getattr(attempt, "organization_id", "") or "").strip()
        or str(sandbox_id or "").strip()
        != str(getattr(attempt, "sandbox_id", "") or "").strip()
        or not str(sandbox_id or "").strip()
    ):
        raise RuntimeError("document_activation_outbox_scope_mismatch")

    root_event_id = f"dae_{uuid4().hex[:20]}"
    timestamp = _now()
    frozen_payload = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    for branch in normalized_branches:
        branch_order = DOCUMENT_ACTIVATION_BRANCHES.index(branch)
        conn.execute(
            """
            INSERT INTO document_activation_outbox(
                outbox_id, root_event_id, branch, branch_order, attempt_id, activation_generation,
                import_id, organization_id, sandbox_id, client_id, project_id,
                document_id, v2_document_id, knowledge_document_id,
                source_registry_id, source_content_hash, source_lifecycle_version,
                payload_json, state, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                f"dao_{uuid4().hex[:20]}",
                root_event_id,
                branch,
                branch_order,
                attempt_id,
                generation,
                str(getattr(attempt, "import_id", "") or ""),
                str(organization_id or "").strip(),
                str(sandbox_id or "").strip(),
                str(getattr(attempt, "client_id", "") or ""),
                str(project_id or "").strip(),
                str(getattr(attempt, "document_id", "") or ""),
                str(getattr(attempt, "v2_document_id", "") or ""),
                str(getattr(attempt, "knowledge_document_id", "") or ""),
                source_registry_id,
                source_content_hash,
                int(source_lifecycle_version),
                frozen_payload,
                timestamp,
            ),
        )
    return root_event_id


def _row_to_claim(row: Any) -> DocumentActivationOutboxClaim:
    return DocumentActivationOutboxClaim(
        outbox_id=str(row["outbox_id"] or ""),
        branch=str(row["branch"] or ""),
        attempt_id=str(row["attempt_id"] or ""),
        activation_generation=int(row["activation_generation"] or 0),
        import_id=str(row["import_id"] or ""),
        organization_id=str(row["organization_id"] or ""),
        sandbox_id=str(row["sandbox_id"] or ""),
        client_id=str(row["client_id"] or ""),
        project_id=str(row["project_id"] or ""),
        document_id=str(row["document_id"] or ""),
        v2_document_id=str(row["v2_document_id"] or ""),
        knowledge_document_id=str(row["knowledge_document_id"] or ""),
        source_registry_id=str(row["source_registry_id"] or ""),
        source_content_hash=str(row["source_content_hash"] or ""),
        source_lifecycle_version=int(row["source_lifecycle_version"] or 0),
        lease_owner=str(row["lease_owner"] or ""),
        fencing_token=int(row["fencing_token"] or 0),
        payload=dict(json.loads(str(row["payload_json"] or "{}"))),
    )


def _authorized_row(conn: Any, outbox_id: str) -> Any | None:
    return conn.execute(
        """
        SELECT o.*
          FROM document_activation_outbox o
          JOIN import_activation_attempts a
            ON a.attempt_id=o.attempt_id
           AND a.generation=o.activation_generation
           AND a.state='committed'
           AND a.import_id=o.import_id
           AND a.organization_id=o.organization_id
           AND a.sandbox_id=o.sandbox_id
           AND a.client_id=o.client_id
           AND a.document_id=o.document_id
           AND a.v2_document_id=o.v2_document_id
           AND a.knowledge_document_id=o.knowledge_document_id
           AND a.source_registry_id=o.source_registry_id
           AND a.source_content_hash=o.source_content_hash
          JOIN source_registry sr
            ON sr.source_id=o.source_registry_id
           AND sr.client_id=o.client_id
           AND sr.org_id=o.organization_id
           AND sr.sandbox_id=o.sandbox_id
           AND sr.status='active'
           AND sr.lifecycle_version=o.source_lifecycle_version
           AND sr.content_hash=o.source_content_hash
          JOIN documents d
            ON d.id=o.document_id AND d.client_id=o.client_id
           AND d.lifecycle_status='active' AND d.is_searchable=1
           AND d.content_search_eligible=1
          JOIN v2_documents vd
            ON vd.id=o.v2_document_id AND vd.document_id=o.document_id
           AND vd.client_id=o.client_id
           AND vd.lifecycle_status='active' AND vd.is_searchable=1
           AND vd.content_search_eligible=1
           AND vd.parse_status IN ('ready','partial_ready')
           AND vd.section_count>0 AND vd.chunk_count>0
           AND vd.section_count=(SELECT COUNT(1) FROM v2_sections s WHERE s.v2_document_id=vd.id)
           AND vd.chunk_count=(SELECT COUNT(1) FROM v2_chunks c WHERE c.v2_document_id=vd.id)
          JOIN knowledge_documents kd
            ON kd.id=o.knowledge_document_id AND kd.document_id=o.document_id
           AND kd.client_id=o.client_id AND kd.lifecycle_status='current'
           AND kd.vector_status='chunk_indexed'
           AND COALESCE(kd.version_chain_id, '')!=''
           AND COALESCE(kd.version_number, 0)>0
         WHERE o.outbox_id=?
           AND o.branch NOT IN ('glossary_extract','unified_broadcast')
        """,
        (str(outbox_id or "").strip(),),
    ).fetchone()


def claim_document_activation_outbox(
    db: Any,
    *,
    outbox_id: str,
    lease_owner: str,
    lease_seconds: int = 120,
) -> DocumentActivationOutboxClaim | None:
    normalized_owner = str(lease_owner or "").strip()
    if not normalized_owner:
        raise RuntimeError("document_activation_outbox_lease_owner_missing")
    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    lease_expires_at = (now + timedelta(seconds=max(10, int(lease_seconds)))).isoformat()

    def claim(conn: Any) -> DocumentActivationOutboxClaim | None:
        conn.execute(
            """
            UPDATE document_activation_outbox
               SET state='retry', lease_owner='', lease_expires_at=NULL,
                   next_attempt_at=?, last_error='lease_expired_reclaimed'
             WHERE outbox_id=? AND state='leased'
               AND lease_expires_at IS NOT NULL AND lease_expires_at<=?
            """,
            (now_text, str(outbox_id or "").strip(), now_text),
        )
        row = _authorized_row(conn, outbox_id)
        if row is None:
            conn.execute(
                """
                UPDATE document_activation_outbox
                   SET state='cancelled', cancelled_at=?, last_error='authority_changed'
                 WHERE outbox_id=? AND state IN ('pending','retry','leased')
                """,
                (now_text, str(outbox_id or "").strip()),
            )
            return None
        if str(row["state"] or "") not in {"pending", "retry"}:
            return None
        predecessor = conn.execute(
            """
            SELECT 1 FROM document_activation_outbox
             WHERE root_event_id=? AND branch_order<? AND state!='completed'
               AND branch NOT IN ('glossary_extract','unified_broadcast')
             LIMIT 1
            """,
            (str(row["root_event_id"]), int(row["branch_order"] or 0)),
        ).fetchone()
        if predecessor is not None:
            return None
        if str(row["next_attempt_at"] or "") and str(row["next_attempt_at"]) > now_text:
            return None
        next_token = int(row["fencing_token"] or 0) + 1
        changed = conn.execute(
            """
            UPDATE document_activation_outbox
               SET state='leased', lease_owner=?, fencing_token=?, lease_expires_at=?,
                   attempt_count=attempt_count+1, started_at=COALESCE(started_at, ?),
                   last_error=''
             WHERE outbox_id=? AND state IN ('pending','retry') AND fencing_token=?
            """,
            (
                normalized_owner,
                next_token,
                lease_expires_at,
                now_text,
                str(outbox_id or "").strip(),
                int(row["fencing_token"] or 0),
            ),
        ).rowcount
        if changed != 1:
            return None
        current = conn.execute(
            "SELECT * FROM document_activation_outbox WHERE outbox_id=?",
            (str(outbox_id or "").strip(),),
        ).fetchone()
        return _row_to_claim(current)

    return db.run_in_transaction(claim, mode="IMMEDIATE")


def claim_next_document_activation_outbox(
    db: Any,
    *,
    lease_owner: str,
    lease_seconds: int = 120,
) -> DocumentActivationOutboxClaim | None:
    """Claim the oldest due branch, reclaiming dead-worker leases first."""

    now_text = _now()
    db.execute(
        """
        UPDATE document_activation_outbox
           SET state='retry', lease_owner='', lease_expires_at=NULL,
               next_attempt_at=?, last_error='lease_expired_reclaimed'
         WHERE state='leased' AND lease_expires_at IS NOT NULL AND lease_expires_at<=?
        """,
        (now_text, now_text),
    )
    rows = db.fetchall(
        """
        SELECT outbox_id
          FROM document_activation_outbox
         WHERE state IN ('pending','retry')
           AND branch NOT IN ('glossary_extract','unified_broadcast')
           AND (next_attempt_at IS NULL OR next_attempt_at<=?)
         ORDER BY created_at, root_event_id, branch_order, outbox_id
         LIMIT 64
        """,
        (now_text,),
    )
    for row in rows:
        claimed = claim_document_activation_outbox(
            db,
            outbox_id=str(row["outbox_id"]),
            lease_owner=lease_owner,
            lease_seconds=lease_seconds,
        )
        if claimed is not None:
            return claimed
    return None


def cancel_obsolete_document_activation_batch_claim_in_transaction(
    conn: Any,
    claim: DocumentActivationOutboxClaim,
) -> bool:
    """Fence and retire one legacy corpus-wide per-document claim.

    This is intentionally a short database-only transition.  It exists as a
    defense for an already-claimed row handed directly to the publisher during
    a rolling upgrade; no model or broadcast work is allowed on this path.
    """

    if claim.branch not in DOCUMENT_ACTIVATION_BATCH_BRANCHES:
        return False
    changed = conn.execute(
        """
        UPDATE document_activation_outbox
           SET state='cancelled', lease_owner='', lease_expires_at=NULL,
               next_attempt_at=NULL, cancelled_at=?,
               last_error='superseded_by_import_batch_derivation'
         WHERE outbox_id=? AND branch=? AND state='leased'
           AND lease_owner=? AND fencing_token=?
        """,
        (
            _now(),
            claim.outbox_id,
            claim.branch,
            claim.lease_owner,
            claim.fencing_token,
        ),
    ).rowcount
    return int(changed or 0) == 1


def assert_document_activation_claim_authorized(db: Any, claim: DocumentActivationOutboxClaim) -> None:
    row = _authorized_row(db.conn, claim.outbox_id)
    if row is None:
        raise RuntimeError("document_activation_outbox_authority_changed")
    if (
        str(row["state"] or "") != "leased"
        or str(row["lease_owner"] or "") != claim.lease_owner
        or int(row["fencing_token"] or 0) != claim.fencing_token
    ):
        raise RuntimeError("document_activation_outbox_fence_lost")
    if str(row["lease_expires_at"] or "") <= _now():
        raise RuntimeError("document_activation_outbox_lease_expired")


def complete_document_activation_outbox_in_transaction(
    conn: Any,
    claim: DocumentActivationOutboxClaim,
) -> bool:
    timestamp = _now()
    row = _authorized_row(conn, claim.outbox_id)
    if row is None:
        conn.execute(
            """
            UPDATE document_activation_outbox
               SET state='cancelled', cancelled_at=?, last_error='authority_changed_before_publish'
             WHERE outbox_id=? AND state='leased' AND lease_owner=? AND fencing_token=?
            """,
            (timestamp, claim.outbox_id, claim.lease_owner, claim.fencing_token),
        )
        return False
    if str(row["lease_expires_at"] or "") <= timestamp:
        return False
    changed = conn.execute(
        """
        UPDATE document_activation_outbox
           SET state='completed', completed_at=?, lease_expires_at=NULL
         WHERE outbox_id=? AND state='leased' AND lease_owner=? AND fencing_token=?
        """,
        (timestamp, claim.outbox_id, claim.lease_owner, claim.fencing_token),
    ).rowcount
    return changed == 1


def complete_document_activation_outbox(db: Any, claim: DocumentActivationOutboxClaim) -> bool:
    def complete(conn: Any) -> bool:
        return complete_document_activation_outbox_in_transaction(conn, claim)

    return bool(db.run_in_transaction(complete, mode="IMMEDIATE"))


def retry_document_activation_outbox(
    db: Any,
    claim: DocumentActivationOutboxClaim,
    *,
    error: str,
    delay_seconds: int = 5,
    max_attempts: int = 8,
) -> bool:
    now = datetime.now(timezone.utc)
    next_attempt = (now + timedelta(seconds=max(0, int(delay_seconds)))).isoformat()

    def retry(conn: Any) -> bool:
        row = conn.execute(
            "SELECT attempt_count FROM document_activation_outbox WHERE outbox_id=?",
            (claim.outbox_id,),
        ).fetchone()
        terminal_state = (
            "dead_letter"
            if int(row["attempt_count"] if row is not None else 0)
            >= max(1, int(max_attempts))
            else "retry"
        )
        changed = conn.execute(
            """
            UPDATE document_activation_outbox
               SET state=?, lease_owner='', lease_expires_at=NULL,
                   next_attempt_at=?, last_error=?
             WHERE outbox_id=? AND state='leased' AND lease_owner=? AND fencing_token=?
            """,
            (
                terminal_state,
                None if terminal_state == "dead_letter" else next_attempt,
                str(error or "branch_failed")[:500],
                claim.outbox_id,
                claim.lease_owner,
                claim.fencing_token,
            ),
        ).rowcount
        return changed == 1

    return bool(db.run_in_transaction(retry, mode="IMMEDIATE"))


def cancel_source_outbox_in_transaction(conn: Any, *, source_registry_id: str, reason: str) -> int:
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='document_activation_outbox'"
    ).fetchone()
    if table is None:
        return 0
    timestamp = _now()
    return int(
        conn.execute(
            """
            UPDATE document_activation_outbox
               SET state='cancelled', cancelled_at=?, last_error=?
             WHERE source_registry_id=? AND state IN ('pending','retry','leased')
            """,
            (timestamp, str(reason or "source_lifecycle_changed")[:240], str(source_registry_id or "")),
        ).rowcount
    )


__all__ = [
    "DOCUMENT_ACTIVATION_BRANCHES",
    "DOCUMENT_ACTIVATION_BATCH_BRANCHES",
    "DOCUMENT_ACTIVATION_LOCAL_BRANCHES",
    "DocumentActivationOutboxClaim",
    "assert_document_activation_claim_authorized",
    "cancel_obsolete_document_activation_batch_claim_in_transaction",
    "cancel_source_outbox_in_transaction",
    "claim_document_activation_outbox",
    "claim_next_document_activation_outbox",
    "complete_document_activation_outbox",
    "complete_document_activation_outbox_in_transaction",
    "ensure_document_activation_outbox_schema",
    "register_document_activation_outbox_in_transaction",
    "retry_document_activation_outbox",
]
