"""Publish document derivatives only after the exact import activation commits."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

from app.services.document_activation_outbox import (
    DOCUMENT_ACTIVATION_BATCH_BRANCHES,
    DocumentActivationOutboxClaim,
    assert_document_activation_claim_authorized,
    cancel_obsolete_document_activation_batch_claim_in_transaction,
    claim_document_activation_outbox,
    claim_next_document_activation_outbox,
    complete_document_activation_outbox_in_transaction,
    require_document_activation_outbox_schema,
    retry_document_activation_outbox,
)


logger = logging.getLogger(__name__)


def _publish_workspace_files(db: Any, claim: DocumentActivationOutboxClaim) -> None:
    import shutil

    from app.services.knowledge_base import append_file_reclass_event
    from app.services.knowledge_v2 import (
        _render_compat_card_markdown,
        _write_managed_text_atomically,
        hash_file_bytes,
    )

    row = db.fetchone(
        """
        SELECT d.title, d.path, vd.managed_path, vd.markdown_content,
               vd.preview_text, vd.visible_category
          FROM documents d
          JOIN v2_documents vd
            ON vd.document_id=d.id AND vd.client_id=d.client_id
         WHERE d.id=? AND d.client_id=? AND vd.id=?
        """,
        (claim.document_id, claim.client_id, claim.v2_document_id),
    )
    if row is None:
        raise RuntimeError("document_activation_workspace_projection_missing")
    staged_path_text = str(
        claim.payload.get("stagedPath") or row["managed_path"] or row["path"] or ""
    ).strip()
    final_path_text = str(claim.payload.get("finalManagedPath") or "").strip()
    raw_file_hash = str(claim.payload.get("rawFileHash") or "").strip()
    if not staged_path_text or not final_path_text or not raw_file_hash:
        raise RuntimeError("document_activation_workspace_payload_incomplete")
    staged_path = Path(staged_path_text)
    final_path = Path(final_path_text)
    if final_path.exists():
        if hash_file_bytes(final_path) != raw_file_hash:
            raise RuntimeError("document_activation_workspace_target_conflict")
    else:
        if not staged_path.exists() or hash_file_bytes(staged_path) != raw_file_hash:
            raise RuntimeError("document_activation_staged_file_missing_or_changed")
        final_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staged_path), str(final_path))
        if hash_file_bytes(final_path) != raw_file_hash:
            raise RuntimeError("document_activation_workspace_copy_verification_failed")

    section_rows = db.fetchall(
        "SELECT title, content FROM v2_sections WHERE v2_document_id=? ORDER BY section_index",
        (claim.v2_document_id,),
    )
    sections = [
        {"title": str(section["title"] or ""), "text": str(section["content"] or "")}
        for section in section_rows
    ]
    compat_path_text = str(claim.payload.get("compatCardPath") or "").strip()
    markdown_path_text = str(claim.payload.get("markdownPath") or "").strip()
    if not compat_path_text or not markdown_path_text:
        raise RuntimeError("document_activation_derivative_path_missing")
    compat_path = Path(compat_path_text)
    markdown_path = Path(markdown_path_text)
    _write_managed_text_atomically(
        compat_path,
        _render_compat_card_markdown(
            str(row["title"] or ""),
            str(row["visible_category"] or ""),
            str(row["preview_text"] or ""),
            sections,
        ),
    )
    _write_managed_text_atomically(
        markdown_path,
        str(row["markdown_content"] or ""),
    )
    timestamp = datetime.now(timezone.utc).isoformat()
    db.execute(
        "UPDATE documents SET path=? WHERE id=? AND client_id=?",
        (str(final_path), claim.document_id, claim.client_id),
    )
    db.execute(
        "UPDATE v2_documents SET managed_path=?, markdown_path=?, updated_at=? "
        "WHERE id=? AND document_id=? AND client_id=?",
        (
            str(final_path),
            str(markdown_path),
            timestamp,
            claim.v2_document_id,
            claim.document_id,
            claim.client_id,
        ),
    )
    db.execute(
        "UPDATE knowledge_documents SET current_human_path=?, normalized_path=?, updated_at=? "
        "WHERE id=? AND document_id=? AND client_id=?",
        (
            str(final_path),
            str(final_path),
            timestamp,
            claim.knowledge_document_id,
            claim.document_id,
            claim.client_id,
        ),
    )
    existing_event = db.fetchone(
        """
        SELECT id FROM file_reclass_events
         WHERE knowledge_document_id=? AND to_path=? AND to_category=?
         LIMIT 1
        """,
        (claim.knowledge_document_id, str(final_path), str(row["visible_category"] or "")),
    )
    if existing_event is None:
        append_file_reclass_event(
            db,
            knowledge_document_id=claim.knowledge_document_id,
            from_path=str(staged_path),
            to_path=str(final_path),
            from_category=None,
            to_category=str(row["visible_category"] or ""),
            reason="activation_committed",
            confidence=1.0,
            created_at=timestamp,
        )


def _publish_facts(db: Any, claim: DocumentActivationOutboxClaim) -> None:
    from app.services.contradiction_detector import persist_chunk_facts
    from app.services.entity_extractor import extract_entities_from_chunk
    from app.services.entity_store import persist_chunk_entities
    from app.services.fact_extractor import extract_facts_from_chunk
    from app.services.relation_extractor import extract_relations_from_chunk
    from app.services.relation_store import persist_chunk_relations

    chunks = db.fetchall(
        "SELECT id, content FROM v2_chunks WHERE v2_document_id=? ORDER BY chunk_index, id",
        (claim.v2_document_id,),
    )
    now = datetime.now(timezone.utc).isoformat()
    for chunk in chunks:
        content = str(chunk["content"] or "")
        entities = extract_entities_from_chunk(content)
        if entities:
            persist_chunk_entities(
                db.conn,
                client_id=claim.client_id,
                v2_document_id=claim.v2_document_id,
                v2_chunk_id=str(chunk["id"]),
                extracted=entities,
                now=now,
            )
        relations = extract_relations_from_chunk(content)
        if relations:
            persist_chunk_relations(
                db.conn,
                client_id=claim.client_id,
                v2_document_id=claim.v2_document_id,
                v2_chunk_id=str(chunk["id"]),
                extracted=relations,
                now=now,
            )
        facts = extract_facts_from_chunk(content)
        if facts:
            persist_chunk_facts(
                db.conn,
                client_id=claim.client_id,
                v2_document_id=claim.v2_document_id,
                v2_chunk_id=str(chunk["id"]),
                facts=facts,
                now=now,
            )


def _publish_search_master(db: Any, data_dir: Path, claim: DocumentActivationOutboxClaim) -> None:
    from app.services.knowledge_base import (
        upsert_master_index_fts_entry,
        upsert_master_index_record,
    )

    row = db.fetchone(
        """
        SELECT vd.file_name, vd.kind, vd.visible_category, vd.managed_path,
               vd.markdown_content, vd.preview_text, d.excerpt, d.title
          FROM v2_documents vd
          JOIN documents d ON d.id=vd.document_id AND d.client_id=vd.client_id
         WHERE vd.id=? AND vd.document_id=? AND vd.client_id=?
        """,
        (claim.v2_document_id, claim.document_id, claim.client_id),
    )
    if row is None:
        raise RuntimeError("document_activation_search_projection_missing")
    title = str(claim.payload.get("title") or row["file_name"] or row["title"] or "")
    category = str(claim.payload.get("primaryCategory") or row["visible_category"] or "其他资料")
    retrieval_text = str(row["excerpt"] or row["preview_text"] or row["markdown_content"] or "")
    searchable = str(row["markdown_content"] or retrieval_text or title)
    source_path = str(claim.payload.get("managedPath") or row["managed_path"] or "")
    card_path = str(claim.payload.get("compatCardPath") or "")
    surrogate_id = f"ks_instant_{claim.document_id}"
    timestamp = datetime.now(timezone.utc).isoformat()
    db.execute(
        """
        INSERT INTO knowledge_surrogates(
            id, knowledge_document_id, client_id, source_type, title, folder_category,
            surrogate_md_path, overview_summary, retrieval_summary, document_role,
            core_questions_json, query_hints_json, distinct_findings_json, entities_json,
            time_markers_json, source_links_json, created_at, updated_at
        ) VALUES(?, ?, ?, 'v2_instant', ?, ?, ?, ?, ?, ?, '[]', '[]', '[]', '[]', '[]', '[]', ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            knowledge_document_id=excluded.knowledge_document_id,
            client_id=excluded.client_id,
            title=excluded.title,
            folder_category=excluded.folder_category,
            surrogate_md_path=excluded.surrogate_md_path,
            overview_summary=excluded.overview_summary,
            retrieval_summary=excluded.retrieval_summary,
            document_role=excluded.document_role,
            updated_at=excluded.updated_at
        """,
        (
            surrogate_id,
            claim.knowledge_document_id,
            claim.client_id,
            title,
            category,
            card_path,
            retrieval_text[:300],
            retrieval_text,
            str(row["kind"] or ""),
            timestamp,
            timestamp,
        ),
    )
    upsert_master_index_record(
        db,
        data_dir=data_dir,
        entry_id=claim.v2_document_id,
        client_id=claim.client_id,
        surrogate_id=surrogate_id,
        title=title,
        folder_category=category,
        document_role=str(row["kind"] or ""),
        retrieval_summary=retrieval_text,
        searchable_text=searchable,
        source_path=source_path,
        surrogate_md_path=card_path,
        timestamp=timestamp,
        sync_after=False,
    )
    # The JSON snapshot and aggregate folder counters are rebuildable batch
    # artifacts. FTS is live, so update only this exact committed document in
    # the same transaction as its master row and outbox receipt.
    upsert_master_index_fts_entry(
        db,
        client_id=claim.client_id,
        entry_id=claim.v2_document_id,
    )


def _publish_branch_effect(
    db: Any,
    *,
    data_dir: Path,
    ai_service: Any,
    broadcast_dispatcher: Any,
    claim: DocumentActivationOutboxClaim,
) -> None:
    from app.services.knowledge_v2 import (
        fanout_contradictions_to_judgment_impact,
        fanout_document_to_client_profile,
        fanout_document_to_event_lines,
        fanout_document_to_strategic_thoughts,
    )

    title = str(claim.payload.get("title") or "")
    category = str(claim.payload.get("primaryCategory") or "")
    chunk_count = int(claim.payload.get("chunkCount") or 0)
    if claim.branch == "workspace_files_publish":
        _publish_workspace_files(db, claim)
    elif claim.branch == "fact_publish_and_contradiction":
        _publish_facts(db, claim)
    elif claim.branch == "local_inference_route":
        from app.services.task_runners.router import route_document_for_local_inference

        route_document_for_local_inference(db, claim.v2_document_id)
    elif claim.branch == "search_master_index":
        _publish_search_master(db, data_dir, claim)
    elif claim.branch == "event_line_link":
        doc = db.fetchone(
            "SELECT created_at, owner_user_id FROM documents WHERE id=? AND client_id=?",
            (claim.document_id, claim.client_id),
        )
        fanout_document_to_event_lines(
            db,
            client_id=claim.client_id,
            v2_document_id=claim.v2_document_id,
            document_id=claim.document_id,
            file_name=title,
            created_at=str(doc["created_at"] if doc is not None else datetime.now(timezone.utc).isoformat()),
            viewer_user_id=str(doc["owner_user_id"] if doc is not None else ""),
        )
    elif claim.branch == "strategic_refresh_signal":
        fanout_document_to_strategic_thoughts(db, claim.client_id, claim.v2_document_id, title)
    elif claim.branch == "judgment_reevaluation":
        fanout_contradictions_to_judgment_impact(db, claim.client_id, claim.v2_document_id)
    elif claim.branch == "client_profile_review":
        fanout_document_to_client_profile(
            db, claim.client_id, claim.v2_document_id, title, chunk_count, category
        )
    elif claim.branch == "glossary_extract":
        raise RuntimeError("document_activation_batch_branch_forbidden")
    elif claim.branch == "narrative_invalidate":
        timestamp = datetime.now(timezone.utc).isoformat()
        db.execute(
            """
            INSERT INTO narrative_stale_signals(client_id, marked_at, last_doc_title, reason)
            VALUES(?, ?, ?, 'document_activated')
            ON CONFLICT(client_id) DO UPDATE SET
                marked_at=excluded.marked_at,
                last_doc_title=excluded.last_doc_title,
                reason=excluded.reason
            """,
            (claim.client_id, timestamp, title[:200]),
        )
    elif claim.branch == "unified_broadcast":
        raise RuntimeError("document_activation_batch_branch_forbidden")
    else:
        raise RuntimeError("document_activation_outbox_unknown_branch")


def publish_document_activation_claim(
    db: Any,
    *,
    data_dir: Path,
    ai_service: Any,
    broadcast_dispatcher: Any,
    claim: DocumentActivationOutboxClaim,
) -> bool:
    """Publish one branch and its completion receipt in one DB transaction."""

    # A rolling upgrade can hand us a claim created by the old per-document
    # design.  Retire it before entering the branch publisher so slow glossary
    # or broadcast network calls can never execute under this transaction.
    if claim.branch in DOCUMENT_ACTIVATION_BATCH_BRANCHES:
        return bool(
            db.run_in_transaction(
                lambda conn: cancel_obsolete_document_activation_batch_claim_in_transaction(
                    conn, claim
                ),
                mode="IMMEDIATE",
            )
        )

    try:
        def publish(conn: Any) -> bool:
            assert_document_activation_claim_authorized(db, claim)
            _publish_branch_effect(
                db,
                data_dir=data_dir,
                ai_service=ai_service,
                broadcast_dispatcher=broadcast_dispatcher,
                claim=claim,
            )
            if not complete_document_activation_outbox_in_transaction(conn, claim):
                raise RuntimeError("document_activation_outbox_completion_rejected")
            return True

        published = bool(db.run_in_transaction(publish, mode="IMMEDIATE"))
    except BaseException as exc:
        logger.exception(
            "document activation branch failed outbox=%s branch=%s",
            claim.outbox_id,
            claim.branch,
        )
        if claim.branch == "workspace_files_publish":
            try:
                from app.services.document_activation_publication_failure import (
                    compensate_workspace_file_publication_failure,
                )

                compensate_workspace_file_publication_failure(
                    db,
                    data_dir=data_dir,
                    claim=claim,
                    reason=f"{exc.__class__.__name__}: {exc}",
                )
                return False
            except BaseException:
                logger.exception(
                    "document activation publication compensation failed "
                    "outbox=%s import=%s",
                    claim.outbox_id,
                    claim.import_id,
                )
        retry_document_activation_outbox(db, claim, error=f"{exc.__class__.__name__}: {exc}")
        return False

    if not published:
        return False

    # Everything below is a post-commit coordination probe.  The exact branch
    # receipt is already durable, so a later batch that is simply not ready (or
    # a coordination defect) must never rewrite the successful branch as a
    # publication failure.
    if claim.branch == "workspace_files_publish":
        try:
            # imported_count is a public availability receipt, not a count of
            # rows merely committed to the database.  Reconcile only after the
            # exact raw file and its derivatives have been durably published.
            from app.services.import_terminal_recovery import (
                reconcile_import_terminal_state,
            )

            reconcile_import_terminal_state(
                db,
                import_id=claim.import_id,
                timestamp=datetime.now(timezone.utc).isoformat(),
                finalize=False,
            )
        except BaseException:
            logger.exception(
                "document activation terminal reconcile failed after commit "
                "outbox=%s import=%s",
                claim.outbox_id,
                claim.import_id,
            )

    try:
        from app.services.import_batch_derivation import (
            try_register_import_batch_derivation_root,
        )

        try_register_import_batch_derivation_root(
            db,
            organization_id=claim.organization_id,
            sandbox_id=claim.sandbox_id,
            client_id=claim.client_id,
            import_id=claim.import_id,
        )
    except BaseException:
        logger.exception(
            "import batch derivation root probe failed after branch commit "
            "outbox=%s import=%s",
            claim.outbox_id,
            claim.import_id,
        )
    return True


def drain_document_activation_outbox_for_document(
    db: Any,
    *,
    data_dir: Path,
    ai_service: Any,
    broadcast_dispatcher: Any,
    import_id: str,
    document_id: str,
    lease_owner: str,
) -> dict[str, int]:
    completed = 0
    failed = 0
    rows = db.fetchall(
        """
        SELECT outbox_id FROM document_activation_outbox
         WHERE import_id=? AND document_id=? AND state IN ('pending','retry')
         ORDER BY branch_order, outbox_id
        """,
        (str(import_id or ""), str(document_id or "")),
    )
    for row in rows:
        claim = claim_document_activation_outbox(
            db,
            outbox_id=str(row["outbox_id"]),
            lease_owner=lease_owner,
        )
        if claim is None:
            failed += 1
            break
        if not publish_document_activation_claim(
            db,
            data_dir=data_dir,
            ai_service=ai_service,
            broadcast_dispatcher=broadcast_dispatcher,
            claim=claim,
        ):
            failed += 1
            break
        completed += 1
    return {"completed": completed, "failed": failed}


def document_activation_outbox_worker_loop(
    db: Any,
    *,
    data_dir: Path,
    ai_service: Any,
    broadcast_dispatcher: Any,
    stop_event: Event,
    poll_seconds: float = 0.5,
) -> None:
    """Continuously resume committed post-activation work after restarts.

    The import request's eager drain is only a latency optimization.  This
    durable consumer is the availability guarantee for crashes after the
    activation transaction commits and for retry rows whose backoff expires
    after the request worker has moved on.
    """

    require_document_activation_outbox_schema(db)
    lease_owner = f"document-activation:{os.getpid()}:{uuid4().hex[:12]}"
    while not stop_event.is_set():
        try:
            claim = claim_next_document_activation_outbox(
                db,
                lease_owner=lease_owner,
            )
            if claim is None:
                stop_event.wait(timeout=max(0.05, float(poll_seconds)))
                continue
            publish_document_activation_claim(
                db,
                data_dir=data_dir,
                ai_service=ai_service,
                broadcast_dispatcher=broadcast_dispatcher,
                claim=claim,
            )
        except Exception:  # noqa: BLE001
            logger.exception("document activation outbox worker iteration failed")
            stop_event.wait(timeout=max(0.25, float(poll_seconds)))


__all__ = [
    "document_activation_outbox_worker_loop",
    "drain_document_activation_outbox_for_document",
    "publish_document_activation_claim",
]
