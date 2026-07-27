"""Commit one prepared document into the authoritative import highway.

This service owns the narrow ``prepared -> committed`` database boundary.  It
does not parse files, create schemas, move user files, or settle import/job
counters.  Callers must first create a scope-bound activation attempt and must
provide a pre-commit authority check that re-proves the staged bytes and worker
scope inside the same transaction.

The returned receipt is still a *database commit* receipt.  Public
active/queryable success remains closed until the durable workspace-file
publication branch completes and the terminal reconciler counts that receipt.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from app.services.document_activation_outbox import (
    register_document_activation_outbox_in_transaction,
)
from app.services.import_activation_attempts import (
    begin_import_activation_commit_in_transaction,
    complete_import_activation_commit_in_transaction,
)
from app.services import import_activation_authority
from app.services.import_activation_authority import ImportActivationReceipt
from app.services.memory_foundation import record_imported_document_writeback
from app.services.source_registry_store import (
    activate_preparing_source_in_transaction,
    enqueue_active_source_sync_in_transaction,
    supersede_version_in_transaction,
)


@dataclass(frozen=True)
class PreparedDocumentActivationResult:
    """Durable private receipt returned by the database commit boundary."""

    activation_receipt: ImportActivationReceipt
    root_event_id: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _apply_version_chain_in_transaction(
    conn: Any,
    *,
    client_id: str,
    document_id: str,
    version_chain_id: object,
    version_number: int,
    predecessor_knowledge_document_id: object,
) -> None:
    kd_row = conn.execute(
        "SELECT id FROM knowledge_documents WHERE document_id=? AND client_id=?",
        (document_id, client_id),
    ).fetchone()
    if not kd_row:
        raise RuntimeError("import_version_row_missing")
    new_kd_id = str(kd_row["id"])
    predecessor_id = str(predecessor_knowledge_document_id or "").strip()
    predecessor_document_id = ""
    if predecessor_id:
        predecessor = conn.execute(
            "SELECT id, document_id, version_chain_id, version_number, lifecycle_status "
            "FROM knowledge_documents WHERE id=? AND client_id=?",
            (predecessor_id, client_id),
        ).fetchone()
        if (
            predecessor is None
            or predecessor_id == new_kd_id
            or str(predecessor["lifecycle_status"] or "") != "current"
        ):
            raise RuntimeError("import_version_predecessor_invalid")
        predecessor_document_id = str(predecessor["document_id"] or "").strip()
        if not predecessor_document_id or predecessor_document_id == document_id:
            raise RuntimeError("import_version_predecessor_document_invalid")
        predecessor_chain_id = str(
            predecessor["version_chain_id"] or predecessor["id"] or ""
        ).strip()
        if (
            not predecessor_chain_id
            or str(version_chain_id or "").strip() != predecessor_chain_id
            or int(version_number) != int(predecessor["version_number"] or 0) + 1
        ):
            raise RuntimeError("import_version_predecessor_lineage_mismatch")
    else:
        if int(version_number) != 1:
            raise RuntimeError("import_version_root_number_invalid")
        supplied_root_chain_id = str(version_chain_id or "").strip()
        if supplied_root_chain_id and supplied_root_chain_id != new_kd_id:
            raise RuntimeError("import_version_root_chain_invalid")
    if int(version_number) < 1:
        raise RuntimeError("import_version_number_invalid")

    final_chain_id = str(version_chain_id) if version_chain_id else new_kd_id
    timestamp = _now()
    activated = conn.execute(
        "UPDATE knowledge_documents "
        "SET version_chain_id=?, version_number=?, lifecycle_status='current', updated_at=? "
        "WHERE id=? AND client_id=? AND lifecycle_status='preparing'",
        (final_chain_id, int(version_number), timestamp, new_kd_id, client_id),
    )
    if int(activated.rowcount or 0) != 1:
        raise RuntimeError("import_version_activation_conflict")

    if predecessor_id:
        conn.execute(
            "UPDATE knowledge_documents "
            "SET lifecycle_status='superseded', superseded_by_id=?, updated_at=? "
            "WHERE id=?",
            (new_kd_id, timestamp, predecessor_id),
        )
        conn.execute(
            "UPDATE documents "
            "SET lifecycle_status=CASE WHEN lifecycle_status='active' THEN 'superseded' "
            "ELSE lifecycle_status END, is_searchable=0 "
            "WHERE id=? AND client_id=?",
            (predecessor_document_id, client_id),
        )
        conn.execute(
            "UPDATE v2_documents "
            "SET lifecycle_status=CASE WHEN lifecycle_status='active' THEN 'superseded' "
            "ELSE lifecycle_status END, is_searchable=0, updated_at=? "
            "WHERE document_id=? AND client_id=?",
            (timestamp, predecessor_document_id, client_id),
        )

    committed = conn.execute(
        "SELECT version_chain_id, version_number, lifecycle_status "
        "FROM knowledge_documents WHERE id=? AND client_id=?",
        (new_kd_id, client_id),
    ).fetchone()
    if (
        committed is None
        or str(committed["version_chain_id"] or "") != final_chain_id
        or int(committed["version_number"] or 0) != int(version_number)
        or str(committed["lifecycle_status"] or "") != "current"
    ):
        raise RuntimeError("import_version_chain_not_committed")

    if predecessor_id:
        predecessor_committed = conn.execute(
            """
            SELECT kd.lifecycle_status, kd.superseded_by_id,
                   d.lifecycle_status AS document_lifecycle_status,
                   d.is_searchable AS document_is_searchable,
                   vd.lifecycle_status AS v2_lifecycle_status,
                   vd.is_searchable AS v2_is_searchable
              FROM knowledge_documents kd
              JOIN documents d ON d.id=kd.document_id AND d.client_id=kd.client_id
              JOIN v2_documents vd ON vd.document_id=d.id AND vd.client_id=d.client_id
             WHERE kd.id=? AND kd.client_id=?
            """,
            (predecessor_id, client_id),
        ).fetchone()
        if (
            predecessor_committed is None
            or str(predecessor_committed["lifecycle_status"] or "") != "superseded"
            or str(predecessor_committed["superseded_by_id"] or "") != new_kd_id
            or str(predecessor_committed["document_lifecycle_status"] or "")
            not in {"superseded", "revoked"}
            or int(predecessor_committed["document_is_searchable"] or 0) != 0
            or str(predecessor_committed["v2_lifecycle_status"] or "")
            not in {"superseded", "revoked"}
            or int(predecessor_committed["v2_is_searchable"] or 0) != 0
        ):
            raise RuntimeError("import_version_predecessor_not_superseded")


def finalize_prepared_document_activation_in_transaction(
    conn: Any,
    *,
    db: Any,
    actor_scope: Any,
    import_id: str,
    client_id: str,
    document_id: str,
    organization_id: str,
    sandbox_id: str,
    expected_version_number: int,
    version_chain_id: object,
    predecessor_knowledge_document_id: object,
    title: str,
    primary_category: str,
    prepared: Mapping[str, object],
    precommit_authority_check: Callable[[Any], None],
) -> PreparedDocumentActivationResult:
    """Atomically activate all projections and emit a durable private receipt.

    ``precommit_authority_check`` is deliberately mandatory.  The standard
    import path uses it to re-verify job/import/sandbox/organization scope and
    the staged file hash after parsing but before any authority becomes active.
    """

    normalized_import_id = str(import_id or "").strip()
    normalized_client_id = str(client_id or "").strip()
    normalized_document_id = str(document_id or "").strip()
    if not normalized_import_id:
        raise RuntimeError("import_activation_import_id_missing")
    if not normalized_client_id or not normalized_document_id:
        raise RuntimeError("import_activation_identity_missing")

    # ``predecessor_source_id`` is the only lineage authority.  The older
    # ``supersede_predecessor_source_id`` projection is accepted only when it
    # exactly matches the action derived below from the predecessor's real
    # lifecycle; callers cannot steer supersession through a second ID lane.
    prepared_predecessor_source_id = str(
        prepared.get("predecessor_source_id") or ""
    ).strip()
    projected_supersede_source_id = str(
        prepared.get("supersede_predecessor_source_id") or ""
    ).strip()
    predecessor_source_status = ""

    predecessor_kd_id = str(predecessor_knowledge_document_id or "").strip()
    successor_source_id = str(prepared.get("source_registry_id") or "").strip()
    successor_source = conn.execute(
        "SELECT prev_version_id FROM source_registry "
        "WHERE source_id=? AND client_id=? AND org_id=? AND sandbox_id=? "
        "AND status='preparing'",
        (
            successor_source_id,
            normalized_client_id,
            str(organization_id or ""),
            str(sandbox_id or ""),
        ),
    ).fetchone()
    if successor_source is None:
        raise RuntimeError("import_version_successor_source_missing")
    if str(successor_source["prev_version_id"] or "").strip() != prepared_predecessor_source_id:
        raise RuntimeError("import_source_predecessor_lineage_mismatch")
    if bool(predecessor_kd_id) != bool(prepared_predecessor_source_id):
        raise RuntimeError("import_source_knowledge_predecessor_mismatch")
    if predecessor_kd_id:
        predecessor_projection = conn.execute(
            """
            SELECT vd.id AS v2_document_id
              FROM knowledge_documents kd
              JOIN v2_documents vd
                ON vd.document_id=kd.document_id AND vd.client_id=kd.client_id
             WHERE kd.id=? AND kd.client_id=?
            """,
            (predecessor_kd_id, normalized_client_id),
        ).fetchone()
        predecessor_source = conn.execute(
            "SELECT raw_reference, status FROM source_registry "
            "WHERE source_id=? AND client_id=? AND org_id=? AND sandbox_id=?",
            (
                prepared_predecessor_source_id,
                normalized_client_id,
                str(organization_id or ""),
                str(sandbox_id or ""),
            ),
        ).fetchone()
        if (
            predecessor_projection is None
            or predecessor_source is None
            or str(predecessor_source["status"] or "") not in {"active", "revoked"}
            or str(predecessor_source["raw_reference"] or "")
            != str(predecessor_projection["v2_document_id"] or "")
        ):
            raise RuntimeError("import_source_knowledge_predecessor_lineage_mismatch")
        predecessor_source_status = str(predecessor_source["status"] or "")
    expected_supersede_source_id = (
        prepared_predecessor_source_id
        if predecessor_source_status == "active"
        else ""
    )
    if projected_supersede_source_id != expected_supersede_source_id:
        raise RuntimeError("import_predecessor_source_identity_fork")

    precommit_authority_check(conn)
    activation_attempt = begin_import_activation_commit_in_transaction(
        conn,
        import_id=normalized_import_id,
        document_id=normalized_document_id,
        source_registry_id=str(prepared.get("source_registry_id") or ""),
        v2_document_id=str(prepared.get("knowledge_document_id") or ""),
        knowledge_document_id=str(prepared.get("legacy_knowledge_document_id") or ""),
        source_content_hash=str(prepared.get("source_content_hash") or ""),
        predecessor_source_id=str(prepared.get("predecessor_source_id") or ""),
    )
    if int(prepared.get("content_search_eligible") or 0) != 1:
        raise RuntimeError("import_content_not_search_eligible")
    prepared_v2_id = str(prepared.get("knowledge_document_id") or "")
    prepared_kd_id = str(prepared.get("legacy_knowledge_document_id") or "")
    prepared_projection = conn.execute(
        """
        SELECT vd.parse_status,
               (SELECT COUNT(1) FROM v2_sections s WHERE s.v2_document_id=vd.id) AS section_count,
               (SELECT COUNT(1) FROM v2_chunks c WHERE c.v2_document_id=vd.id) AS chunk_count,
               kd.lifecycle_status AS knowledge_lifecycle_status
          FROM v2_documents vd
          JOIN knowledge_documents kd
            ON kd.id=? AND kd.document_id=vd.document_id AND kd.client_id=vd.client_id
         WHERE vd.id=? AND vd.document_id=? AND vd.client_id=?
           AND vd.lifecycle_status='preparing' AND vd.is_searchable=0
           AND vd.content_search_eligible=1
        """,
        (prepared_kd_id, prepared_v2_id, normalized_document_id, normalized_client_id),
    ).fetchone()
    if (
        prepared_projection is None
        or str(prepared_projection["parse_status"] or "") not in {"ready", "partial_ready"}
        or int(prepared_projection["section_count"] or 0) <= 0
        or int(prepared_projection["chunk_count"] or 0) <= 0
        or str(prepared_projection["knowledge_lifecycle_status"] or "") != "preparing"
    ):
        raise RuntimeError("import_prepared_projection_incomplete")

    source_lifecycle_version = activate_preparing_source_in_transaction(
        conn,
        source_id=activation_attempt.source_registry_id,
        client_id=normalized_client_id,
        expected_content_hash=activation_attempt.source_content_hash,
    )
    content_reason = str(
        prepared.get("content_search_reason") or "parsed_authoritative_content"
    )
    changed_document = conn.execute(
        """
        UPDATE documents
           SET lifecycle_status='active', is_searchable=1,
               content_search_eligible=1, content_search_reason=?
         WHERE id=? AND client_id=?
           AND lifecycle_status='preparing' AND is_searchable=0
        """,
        (content_reason, normalized_document_id, normalized_client_id),
    ).rowcount
    changed_v2 = conn.execute(
        """
        UPDATE v2_documents
           SET lifecycle_status='active', is_searchable=1,
               content_search_eligible=1, content_search_reason=?, updated_at=?
         WHERE id=? AND document_id=? AND client_id=?
           AND lifecycle_status='preparing' AND is_searchable=0
        """,
        (
            content_reason,
            _now(),
            prepared_v2_id,
            normalized_document_id,
            normalized_client_id,
        ),
    ).rowcount
    if changed_document != 1 or changed_v2 != 1:
        raise RuntimeError("import_projection_activation_conflict")

    conn.execute(
        """
        UPDATE structured_tables
           SET activation_state='active', knowledge_document_id=?, updated_at=?
         WHERE client_id=? AND v2_document_id=? AND activation_state='preparing'
        """,
        (prepared_kd_id, _now(), normalized_client_id, prepared_v2_id),
    )
    _apply_version_chain_in_transaction(
        conn,
        client_id=normalized_client_id,
        document_id=normalized_document_id,
        version_chain_id=version_chain_id,
        version_number=int(expected_version_number),
        predecessor_knowledge_document_id=predecessor_knowledge_document_id,
    )

    predecessor_source_id = prepared_predecessor_source_id
    if predecessor_source_id and predecessor_source_status == "active":
        if not successor_source_id:
            raise RuntimeError("import_version_successor_source_missing")
        supersede_version_in_transaction(
            conn,
            predecessor_source_id,
            successor_source_id,
        )

    record_imported_document_writeback(
        db,
        client_id=normalized_client_id,
        document_id=normalized_document_id,
        title=str(title or ""),
        prepared=dict(prepared),
        refresh_notebook=False,
    )
    target_folder = conn.execute(
        "SELECT id FROM client_folders WHERE client_id=? AND label=?",
        (normalized_client_id, str(primary_category or "其他资料")),
    ).fetchone()
    conn.execute(
        "UPDATE documents SET folder_id=? WHERE id=? AND client_id=?",
        (
            str(target_folder["id"]) if target_folder else None,
            normalized_document_id,
            normalized_client_id,
        ),
    )

    complete_import_activation_commit_in_transaction(
        conn,
        attempt_id=activation_attempt.attempt_id,
    )
    # Resolve through the authority module at call time.  Besides keeping the
    # authority service as the one policy owner, this preserves the existing
    # failure-injection seam used to prove that a rejected final receipt rolls
    # back the entire outer activation transaction before compensation runs.
    receipt = import_activation_authority.require_committed_import_activation(
        db,
        actor_scope=actor_scope,
        client_id=normalized_client_id,
        document_id=normalized_document_id,
        expected_version_number=int(expected_version_number),
        expected_source_registry_id=str(prepared.get("source_registry_id") or ""),
        expected_source_content_hash=str(prepared.get("source_content_hash") or ""),
        expected_predecessor_source_id=str(prepared.get("predecessor_source_id") or ""),
        require_files_published=False,
    )
    source_receipt = conn.execute(
        """
        SELECT lifecycle_version
          FROM source_registry
         WHERE source_id=? AND client_id=? AND status='active' AND content_hash=?
        """,
        (
            activation_attempt.source_registry_id,
            normalized_client_id,
            activation_attempt.source_content_hash,
        ),
    ).fetchone()
    if source_receipt is None:
        raise RuntimeError("document_activation_outbox_source_not_active")
    if int(source_receipt["lifecycle_version"] or 0) != source_lifecycle_version:
        raise RuntimeError("document_activation_source_generation_mismatch")

    enqueue_active_source_sync_in_transaction(
        conn,
        source_id=activation_attempt.source_registry_id,
    )
    root_event_id = register_document_activation_outbox_in_transaction(
        conn,
        attempt=activation_attempt,
        organization_id=str(organization_id or ""),
        sandbox_id=str(sandbox_id or ""),
        project_id="",
        source_lifecycle_version=int(source_receipt["lifecycle_version"] or 0),
        payload={
            "title": str(title or ""),
            "primaryCategory": str(primary_category or "其他资料"),
            "chunkCount": int(prepared.get("chunk_count") or 0),
            "compatCardPath": str(prepared.get("compat_card_path") or ""),
            "managedPath": str(prepared.get("current_human_path") or ""),
            "stagedPath": str(prepared.get("current_human_path") or ""),
            "finalManagedPath": str(prepared.get("final_managed_path") or ""),
            "markdownPath": str(prepared.get("markdown_path") or ""),
            "rawFileHash": str(prepared.get("raw_file_hash") or ""),
        },
    )
    return PreparedDocumentActivationResult(receipt, root_event_id)
