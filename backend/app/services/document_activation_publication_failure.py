"""Fail closed a committed import whose first public file publication failed.

Database commit is private preparation, not user-visible success.  If the
first outbox branch cannot durably publish the exact raw file, this compensator
restores the staged byte copy first, then atomically revokes the new authority,
restores its exact predecessor (when any), fences remaining branches, and marks
the import attempt compensated.  It never discovers targets by name or path.
"""

from __future__ import annotations

import hashlib
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.services.document_activation_outbox import DocumentActivationOutboxClaim
from app.services.source_lifecycle import revoke_active_source_in_transaction
from app.services.team_sync_executor import stage_source_lifecycle_sync_in_transaction


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def compensate_workspace_file_publication_failure(
    db: Any,
    *,
    data_dir: Path,
    claim: DocumentActivationOutboxClaim,
    reason: str,
) -> None:
    if claim.branch != "workspace_files_publish":
        raise RuntimeError("publication_compensation_branch_invalid")
    row = db.fetchone(
        """
        SELECT a.state AS attempt_state, o.state AS ownership_state,
               o.staged_path, o.original_path, o.content_hash,
               sr.status AS source_status, sr.lifecycle_version,
               sr.prev_version_id, dao.root_event_id,
               dao.state AS outbox_state
          FROM import_activation_attempts a
          JOIN import_document_ownership o
            ON o.import_id=a.import_id AND o.document_id=a.document_id
           AND o.client_id=a.client_id
          JOIN source_registry sr
            ON sr.source_id=a.source_registry_id AND sr.client_id=a.client_id
          JOIN document_activation_outbox dao
            ON dao.outbox_id=? AND dao.attempt_id=a.attempt_id
           AND dao.import_id=a.import_id AND dao.document_id=a.document_id
           AND dao.source_registry_id=sr.source_id
         WHERE a.attempt_id=? AND a.import_id=? AND a.document_id=?
           AND a.client_id=? AND a.organization_id=? AND a.sandbox_id=?
        """,
        (
            claim.outbox_id,
            claim.attempt_id,
            claim.import_id,
            claim.document_id,
            claim.client_id,
            claim.organization_id,
            claim.sandbox_id,
        ),
    )
    if (
        row is None
        or str(row["attempt_state"] or "") != "committed"
        or str(row["ownership_state"] or "") != "committed"
        or str(row["source_status"] or "") != "active"
        or str(row["outbox_state"] or "") != "leased"
    ):
        raise RuntimeError("publication_compensation_authority_changed")

    workspace_root = Path(data_dir) / "client_workspace" / claim.client_id
    staged = Path(str(row["staged_path"] or ""))
    final = Path(str(claim.payload.get("finalManagedPath") or ""))
    original = Path(str(row["original_path"] or ""))
    expected_hash = str(row["content_hash"] or "").strip().lower()
    root_event_id = str(row["root_event_id"] or "").strip()
    if (
        not expected_hash
        or not root_event_id
        or not _is_within(staged, workspace_root)
        or not _is_within(final, workspace_root)
    ):
        raise RuntimeError("publication_compensation_path_receipt_invalid")

    # Restore a recoverable staged copy before revoking database authority.
    # The user's original import path is read-only fallback evidence.
    if staged.exists():
        if _hash(staged).lower() != expected_hash:
            raise RuntimeError("publication_compensation_staged_hash_conflict")
    elif final.exists():
        if _hash(final).lower() != expected_hash:
            raise RuntimeError("publication_compensation_final_hash_conflict")
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(final), str(staged))
    elif original.exists():
        if _hash(original).lower() != expected_hash:
            raise RuntimeError("publication_compensation_original_hash_conflict")
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, staged)
    else:
        raise RuntimeError("publication_compensation_no_recoverable_bytes")

    timestamp = datetime.now(timezone.utc).isoformat()
    failure_reason = f"workspace_file_publication_failed:{str(reason or 'unknown')[:160]}"

    def compensate(conn: Any) -> None:
        current = conn.execute(
            """
            SELECT a.state AS attempt_state, o.state AS ownership_state,
                   sr.status AS source_status, sr.lifecycle_version,
                   sr.prev_version_id
              FROM import_activation_attempts a
              JOIN import_document_ownership o
                ON o.import_id=a.import_id AND o.document_id=a.document_id
              JOIN source_registry sr ON sr.source_id=a.source_registry_id
             WHERE a.attempt_id=? AND a.source_registry_id=?
            """,
            (claim.attempt_id, claim.source_registry_id),
        ).fetchone()
        if (
            current is None
            or str(current["attempt_state"] or "") != "committed"
            or str(current["ownership_state"] or "") != "committed"
            or str(current["source_status"] or "") != "active"
        ):
            raise RuntimeError("publication_compensation_authority_changed")

        conn.execute(
            """
            UPDATE document_activation_outbox
               SET state='cancelled', lease_owner='', lease_expires_at=NULL,
                   next_attempt_at=NULL, cancelled_at=?, last_error=?,
                   fencing_token=fencing_token+1
             WHERE root_event_id=? AND state IN ('pending','retry','leased')
            """,
            (timestamp, failure_reason, root_event_id),
        )
        changed = revoke_active_source_in_transaction(
            conn,
            source_id=claim.source_registry_id,
            expected_lifecycle_version=int(current["lifecycle_version"] or 0),
            revoked_at=timestamp,
            revoked_by="system:document-activation-publisher",
            revoke_reason=failure_reason,
            command_id=f"publication-failure:{claim.outbox_id}",
            expected_status="active",
        )
        if changed != 1:
            raise RuntimeError("publication_compensation_source_conflict")
        document_changed = conn.execute(
            "UPDATE documents SET lifecycle_status='revoked', is_searchable=0 "
            "WHERE id=? AND client_id=?",
            (claim.document_id, claim.client_id),
        ).rowcount
        v2_changed = conn.execute(
            "UPDATE v2_documents SET lifecycle_status='revoked', is_searchable=0, updated_at=? "
            "WHERE id=? AND document_id=? AND client_id=?",
            (timestamp, claim.v2_document_id, claim.document_id, claim.client_id),
        ).rowcount
        knowledge_changed = conn.execute(
            "UPDATE knowledge_documents SET lifecycle_status='revoked', updated_at=? "
            "WHERE id=? AND document_id=? AND client_id=?",
            (timestamp, claim.knowledge_document_id, claim.document_id, claim.client_id),
        ).rowcount
        if document_changed != 1 or v2_changed != 1 or knowledge_changed != 1:
            raise RuntimeError("publication_compensation_projection_conflict")
        conn.execute(
            "UPDATE structured_tables SET activation_state='revoked', updated_at=? "
            "WHERE client_id=? AND v2_document_id=?",
            (timestamp, claim.client_id, claim.v2_document_id),
        )
        conn.execute(
            "UPDATE memory_facts SET lifecycle_status='inactive', "
            "valid_to=COALESCE(valid_to, ?), updated_at=? "
            "WHERE scope_type='client' AND scope_id=? AND source_id=?",
            (timestamp, timestamp, claim.client_id, claim.source_registry_id),
        )
        conn.execute(
            "UPDATE atomic_facts SET status_before_source_revoke=status, "
            "status='source_revoked', source_revoked_by_command_id=?, updated_at=? "
            "WHERE source_registry_id=? AND status='active'",
            (f"publication-failure:{claim.outbox_id}", timestamp, claim.source_registry_id),
        )

        predecessor_source_id = str(current["prev_version_id"] or "").strip()
        if predecessor_source_id:
            predecessor = conn.execute(
                "SELECT status, raw_reference FROM source_registry "
                "WHERE source_id=? AND client_id=? AND org_id=? AND sandbox_id=?",
                (
                    predecessor_source_id,
                    claim.client_id,
                    claim.organization_id,
                    claim.sandbox_id,
                ),
            ).fetchone()
            predecessor_status = str(predecessor["status"] or "") if predecessor else ""
            if predecessor is None or predecessor_status not in {"superseded", "revoked"}:
                raise RuntimeError("publication_compensation_predecessor_conflict")
            if predecessor_status == "superseded":
                restored = conn.execute(
                    "UPDATE source_registry SET status='active', "
                    "lifecycle_version=lifecycle_version+1, updated_at=? "
                    "WHERE source_id=? AND status='superseded'",
                    (timestamp, predecessor_source_id),
                ).rowcount
                if restored != 1:
                    raise RuntimeError("publication_compensation_predecessor_conflict")
                stage_source_lifecycle_sync_in_transaction(
                    conn, source_ids=[predecessor_source_id]
                )
            predecessor_projection = conn.execute(
                """
                SELECT vd.document_id, kd.id AS knowledge_document_id
                  FROM v2_documents vd
                  JOIN knowledge_documents kd
                    ON kd.document_id=vd.document_id AND kd.client_id=vd.client_id
                 WHERE vd.id=? AND vd.client_id=?
                """,
                (str(predecessor["raw_reference"] or ""), claim.client_id),
            ).fetchone()
            if predecessor_projection is None:
                raise RuntimeError("publication_compensation_predecessor_projection_missing")
            predecessor_document_id = str(predecessor_projection["document_id"] or "")
            predecessor_kd_changed = conn.execute(
                "UPDATE knowledge_documents SET lifecycle_status='current', "
                "superseded_by_id=NULL, updated_at=? WHERE id=? AND client_id=?",
                (
                    timestamp,
                    str(predecessor_projection["knowledge_document_id"] or ""),
                    claim.client_id,
                ),
            ).rowcount
            predecessor_document_state = (
                ("active", 1) if predecessor_status == "superseded" else ("revoked", 0)
            )
            predecessor_document_changed = conn.execute(
                "UPDATE documents SET lifecycle_status=?, is_searchable=? "
                "WHERE id=? AND client_id=?",
                (*predecessor_document_state, predecessor_document_id, claim.client_id),
            ).rowcount
            predecessor_v2_changed = conn.execute(
                "UPDATE v2_documents SET lifecycle_status=?, is_searchable=?, updated_at=? "
                "WHERE document_id=? AND client_id=?",
                (
                    *predecessor_document_state,
                    timestamp,
                    predecessor_document_id,
                    claim.client_id,
                ),
            ).rowcount
            if (
                predecessor_kd_changed != 1
                or predecessor_document_changed != 1
                or predecessor_v2_changed < 1
            ):
                raise RuntimeError("publication_compensation_predecessor_projection_conflict")

        attempt_changed = conn.execute(
            "UPDATE import_activation_attempts SET state='compensated', "
            "failure_reason=?, compensated_at=?, updated_at=? "
            "WHERE attempt_id=? AND state='committed'",
            (failure_reason, timestamp, timestamp, claim.attempt_id),
        ).rowcount
        ownership_changed = conn.execute(
            "UPDATE import_document_ownership SET state='compensated', updated_at=? "
            "WHERE import_id=? AND document_id=? AND client_id=? AND state='committed'",
            (timestamp, claim.import_id, claim.document_id, claim.client_id),
        ).rowcount
        if attempt_changed != 1 or ownership_changed != 1:
            raise RuntimeError("publication_compensation_ledger_conflict")

    db.run_in_transaction(compensate, mode="IMMEDIATE")

    from app.services.import_terminal_recovery import reconcile_import_terminal_state

    reconcile_import_terminal_state(
        db,
        import_id=claim.import_id,
        timestamp=timestamp,
        finalize=True,
    )


__all__ = ["compensate_workspace_file_publication_failure"]
