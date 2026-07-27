"""Authoritative import/job terminal reconciliation.

Import progress counters are telemetry, not proof.  The durable per-document
ownership and activation receipts are the only source of truth after a worker
restart or a crash between document commit and batch finalization.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any


TERMINAL_JOB_STATES = {"completed", "failed", "canceled"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _has_column(conn: Any, table: str, column: str) -> bool:
    return any(str(row[1]) == column for row in conn.execute(f"PRAGMA table_info({table})"))


def _authoritative_import_document_state_from_conn(
    conn: Any,
    *,
    import_id: str,
    document_id: str,
) -> dict[str, Any]:
    """Return one replay-safe document state from exact persisted receipts."""

    outbox_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='document_activation_outbox'"
    ).fetchone() is not None
    workspace_file_state_sql = (
        "(SELECT o2.state FROM document_activation_outbox o2 "
        "WHERE o2.attempt_id=a.attempt_id AND o2.activation_generation=a.generation "
        "AND o2.branch='workspace_files_publish' LIMIT 1)"
        if outbox_exists
        else "NULL"
    )
    row = conn.execute(
        f"""
        SELECT o.client_id, o.state AS ownership_state,
               a.attempt_id, a.state AS attempt_state, a.generation,
               a.organization_id, a.sandbox_id,
               a.source_registry_id, a.source_content_hash,
               a.v2_document_id, a.knowledge_document_id,
               sr.status AS source_status,
               sr.lifecycle_version AS source_lifecycle_version,
               sr.content_hash AS registry_content_hash,
               sr.org_id AS source_organization_id,
               sr.sandbox_id AS source_sandbox_id,
               sr.raw_reference AS source_raw_reference,
               d.lifecycle_status AS document_lifecycle_status,
               d.is_searchable AS document_is_searchable,
               COALESCE(d.content_search_eligible, 0) AS document_content_eligible,
               vd.lifecycle_status AS v2_lifecycle_status,
               vd.is_searchable AS v2_is_searchable,
               COALESCE(vd.content_search_eligible, 0) AS v2_content_eligible,
               vd.parse_status AS v2_parse_status,
               COALESCE(vd.section_count, 0) AS declared_section_count,
               COALESCE(vd.chunk_count, 0) AS declared_chunk_count,
               (SELECT COUNT(1) FROM v2_sections s
                 WHERE s.v2_document_id=vd.id) AS actual_section_count,
               (SELECT COUNT(1) FROM v2_chunks c
                 WHERE c.v2_document_id=vd.id) AS actual_chunk_count,
               kd.lifecycle_status AS knowledge_lifecycle_status,
               kd.vector_status AS knowledge_vector_status,
               COALESCE(kd.version_chain_id, '') AS version_chain_id,
               COALESCE(kd.version_number, 0) AS version_number,
               {workspace_file_state_sql} AS workspace_file_state
          FROM import_document_ownership o
          LEFT JOIN import_activation_attempts a
            ON a.import_id=o.import_id AND a.document_id=o.document_id
          LEFT JOIN source_registry sr
            ON sr.source_id=a.source_registry_id AND sr.client_id=a.client_id
          LEFT JOIN documents d
            ON d.id=o.document_id AND d.client_id=o.client_id
          LEFT JOIN v2_documents vd
            ON vd.id=a.v2_document_id AND vd.document_id=o.document_id
           AND vd.client_id=o.client_id
          LEFT JOIN knowledge_documents kd
            ON kd.id=a.knowledge_document_id AND kd.document_id=o.document_id
           AND kd.client_id=o.client_id
         WHERE o.import_id=? AND o.document_id=?
        """,
        (str(import_id or "").strip(), str(document_id or "").strip()),
    ).fetchone()
    if row is None:
        return {"state": "missing", "authoritative": False}

    ownership_state = str(row["ownership_state"] or "")
    attempt_state = str(row["attempt_state"] or "")
    replay_identity = {
        "ownershipState": ownership_state,
        "attemptState": attempt_state,
        "attemptId": str(row["attempt_id"] or ""),
        "generation": int(row["generation"] or 0),
    }
    if ownership_state == "skipped" and attempt_state in {"", "skipped"}:
        return {
            "state": "skipped",
            "authoritative": True,
            **replay_identity,
        }
    if ownership_state == "compensated" and attempt_state == "compensated":
        return {
            "state": "compensated",
            "authoritative": True,
            **replay_identity,
        }
    if ownership_state == "committed" and attempt_state == "committed":
        database_committed = (
            str(row["source_status"] or "") == "active"
            and str(row["registry_content_hash"] or "")
            == str(row["source_content_hash"] or "")
            and str(row["source_organization_id"] or "")
            == str(row["organization_id"] or "")
            and str(row["source_sandbox_id"] or "")
            == str(row["sandbox_id"] or "")
            and str(row["source_raw_reference"] or "")
            == str(row["v2_document_id"] or "")
            and str(row["document_lifecycle_status"] or "") == "active"
            and int(row["document_is_searchable"] or 0) == 1
            and int(row["document_content_eligible"] or 0) == 1
            and str(row["v2_lifecycle_status"] or "") == "active"
            and int(row["v2_is_searchable"] or 0) == 1
            and int(row["v2_content_eligible"] or 0) == 1
            and str(row["v2_parse_status"] or "") in {"ready", "partial_ready"}
            and int(row["actual_section_count"] or 0) > 0
            and int(row["actual_chunk_count"] or 0) > 0
            and int(row["actual_section_count"] or 0)
            == int(row["declared_section_count"] or 0)
            and int(row["actual_chunk_count"] or 0)
            == int(row["declared_chunk_count"] or 0)
            and str(row["knowledge_lifecycle_status"] or "") == "current"
            and str(row["knowledge_vector_status"] or "") == "chunk_indexed"
            and bool(str(row["version_chain_id"] or "").strip())
            and int(row["version_number"] or 0) > 0
        )
        workspace_file_state = str(row["workspace_file_state"] or "")
        if database_committed and workspace_file_state in {
            "pending",
            "leased",
            "retry",
        }:
            return {
                "state": "in_progress",
                "authoritative": False,
                **replay_identity,
                "workspaceFileState": workspace_file_state,
            }
        queryable = database_committed and workspace_file_state == "completed"
        return {
            "state": "committed" if queryable else "invalid_committed",
            "authoritative": queryable,
            **replay_identity,
            "sourceRegistryId": str(row["source_registry_id"] or ""),
            "sourceLifecycleVersion": int(row["source_lifecycle_version"] or 0),
            "sourceContentHash": str(row["source_content_hash"] or ""),
        }
    if ownership_state in {"queued", "claimed"} or attempt_state in {
        "preparing",
        "prepared",
        "committing",
        "compensating",
    }:
        return {
            "state": "in_progress",
            "authoritative": False,
            **replay_identity,
        }
    return {
        "state": "invalid",
        "authoritative": False,
        **replay_identity,
    }


def authoritative_import_document_state(
    db: Any,
    *,
    import_id: str,
    document_id: str,
) -> dict[str, Any]:
    """Public read-only form of the exact per-document receipt predicate."""

    return db.run_in_transaction(
        lambda conn: _authoritative_import_document_state_from_conn(
            conn,
            import_id=import_id,
            document_id=document_id,
        ),
        mode="DEFERRED",
    )


def _job_import_id(row: Any) -> str:
    try:
        payload = json.loads(str(row["payload_json"] or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return ""
    return str(payload.get("importId") or "") if isinstance(payload, dict) else ""


def transition_knowledge_job_terminal(
    db: Any,
    *,
    job_id: str,
    status: str,
    processed_items: int,
    last_error: str | None = None,
    expected_sandbox_id: str = "",
    timestamp: str | None = None,
) -> dict[str, Any]:
    """CAS a live job to terminal; never overwrite an existing terminal."""

    target = str(status or "").strip()
    if target not in TERMINAL_JOB_STATES:
        raise ValueError("knowledge_job_terminal_status_invalid")
    finished_at = str(timestamp or _now())

    def transition(conn: Any) -> dict[str, Any]:
        row = conn.execute(
            "SELECT status, sandbox_id FROM knowledge_jobs WHERE id=?",
            (str(job_id or "").strip(),),
        ).fetchone()
        if row is None:
            raise RuntimeError("knowledge_job_not_found")
        current = str(row["status"] or "")
        sandbox_id = str(row["sandbox_id"] or "")
        if expected_sandbox_id and sandbox_id != str(expected_sandbox_id):
            raise RuntimeError("knowledge_job_scope_changed")
        if current in TERMINAL_JOB_STATES:
            return {"changed": False, "currentStatus": current}
        changed = conn.execute(
            """
            UPDATE knowledge_jobs
               SET status=?, processed_items=?, last_error=?,
                   finished_at=?, updated_at=?
             WHERE id=? AND status NOT IN ('completed','failed','canceled')
            """,
            (
                target,
                max(0, int(processed_items)),
                last_error,
                finished_at,
                finished_at,
                str(job_id or "").strip(),
            ),
        ).rowcount
        return {
            "changed": changed == 1,
            "currentStatus": target if changed == 1 else current,
        }

    return db.run_in_transaction(transition, mode="IMMEDIATE")


def reconcile_import_terminal_state(
    db: Any,
    *,
    import_id: str,
    job_id: str | None = None,
    timestamp: str | None = None,
    finalize: bool = False,
) -> dict[str, Any]:
    """Recompute batch truth and atomically synchronize import and job rows."""

    normalized_import_id = str(import_id or "").strip()
    if not normalized_import_id:
        raise ValueError("import_id_required")
    reconciled_at = str(timestamp or _now())

    # Old databases and a crash between batch creation and queue registration
    # may reach startup recovery before the activation ledger was initialized.
    # Schema establishment is deliberately outside the reconciliation write
    # transaction; the transaction below contains only business-state changes.
    from app.services.import_activation_attempts import (
        require_import_activation_attempt_schema,
    )

    require_import_activation_attempt_schema(db)

    def reconcile(conn: Any) -> dict[str, Any]:
        import_row = conn.execute(
            "SELECT * FROM imports WHERE id=?", (normalized_import_id,)
        ).fetchone()
        if import_row is None:
            raise RuntimeError("import_not_found")

        resolved_job = None
        if job_id:
            resolved_job = conn.execute(
                "SELECT * FROM knowledge_jobs WHERE id=?", (str(job_id),)
            ).fetchone()
            if resolved_job is not None and _job_import_id(resolved_job) != normalized_import_id:
                raise RuntimeError("import_job_identity_mismatch")
        else:
            candidates = conn.execute(
                """
                SELECT * FROM knowledge_jobs
                 WHERE client_id=? AND job_type='ingest_import'
                 ORDER BY created_at DESC
                """,
                (str(import_row["client_id"] or ""),),
            ).fetchall()
            resolved_job = next(
                (candidate for candidate in candidates if _job_import_id(candidate) == normalized_import_id),
                None,
            )

        ownership_rows = conn.execute(
            "SELECT document_id FROM import_document_ownership WHERE import_id=?",
            (normalized_import_id,),
        ).fetchall()
        counts = {
            "committed": 0,
            "skipped": 0,
            "compensated": 0,
            "unresolved": 0,
            "invalidCommitted": 0,
        }
        # Reuse the exact predicate without opening a nested transaction.
        for ownership in ownership_rows:
            state_row = _authoritative_import_document_state_from_conn(
                conn,
                import_id=normalized_import_id,
                document_id=str(ownership["document_id"]),
            )
            state = str(state_row["state"])
            if state == "committed":
                counts["committed"] += 1
            elif state == "skipped":
                counts["skipped"] += 1
            elif state == "compensated":
                counts["compensated"] += 1
            elif state == "invalid_committed":
                counts["invalidCommitted"] += 1
            else:
                counts["unresolved"] += 1

        expected_job_items = (
            int(resolved_job["total_items"] or 0) if resolved_job is not None else 0
        )
        # Every queued job item must have a durable ownership row.  Missing
        # rows mean the API crashed between mutable staging writes; never turn
        # that incomplete envelope into a false no-change success.
        counts["unresolved"] += max(0, expected_job_items - len(ownership_rows))

        planned = len(ownership_rows)
        preflight_skipped = (
            int(import_row["preflight_skipped_count"] or 0)
            if _has_column(conn, "imports", "preflight_skipped_count")
            else int(import_row["skipped_count"] or 0)
        )
        skipped_total = preflight_skipped + counts["skipped"]
        failed_count = counts["compensated"] + counts["invalidCommitted"]
        has_job = resolved_job is not None

        if planned == 0 and not has_job and str(import_row["status"] or "") in {"queued", "processing"}:
            import_status = "failed"
            job_status = "missing"
            result_kind = "orphan_batch"
        elif counts["unresolved"] > 0 and finalize:
            import_status = "failed"
            job_status = "failed" if has_job else "missing"
            result_kind = "incomplete_activation_receipts"
        elif counts["unresolved"] > 0:
            if not has_job:
                import_status = "failed"
                job_status = "missing"
                result_kind = "orphan_batch"
            else:
                current_job_status = str(resolved_job["status"] or "")
                import_status = "processing" if current_job_status == "running" else "queued"
                job_status = current_job_status
                result_kind = "in_progress"
        elif failed_count > 0:
            import_status = "failed"
            job_status = "failed" if has_job else "missing"
            result_kind = "partial_failure" if counts["committed"] > 0 else "failed"
        else:
            import_status = "completed"
            job_status = "completed" if has_job else "missing"
            result_kind = "no_change" if counts["committed"] == 0 else "committed"

        assignments = ["status=?", "imported_count=?", "skipped_count=?"]
        values: list[Any] = [import_status, counts["committed"], skipped_total]
        if _has_column(conn, "imports", "failure_count"):
            assignments.append("failure_count=?")
            values.append(failed_count)
        if _has_column(conn, "imports", "result_kind"):
            assignments.append("result_kind=?")
            values.append(result_kind)
        conn.execute(
            f"UPDATE imports SET {', '.join(assignments)} WHERE id=?",
            (*values, normalized_import_id),
        )
        job_changed = False
        if resolved_job is not None:
            current_job_status = str(resolved_job["status"] or "")
            if job_status in TERMINAL_JOB_STATES and current_job_status not in TERMINAL_JOB_STATES:
                job_changed = conn.execute(
                    """
                    UPDATE knowledge_jobs
                       SET status=?, processed_items=?, last_error=?,
                           finished_at=?, updated_at=?
                     WHERE id=? AND status NOT IN ('completed','failed','canceled')
                    """,
                    (
                        job_status,
                        counts["committed"],
                        None if job_status == "completed" else result_kind,
                        reconciled_at,
                        reconciled_at,
                        str(resolved_job["id"]),
                    ),
                ).rowcount == 1
            elif current_job_status not in TERMINAL_JOB_STATES:
                job_changed = conn.execute(
                    "UPDATE knowledge_jobs SET processed_items=?, updated_at=? WHERE id=?",
                    (counts["committed"], reconciled_at, str(resolved_job["id"])),
                ).rowcount == 1

        return {
            "importStatus": import_status,
            "jobStatus": job_status,
            "importedCount": counts["committed"],
            "skippedCount": skipped_total,
            "failedCount": failed_count,
            "unresolvedCount": counts["unresolved"],
            "resultKind": result_kind,
            "changed": True,
            "jobChanged": job_changed,
        }

    return db.run_in_transaction(reconcile, mode="IMMEDIATE")


__all__ = [
    "authoritative_import_document_state",
    "reconcile_import_terminal_state",
    "transition_knowledge_job_terminal",
]
