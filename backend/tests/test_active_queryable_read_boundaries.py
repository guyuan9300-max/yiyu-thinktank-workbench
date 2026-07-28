"""P0 read boundaries must all consume the same active/queryable receipt."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.db import Database
from app.services import analysis_context
from app.services.analysis_context import build_task_page_context_pack
from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)
from app.services.data_center_access import (
    DataCenterAccessContext,
    active_queryable_document_allowlist,
)
from app.services.sandbox_registry import (
    DEFAULT_LOCAL_SANDBOX_ID,
    ensure_sandbox_registry,
)
from app.services.knowledge_v2 import fetch_document_cards, retrieve_knowledge_bundle
from app.services.company_brain_context_builder import build_company_brain_context
from app.services.document_activation_outbox import (
    ensure_document_activation_outbox_schema,
)
from app.services.import_activation_attempts import (
    ensure_import_activation_attempt_schema,
)
from app.services.source_registry_store import (
    business_projection_source_is_readable,
    register_source,
)
from app.services.memory_foundation import refresh_event_line_memory_snapshot
from app.services.task_context_brief_engine import (
    build_task_context_brief_material_pack,
)
from app.services.workspace_answer_safety import (
    project_workspace_answer_public_payload,
)
from app.services.workspace_answer_source_authority import (
    SOURCE_EVIDENCE_INVALIDATED,
    workspace_answer_source_failure,
)


NOW = "2026-07-21T00:00:00+00:00"
CLIENT_ID = "client_read_boundary"
DOCUMENT_ID = "doc_read_boundary"
V2_DOCUMENT_ID = "v2doc_read_boundary"
KNOWLEDGE_DOCUMENT_ID = "kd_read_boundary"
SOURCE_SECRET = "已撤销资料绝不能泄漏的战略预算"
PATH_SECRET = "/private/customer/已撤销战略预算.docx"


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "app.db")
    ensure_sandbox_registry(db)
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '读取门禁客户', '', '公益', '机构', '', '推进中', ?, ?)
        """,
        (CLIENT_ID, DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
    )
    return db


def _access_context() -> DataCenterAccessContext:
    return DataCenterAccessContext(
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        viewer_user_id="fixture-user",
        role="admin",
    )


def _actor_scope() -> dict[str, str]:
    return {
        "actor_id": "fixture-user",
        "organization_id": "",
        "sandbox_id": DEFAULT_LOCAL_SANDBOX_ID,
        "client_id": CLIENT_ID,
    }


def test_explicit_empty_document_candidates_do_not_widen_to_full_authority_scan() -> None:
    class QueryMustNotRun:
        def fetchall(self, query: str, params: tuple = ()) -> list[object]:
            raise AssertionError(f"explicit empty candidates unexpectedly queried: {query}")

    allowed, receipts = active_queryable_document_allowlist(
        QueryMustNotRun(),
        client_id=CLIENT_ID,
        context=_access_context(),
        document_references=[],
    )

    assert allowed == []
    assert receipts == {}


def _seed_complete_document(db: Database, tmp_path: Path) -> str:
    managed_path = tmp_path / "managed" / "read-boundary.md"
    managed_path.parent.mkdir(parents=True, exist_ok=True)
    managed_path.write_text(SOURCE_SECRET, encoding="utf-8")
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, original_source_path, kind, source,
            excerpt, tags_json, created_at, organization_id, visibility_scope,
            content_domain, lifecycle_status, is_searchable,
            content_search_eligible, owner_user_id
        ) VALUES(?, ?, ?, ?, ?, 'markdown', 'managed', ?, '[]', ?, '',
                 'project_public', 'work', 'active', 1, 1, '')
        """,
        (
            DOCUMENT_ID,
            CLIENT_ID,
            SOURCE_SECRET,
            str(managed_path),
            str(managed_path),
            SOURCE_SECRET,
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path,
            markdown_path, file_name, kind, parse_status, preview_text,
            doc_index_text, content_hash, markdown_content,
            classification_confidence, section_count, chunk_count,
            imported_at, updated_at, organization_id, visibility_scope,
            content_domain, lifecycle_status, is_searchable,
            content_search_eligible, owner_user_id
        ) VALUES(?, ?, ?, ?, ?, ?, 'read-boundary.md', 'markdown', 'ready',
                 ?, ?, 'read-boundary-hash', ?, 1.0, 1, 1, ?, ?, '',
                 'project_public', 'work', 'active', 1, 1, '')
        """,
        (
            V2_DOCUMENT_ID,
            CLIENT_ID,
            DOCUMENT_ID,
            str(managed_path),
            str(managed_path),
            str(managed_path),
            SOURCE_SECRET,
            SOURCE_SECRET,
            SOURCE_SECRET,
            NOW,
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO knowledge_documents(
            id, client_id, document_id, doc_uid, original_path, kind,
            primary_category, secondary_category, classification_confidence,
            needs_review, dedup_status, vector_status, version, binary_hash,
            normalized_hash, created_at, updated_at, lifecycle_status,
            version_chain_id, version_number
        ) VALUES(?, ?, ?, 'uid_read_boundary', ?, 'markdown', '客户原始资料',
                 '测试资料', 1.0, 0, 'unique', 'chunk_indexed', 1,
                 'read-boundary-hash', 'read-boundary-hash', ?, ?,
                 'current', ?, 1)
        """,
        (
            KNOWLEDGE_DOCUMENT_ID,
            CLIENT_ID,
            DOCUMENT_ID,
            str(managed_path),
            NOW,
            NOW,
            KNOWLEDGE_DOCUMENT_ID,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_sections(
            id, v2_document_id, section_index, title, content,
            searchable_text, char_count, created_at
        ) VALUES('section_read_boundary', ?, 0, '测试章节', ?, ?, ?, ?)
        """,
        (V2_DOCUMENT_ID, SOURCE_SECRET, SOURCE_SECRET, len(SOURCE_SECRET), NOW),
    )
    db.execute(
        """
        INSERT INTO v2_chunks(
            id, v2_document_id, v2_section_id, chunk_index, section_label,
            content, searchable_text, char_count, created_at
        ) VALUES('chunk_read_boundary', ?, 'section_read_boundary', 0,
                 '测试章节', ?, ?, ?, ?)
        """,
        (V2_DOCUMENT_ID, SOURCE_SECRET, SOURCE_SECRET, len(SOURCE_SECRET), NOW),
    )
    db.execute(
        """
        INSERT INTO legacy_document_authority_allowlist(
            document_id, client_id, contract_version, reason,
            approved_by, approved_at
        ) VALUES(?, ?, 'legacy-active-queryable-v1',
                 'test_fixture_reconciled', 'test-suite', ?)
        """,
        (DOCUMENT_ID, CLIENT_ID, NOW),
    )
    return register_source(
        db,
        source_type="client_internal_doc",
        source_channel="local_workspace",
        source_owner="fixture-user",
        client_id=CLIENT_ID,
        project_id="",
        user_id="fixture-user",
        org_id="",
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        cloud_instance_id="",
        content=SOURCE_SECRET,
        source_role="client_owned",
        raw_reference=V2_DOCUMENT_ID,
    )


def _revoke_only_the_authoritative_source(db: Database, source_id: str) -> None:
    """Deliberately leave all cached projections green to reproduce the P0 split."""

    db.execute(
        "UPDATE source_registry SET status='revoked', lifecycle_version=lifecycle_version+1 "
        "WHERE source_id=?",
        (source_id,),
    )


def _duplicate_source_registry_row(
    db: Database,
    source_id: str,
    *,
    duplicate_source_id: str,
    **overrides: object,
) -> None:
    source_row = db.fetchone(
        "SELECT * FROM source_registry WHERE source_id=?",
        (source_id,),
    )
    assert source_row is not None
    source = dict(source_row)
    columns = [str(row["name"]) for row in db.fetchall("PRAGMA table_info(source_registry)")]
    values = []
    for column in columns:
        if column == "source_id":
            values.append(duplicate_source_id)
        elif column in overrides:
            values.append(overrides[column])
        else:
            values.append(source.get(column))
    db.execute(
        f"INSERT INTO source_registry({','.join(columns)}) "
        f"VALUES({','.join('?' for _ in columns)})",
        tuple(values),
    )


def _seed_committed_import_receipt(db: Database, source_id: str) -> None:
    """Create one internally consistent public-read receipt for negative tests."""

    aligned_hash = "aligned-read-boundary-hash"
    db.execute(
        "UPDATE source_registry SET content_hash=? WHERE source_id=?",
        (aligned_hash, source_id),
    )
    db.execute(
        "UPDATE v2_documents SET content_hash=? WHERE id=?",
        (aligned_hash, V2_DOCUMENT_ID),
    )
    db.execute(
        "UPDATE knowledge_documents SET binary_hash=?, normalized_hash=? WHERE id=?",
        (aligned_hash, aligned_hash, KNOWLEDGE_DOCUMENT_ID),
    )
    ensure_import_activation_attempt_schema(db)
    ensure_document_activation_outbox_schema(db)
    db.execute(
        """
        INSERT INTO import_activation_attempts(
            attempt_id, import_id, client_id, document_id, organization_id,
            sandbox_id, actor_id, generation, state, source_registry_id,
            v2_document_id, knowledge_document_id, source_content_hash,
            predecessor_source_id, created_at, updated_at, committed_at
        ) VALUES(
            'attempt_negative_boundary', 'import_negative_boundary', ?, ?, '', ?,
            'fixture-user', 1, 'committed', ?, ?, ?, ?, '', ?, ?, ?
        )
        """,
        (
            CLIENT_ID,
            DOCUMENT_ID,
            DEFAULT_LOCAL_SANDBOX_ID,
            source_id,
            V2_DOCUMENT_ID,
            KNOWLEDGE_DOCUMENT_ID,
            aligned_hash,
            NOW,
            NOW,
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO document_activation_outbox(
            outbox_id, root_event_id, branch, branch_order, attempt_id,
            activation_generation, import_id, organization_id, sandbox_id,
            client_id, project_id, document_id, v2_document_id,
            knowledge_document_id, source_registry_id, source_content_hash,
            source_lifecycle_version, payload_json, state, created_at, completed_at
        ) VALUES(
            'outbox_negative_boundary', 'root_negative_boundary',
            'workspace_files_publish', 0, 'attempt_negative_boundary', 1,
            'import_negative_boundary', '', ?, ?, '', ?, ?, ?, ?, ?, 1,
            '{}', 'completed', ?, ?
        )
        """,
        (
            DEFAULT_LOCAL_SANDBOX_ID,
            CLIENT_ID,
            DOCUMENT_ID,
            V2_DOCUMENT_ID,
            KNOWLEDGE_DOCUMENT_ID,
            source_id,
            aligned_hash,
            NOW,
            NOW,
        ),
    )


def test_shared_allowlist_denies_revoked_source_even_when_all_projections_stay_green(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)

    allowed, receipts = active_queryable_document_allowlist(
        db,
        client_id=CLIENT_ID,
        context=_access_context(),
        document_references=[DOCUMENT_ID, V2_DOCUMENT_ID, KNOWLEDGE_DOCUMENT_ID],
    )
    assert allowed == [DOCUMENT_ID]
    assert receipts[DOCUMENT_ID].contract == "active-queryable-receipt-v2"
    assert receipts[DOCUMENT_ID].source_versions == {source_id: 1}

    _revoke_only_the_authoritative_source(db, source_id)

    assert db.fetchone(
        "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
        (DOCUMENT_ID,),
    )[:] == ("active", 1)
    assert db.fetchone(
        "SELECT lifecycle_status, vector_status FROM knowledge_documents WHERE id=?",
        (KNOWLEDGE_DOCUMENT_ID,),
    )[:] == ("current", "chunk_indexed")
    denied, denied_receipts = active_queryable_document_allowlist(
        db,
        client_id=CLIENT_ID,
        context=_access_context(),
    )
    assert denied == []
    assert denied_receipts == {}


def test_public_knowledge_retrieval_enforces_authority_inside_the_service(
    tmp_path: Path,
) -> None:
    """A caller cannot revive revoked data by omitting or widening its allowlist."""

    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)

    active_bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        CLIENT_ID,
        SOURCE_SECRET,
        access_context=_access_context(),
    )
    assert active_bundle.citations
    assert SOURCE_SECRET in active_bundle.context_text

    _revoke_only_the_authoritative_source(db, source_id)

    revoked_bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        CLIENT_ID,
        SOURCE_SECRET,
        access_context=_access_context(),
        allowed_document_ids=[DOCUMENT_ID],
    )
    assert revoked_bundle.citations == []
    assert revoked_bundle.context_text == ""
    assert SOURCE_SECRET not in json.dumps(
        revoked_bundle.retrieval_summary,
        ensure_ascii=False,
    )


def test_document_cards_reauthorize_before_exposing_summary_or_path(tmp_path: Path) -> None:
    """Client DNA and workspace summaries must not consume a stale card."""

    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)

    active_cards = fetch_document_cards(
        db,
        CLIENT_ID,
        data_dir=tmp_path,
        access_context=_access_context(),
    )
    assert len(active_cards) == 1
    assert active_cards[0]["documentId"] == DOCUMENT_ID
    assert SOURCE_SECRET in str(active_cards[0]["summary"])

    _revoke_only_the_authoritative_source(db, source_id)

    revoked_cards = fetch_document_cards(
        db,
        CLIENT_ID,
        data_dir=tmp_path,
        access_context=_access_context(),
    )
    assert revoked_cards == []
    serialized = json.dumps(revoked_cards, ensure_ascii=False)
    assert SOURCE_SECRET not in serialized
    assert PATH_SECRET not in serialized


def test_public_reads_wait_for_the_persisted_workspace_file_receipt(
    tmp_path: Path,
) -> None:
    """A committed database projection is still private until its file is published."""

    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)
    db.execute(
        "UPDATE source_registry SET content_hash='read-boundary-hash' WHERE source_id=?",
        (source_id,),
    )
    ensure_import_activation_attempt_schema(db)
    ensure_document_activation_outbox_schema(db)
    db.execute(
        """
        INSERT INTO import_activation_attempts(
            attempt_id, import_id, client_id, document_id, organization_id,
            sandbox_id, actor_id, generation, state, source_registry_id,
            v2_document_id, knowledge_document_id, source_content_hash,
            predecessor_source_id, created_at, updated_at, committed_at
        ) VALUES(
            'attempt_read_boundary', 'import_read_boundary', ?, ?, '', ?,
            'fixture-user', 1, 'committed', ?, ?, ?, 'read-boundary-hash', '',
            ?, ?, ?
        )
        """,
        (
            CLIENT_ID,
            DOCUMENT_ID,
            DEFAULT_LOCAL_SANDBOX_ID,
            source_id,
            V2_DOCUMENT_ID,
            KNOWLEDGE_DOCUMENT_ID,
            NOW,
            NOW,
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO document_activation_outbox(
            outbox_id, root_event_id, branch, branch_order, attempt_id,
            activation_generation, import_id, organization_id, sandbox_id,
            client_id, project_id, document_id, v2_document_id,
            knowledge_document_id, source_registry_id, source_content_hash,
            source_lifecycle_version, payload_json, state, created_at
        ) VALUES(
            'outbox_read_boundary', 'root_read_boundary',
            'workspace_files_publish', 0, 'attempt_read_boundary', 1,
            'import_read_boundary', '', ?, ?, '', ?, ?, ?, ?,
            'read-boundary-hash', 1, '{}', 'pending', ?
        )
        """,
        (
            DEFAULT_LOCAL_SANDBOX_ID,
            CLIENT_ID,
            DOCUMENT_ID,
            V2_DOCUMENT_ID,
            KNOWLEDGE_DOCUMENT_ID,
            source_id,
            NOW,
        ),
    )

    blocked, _ = active_queryable_document_allowlist(
        db,
        client_id=CLIENT_ID,
        context=_access_context(),
    )
    assert blocked == []
    blocked_bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        CLIENT_ID,
        SOURCE_SECRET,
        access_context=_access_context(),
    )
    assert blocked_bundle.citations == []

    db.execute(
        """
        UPDATE document_activation_outbox
           SET state='completed', completed_at=?
         WHERE outbox_id='outbox_read_boundary'
        """,
        (NOW,),
    )
    published, _ = active_queryable_document_allowlist(
        db,
        client_id=CLIENT_ID,
        context=_access_context(),
    )
    assert published == [DOCUMENT_ID]
    published_bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        CLIENT_ID,
        SOURCE_SECRET,
        access_context=_access_context(),
    )
    assert published_bundle.citations
    assert SOURCE_SECRET in published_bundle.context_text


def test_unrelated_compensated_attempt_cannot_hide_a_revoked_current_source(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)
    revoked_source_id = "src_revoked_current_boundary"
    _duplicate_source_registry_row(
        db,
        source_id,
        duplicate_source_id=revoked_source_id,
        status="revoked",
        lifecycle_version=9,
        content_hash="revoked-current-hash",
        version_id="revoked-current-version",
        prev_version_id="",
    )

    with pytest.raises(ActiveQueryableError) as before_unrelated_attempt:
        require_active_queryable_document(
            db,
            actor_scope=_actor_scope(),
            client_id=CLIENT_ID,
            document_id=DOCUMENT_ID,
        )
    assert before_unrelated_attempt.value.code == "active_queryable_source_inactive"

    ensure_import_activation_attempt_schema(db)
    db.execute(
        """
        INSERT INTO import_activation_attempts(
            attempt_id, import_id, client_id, document_id, organization_id,
            sandbox_id, actor_id, generation, state, source_registry_id,
            v2_document_id, knowledge_document_id, source_content_hash,
            predecessor_source_id, failure_reason, created_at, updated_at,
            compensated_at
        ) VALUES(
            'attempt_unrelated_compensation', 'import_unrelated_compensation',
            'client_other', 'doc_other', 'org_other', 'sbx_other', 'actor_other',
            1, 'compensated', ?, 'v2_other', 'kd_other', 'hash_other', '',
            'unrelated failure', ?, ?, ?
        )
        """,
        (revoked_source_id, NOW, NOW, NOW),
    )

    with pytest.raises(ActiveQueryableError) as after_unrelated_attempt:
        require_active_queryable_document(
            db,
            actor_scope=_actor_scope(),
            client_id=CLIENT_ID,
            document_id=DOCUMENT_ID,
        )
    assert after_unrelated_attempt.value.code == "active_queryable_source_inactive"


@pytest.mark.parametrize(
    ("ledger_table", "scope_column", "foreign_value"),
    (
        ("import_activation_attempts", "organization_id", "org_other"),
        ("import_activation_attempts", "sandbox_id", "sbx_other"),
        ("document_activation_outbox", "organization_id", "org_other"),
        ("document_activation_outbox", "sandbox_id", "sbx_other"),
    ),
)
def test_import_and_file_receipts_must_share_the_readers_scope(
    tmp_path: Path,
    ledger_table: str,
    scope_column: str,
    foreign_value: str,
) -> None:
    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)
    _seed_committed_import_receipt(db, source_id)
    require_active_queryable_document(
        db,
        actor_scope=_actor_scope(),
        client_id=CLIENT_ID,
        document_id=DOCUMENT_ID,
    )

    db.execute(
        f"UPDATE {ledger_table} SET {scope_column}=?",
        (foreign_value,),
    )

    with pytest.raises(ActiveQueryableError):
        require_active_queryable_document(
            db,
            actor_scope=_actor_scope(),
            client_id=CLIENT_ID,
            document_id=DOCUMENT_ID,
        )


@pytest.mark.parametrize(
    ("ledger_table", "hash_column"),
    (
        ("source_registry", "content_hash"),
        ("import_activation_attempts", "source_content_hash"),
        ("document_activation_outbox", "source_content_hash"),
        ("v2_documents", "content_hash"),
    ),
)
def test_active_queryable_receipt_rejects_hash_drift_across_every_projection(
    tmp_path: Path,
    ledger_table: str,
    hash_column: str,
) -> None:
    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)
    _seed_committed_import_receipt(db, source_id)
    require_active_queryable_document(
        db,
        actor_scope=_actor_scope(),
        client_id=CLIENT_ID,
        document_id=DOCUMENT_ID,
    )

    db.execute(
        f"UPDATE {ledger_table} SET {hash_column}='tampered-hash'",
    )

    with pytest.raises(ActiveQueryableError):
        require_active_queryable_document(
            db,
            actor_scope=_actor_scope(),
            client_id=CLIENT_ID,
            document_id=DOCUMENT_ID,
        )


def test_managed_import_without_activation_receipt_fails_closed(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _seed_complete_document(db, tmp_path)
    ensure_import_activation_attempt_schema(db)
    ensure_document_activation_outbox_schema(db)
    db.execute(
        """
        INSERT INTO imports(
            id, client_id, source_path, mode, status,
            imported_count, skipped_count, created_at
        ) VALUES('missing-import-receipt', ?, ?, 'folder', 'completed', 1, 0, ?)
        """,
        (CLIENT_ID, str(tmp_path / "managed"), NOW),
    )
    db.execute(
        "UPDATE knowledge_documents SET import_batch_id='missing-import-receipt' "
        "WHERE id=?",
        (KNOWLEDGE_DOCUMENT_ID,),
    )

    allowed, _ = active_queryable_document_allowlist(
        db,
        client_id=CLIENT_ID,
        context=_access_context(),
    )
    assert allowed == []
    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        CLIENT_ID,
        SOURCE_SECRET,
        access_context=_access_context(),
    )
    assert bundle.citations == []
    assert bundle.context_text == ""


def test_missing_receipt_with_empty_batch_cannot_masquerade_as_legacy(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _seed_complete_document(db, tmp_path)
    db.execute(
        "DELETE FROM legacy_document_authority_allowlist WHERE document_id=?",
        (DOCUMENT_ID,),
    )

    allowed, receipts = active_queryable_document_allowlist(
        db,
        client_id=CLIENT_ID,
        context=_access_context(),
    )
    assert allowed == []
    assert receipts == {}


def test_import_attempt_without_file_receipt_infrastructure_fails_closed(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)
    db.execute(
        "DELETE FROM legacy_document_authority_allowlist WHERE document_id=?",
        (DOCUMENT_ID,),
    )
    ensure_import_activation_attempt_schema(db)
    db.execute(
        """
        INSERT INTO import_activation_attempts(
            attempt_id, import_id, client_id, document_id, organization_id,
            sandbox_id, actor_id, generation, state, source_registry_id,
            v2_document_id, knowledge_document_id, source_content_hash,
            predecessor_source_id, created_at, updated_at, committed_at
        ) VALUES(
            'attempt_without_outbox', 'import_without_outbox', ?, ?, '', ?,
            'fixture-user', 1, 'committed', ?, ?, ?, 'read-boundary-hash', '',
            ?, ?, ?
        )
        """,
        (
            CLIENT_ID,
            DOCUMENT_ID,
            DEFAULT_LOCAL_SANDBOX_ID,
            source_id,
            V2_DOCUMENT_ID,
            KNOWLEDGE_DOCUMENT_ID,
            NOW,
            NOW,
            NOW,
        ),
    )

    allowed, receipts = active_queryable_document_allowlist(
        db,
        client_id=CLIENT_ID,
        context=_access_context(),
    )
    assert allowed == []
    assert receipts == {}


def test_workspace_answer_reauthorizes_physical_v2_and_knowledge_references(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)

    for reference in (DOCUMENT_ID, V2_DOCUMENT_ID, KNOWLEDGE_DOCUMENT_ID):
        assert workspace_answer_source_failure(
            db,
            client_id=CLIENT_ID,
            evidence=[{"documentId": reference, "excerpt": SOURCE_SECRET}],
        ) is None
    assert workspace_answer_source_failure(
        db,
        client_id=CLIENT_ID,
        evidence=[{"documentId": "unknown-document", "excerpt": SOURCE_SECRET}],
    ) == SOURCE_EVIDENCE_INVALIDATED

    _revoke_only_the_authoritative_source(db, source_id)

    assert workspace_answer_source_failure(
        db,
        client_id=CLIENT_ID,
        evidence=[{"documentId": KNOWLEDGE_DOCUMENT_ID, "excerpt": SOURCE_SECRET}],
    ) == SOURCE_EVIDENCE_INVALIDATED


def test_workspace_answer_recursively_reauthorizes_every_document_and_source_id(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)
    nested_evidence = {
        "evidence": [
            {
                "citation": {
                    "v2DocumentId": V2_DOCUMENT_ID,
                    "excerpt": SOURCE_SECRET,
                }
            },
            {
                "support": {
                    "evidence": {
                        "knowledgeDocumentId": KNOWLEDGE_DOCUMENT_ID,
                        "sourceId": source_id,
                        "quote": SOURCE_SECRET,
                    }
                }
            },
        ]
    }
    assert workspace_answer_source_failure(
        db,
        client_id=CLIENT_ID,
        evidence=nested_evidence,
    ) is None
    assert workspace_answer_source_failure(
        db,
        client_id=CLIENT_ID,
        evidence={"citations": [{"sourceId": "unknown-source", "quote": SOURCE_SECRET}]},
    ) == SOURCE_EVIDENCE_INVALIDATED

    _revoke_only_the_authoritative_source(db, source_id)
    failure = workspace_answer_source_failure(
        db,
        client_id=CLIENT_ID,
        evidence=nested_evidence,
    )
    assert failure == SOURCE_EVIDENCE_INVALIDATED

    public_payload = project_workspace_answer_public_payload(
        role="assistant",
        status="success",
        content=SOURCE_SECRET,
        structured_data={"content": SOURCE_SECRET, "judgment": SOURCE_SECRET},
        evidence=[nested_evidence],
        retrieval_summary={
            "answerTruthContract": {"version": "v1", "verdict": "accepted"},
            "strictSourceScope": {"status": "not_applicable"},
        },
        answer_mode="grounded_answer",
        failure_reason=failure,
    )
    serialized = json.dumps(public_payload, ensure_ascii=False, default=str)
    assert SOURCE_SECRET not in serialized
    assert public_payload["evidence"] == []


def test_attachment_business_projection_resolves_document_and_fails_closed(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)
    db.execute(
        """
        INSERT INTO task_lists(
            id, sandbox_id, organization_id, name, color, sort_order, is_default
        ) VALUES('list_attachment_projection', ?, '', '附件读取门禁', '#5B7BFE', 0, 1)
        """,
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, kind, status,
            primary_client_id, primary_client_name, created_at, updated_at
        ) VALUES('line_attachment_projection', ?, '', '附件读取门禁项目',
                 'project_line', 'active', ?, '读取门禁客户', ?, ?)
        """,
        (DEFAULT_LOCAL_SANDBOX_ID, CLIENT_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status,
            priority, list_id, creator_id, owner_name, progress_status, ddl,
            duration_minutes, scope_mode, client_id, event_line_id, source_type,
            tags_json, tag_ids_json, created_at, updated_at
        ) VALUES('task_attachment_projection', ?, '', '附件读取门禁任务', '', 'todo',
                 'normal', 'list_attachment_projection', 'fixture-user', '测试用户',
                 'todo', '', 60, 'COLLAB_SHARED', ?, 'line_attachment_projection',
                 'manual', '[]', '[]', ?, ?)
        """,
        (DEFAULT_LOCAL_SANDBOX_ID, CLIENT_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO task_attachments(
            id, task_id, event_line_id, client_id, document_id, title, path,
            kind, source, created_at
        ) VALUES('attachment_projection', 'task_attachment_projection',
                 'line_attachment_projection', ?, ?, ?, ?, 'docx',
                 'frontend_upload', ?)
        """,
        (CLIENT_ID, DOCUMENT_ID, SOURCE_SECRET, PATH_SECRET, NOW),
    )
    metadata = json.dumps(
        {"clientId": CLIENT_ID, "documentId": DOCUMENT_ID},
        ensure_ascii=False,
    )
    db.execute(
        """
        INSERT INTO event_line_activities(
            id, event_line_id, source_type, source_id, happened_at,
            actor_name, title, summary, metadata_json, is_key, created_at
        ) VALUES('activity_attachment_projection', 'line_attachment_projection',
                 'attachment', 'attachment_projection', ?, '测试用户', ?, ?, ?, 1, ?)
        """,
        (NOW, SOURCE_SECRET, SOURCE_SECRET, metadata, NOW),
    )
    assert business_projection_source_is_readable(
        db,
        client_id=CLIENT_ID,
        projection_source_type="attachment",
        projection_source_id="attachment_projection",
        projection_metadata=metadata,
    )
    assert not business_projection_source_is_readable(
        db,
        client_id=CLIENT_ID,
        projection_source_type="attachment",
        projection_source_id="attachment_projection",
        projection_metadata={"clientId": CLIENT_ID, "documentId": "wrong-document"},
    )
    assert not business_projection_source_is_readable(
        db,
        client_id=CLIENT_ID,
        projection_source_type="attachment",
        projection_source_id="missing-attachment",
        projection_metadata=metadata,
    )

    active_task_pack = build_task_context_brief_material_pack(
        db, "task_attachment_projection"
    )
    assert SOURCE_SECRET in json.dumps(active_task_pack, ensure_ascii=False)
    active_memory = refresh_event_line_memory_snapshot(
        db, "line_attachment_projection"
    )
    assert active_memory is not None
    assert SOURCE_SECRET in json.dumps(
        active_memory.model_dump(mode="json"), ensure_ascii=False
    )
    active_brain = build_company_brain_context(
        db,
        client_id=CLIENT_ID,
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        allowed_event_line_ids=["line_attachment_projection"],
        include={"timeline": True},
    )
    assert SOURCE_SECRET in json.dumps(active_brain.timeline, ensure_ascii=False)

    _revoke_only_the_authoritative_source(db, source_id)
    assert not business_projection_source_is_readable(
        db,
        client_id=CLIENT_ID,
        projection_source_type="attachment",
        projection_source_id="attachment_projection",
        projection_metadata=metadata,
    )
    revoked_task_pack = build_task_context_brief_material_pack(
        db, "task_attachment_projection"
    )
    revoked_memory = refresh_event_line_memory_snapshot(
        db, "line_attachment_projection"
    )
    revoked_brain = build_company_brain_context(
        db,
        client_id=CLIENT_ID,
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        allowed_event_line_ids=["line_attachment_projection"],
        include={"timeline": True},
    )
    assert SOURCE_SECRET not in json.dumps(revoked_task_pack, ensure_ascii=False)
    assert revoked_memory is not None
    assert SOURCE_SECRET not in json.dumps(
        revoked_memory.model_dump(mode="json"), ensure_ascii=False
    )
    assert SOURCE_SECRET not in json.dumps(revoked_brain.timeline, ensure_ascii=False)


def test_nested_judgment_bundle_cannot_bypass_revoked_document_gate(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)
    db.execute(
        """
        INSERT INTO evidence_cards(
            id, client_id, scope_type, scope_id, source_type, source_id,
            quote, normalized_claim, document_id, fingerprint,
            created_at, updated_at
        ) VALUES('evidence_read_boundary', ?, 'client', ?, 'document', ?,
                 ?, ?, ?, 'evidence-read-boundary', ?, ?)
        """,
        (
            CLIENT_ID,
            CLIENT_ID,
            DOCUMENT_ID,
            SOURCE_SECRET,
            SOURCE_SECRET,
            DOCUMENT_ID,
            NOW,
            NOW,
        ),
    )
    bundle = {
        "baselineJudgment": {
            "id": "judgment_read_boundary",
            "summary": SOURCE_SECRET,
            "evidenceIds": ["evidence_read_boundary"],
        },
        "overlayDeltas": [
            {
                "id": "judgment_direct_reference",
                "summary": SOURCE_SECRET,
                "knowledgeDocumentId": KNOWLEDGE_DOCUMENT_ID,
            }
        ],
    }

    allowed, _ = active_queryable_document_allowlist(
        db,
        client_id=CLIENT_ID,
        context=_access_context(),
    )
    active_bundle = analysis_context._sanitize_judgment_bundle_by_active_documents(
        db,
        client_id=CLIENT_ID,
        bundle=bundle,
        active_document_ids=set(allowed),
    )
    assert active_bundle is not None
    assert active_bundle["baselineJudgment"]["summary"] == SOURCE_SECRET
    assert active_bundle["overlayDeltas"][0]["id"] == "judgment_direct_reference"

    _revoke_only_the_authoritative_source(db, source_id)
    denied, _ = active_queryable_document_allowlist(
        db,
        client_id=CLIENT_ID,
        context=_access_context(),
    )
    revoked_bundle = analysis_context._sanitize_judgment_bundle_by_active_documents(
        db,
        client_id=CLIENT_ID,
        bundle=bundle,
        active_document_ids=set(denied),
    )
    assert revoked_bundle is not None
    assert revoked_bundle["baselineJudgment"] is None
    assert revoked_bundle["overlayDeltas"] == []
    assert SOURCE_SECRET not in json.dumps(revoked_bundle, ensure_ascii=False)


def test_task_context_drops_revoked_attachment_title_path_and_document_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _db(tmp_path)
    source_id = _seed_complete_document(db, tmp_path)
    db.execute(
        """
        INSERT INTO task_lists(
            id, sandbox_id, organization_id, name, color, sort_order, is_default
        ) VALUES('list_read_boundary', ?, '', '读取门禁', '#5B7BFE', 0, 1)
        """,
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status,
            priority, list_id, creator_id, owner_name, progress_status, ddl,
            duration_minutes, scope_mode, client_id, source_type, tags_json,
            tag_ids_json, created_at, updated_at
        ) VALUES('task_read_boundary', ?, '', '读取门禁任务', '', 'todo',
                 'normal', 'list_read_boundary', 'fixture-user', '测试用户',
                 'todo', '', 60, 'COLLAB_SHARED', ?, 'manual', '[]', '[]', ?, ?)
        """,
        (DEFAULT_LOCAL_SANDBOX_ID, CLIENT_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO task_attachments(
            id, task_id, client_id, document_id, title, path, kind, source,
            created_at
        ) VALUES('attachment_read_boundary', 'task_read_boundary', ?, ?, ?, ?,
                 'docx', 'frontend_upload', ?)
        """,
        (CLIENT_ID, DOCUMENT_ID, SOURCE_SECRET, PATH_SECRET, NOW),
    )
    monkeypatch.setattr(
        analysis_context,
        "resolve_typed_document_allowlist",
        lambda *_args, **_kwargs: [DOCUMENT_ID],
    )
    monkeypatch.setattr(
        analysis_context,
        "fetch_document_cards",
        lambda *_args, **_kwargs: [],
    )

    active_pack = build_task_page_context_pack(
        db,
        data_dir=tmp_path,
        task_id="task_read_boundary",
        access_context=_access_context(),
    )
    assert active_pack.relatedDocuments[0]["title"] == SOURCE_SECRET

    _revoke_only_the_authoritative_source(db, source_id)
    revoked_pack = build_task_page_context_pack(
        db,
        data_dir=tmp_path,
        task_id="task_read_boundary",
        access_context=_access_context(),
    )
    serialized = json.dumps(revoked_pack.model_dump(mode="json"), ensure_ascii=False)

    assert revoked_pack.relatedDocuments == []
    assert revoked_pack.stateProjection["taskAttachmentCount"] == 0
    assert SOURCE_SECRET not in serialized
    assert PATH_SECRET not in serialized
    assert DOCUMENT_ID not in serialized
