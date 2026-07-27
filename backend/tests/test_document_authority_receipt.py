from __future__ import annotations

from datetime import datetime, timezone
import base64
import hashlib
import json
from pathlib import Path

import pytest

from app.services.document_authority_receipt import (
    DocumentAuthorityError,
    _require_distinct_identity_slots,
    require_authorized_document_content,
    require_document_authority_receipt,
)
from app.services.derived_projection_access import (
    CHAT_MESSAGE,
    SOURCE_GROUNDED_PURPOSE,
    chat_message_projection_dependency,
    replace_projection_dependencies_in_transaction,
)
from app.services.document_materialization_receipts import projection_payload_sha256
from app.services.evidence_identity_resolver import (
    EvidenceIdentityResolutionError,
    resolve_active_evidence_identity,
)
from app.services.knowledge_v2 import upsert_canonical_text_document
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID
from tests import test_active_queryable_read_boundaries as read_boundary_fixtures
from tests.test_document_materialization_receipts import _canonical, _client, _db, _scope


FIXED_NOW = datetime(2026, 7, 23, 8, 0, tzinfo=timezone.utc)


def _resolve(
    db,
    result: dict[str, str],
    *,
    purpose: str,
    representation: str | None = None,
    document_id: str | None = None,
    evidence_id: str | None = None,
    answer_message_id: str | None = None,
    citation_id: str | None = None,
    actor_scope: dict[str, str] | None = None,
):
    return db.run_in_transaction(
        lambda _connection: require_document_authority_receipt(
            db,
            actor_scope=actor_scope or _scope(),
            scope_kind="local_isolated",
            client_id="client_a",
            document_id=document_id or result["documentId"],
            purpose=purpose,
            representation=representation,
            evidence_id=evidence_id,
            answer_message_id=answer_message_id,
            citation_id=citation_id,
            now=FIXED_NOW,
        ),
        mode="DEFERRED",
    )


def _authorized(
    db,
    result: dict[str, str],
    *,
    purpose: str,
    representation: str,
    evidence_id: str | None = None,
):
    return db.run_in_transaction(
        lambda _connection: require_authorized_document_content(
            db,
            actor_scope=_scope(),
            scope_kind="local_isolated",
            client_id="client_a",
            document_id=result["documentId"],
            purpose=purpose,
            representation=representation,
            evidence_id=evidence_id,
            now=FIXED_NOW,
        ),
        mode="DEFERRED",
    )


def _seed_semantic_receipt(db, result: dict[str, str]) -> str:
    projection = db.fetchone(
        "SELECT content_hash FROM v2_documents WHERE id=?",
        (result["v2DocumentId"],),
    )
    chunk = db.fetchone(
        "SELECT id FROM v2_chunks WHERE v2_document_id=? ORDER BY chunk_index LIMIT 1",
        (result["v2DocumentId"],),
    )
    assert projection is not None and chunk is not None
    chunk_count = int(
        db.scalar(
            "SELECT COUNT(1) FROM v2_chunks WHERE v2_document_id=?",
            (result["v2DocumentId"],),
        )
        or 0
    )
    db.execute(
        """
        INSERT INTO vector_projection_scopes(
            organization_id, sandbox_id, client_id, active_generation,
            status, updated_at
        ) VALUES('', ?, 'client_a', 1, 'ready', ?)
        ON CONFLICT(organization_id, sandbox_id, client_id) DO UPDATE SET
            active_generation=excluded.active_generation,
            status=excluded.status,
            updated_at=excluded.updated_at
        """,
        (DEFAULT_LOCAL_SANDBOX_ID, FIXED_NOW.isoformat()),
    )
    db.execute(
        """
        INSERT INTO vector_projection_receipts(
            organization_id, sandbox_id, client_id, generation,
            v2_document_id, content_hash, expected_chunk_count,
            actual_chunk_count, status, updated_at
        ) VALUES('', ?, 'client_a', 1, ?, ?, ?, ?, 'ready', ?)
        """,
        (
            DEFAULT_LOCAL_SANDBOX_ID,
            result["v2DocumentId"],
            str(projection["content_hash"]),
            chunk_count,
            chunk_count,
            FIXED_NOW.isoformat(),
        ),
    )
    return str(chunk["id"])


def _seed_published_citation(
    db,
    result: dict[str, str],
    evidence_id: str,
) -> tuple[str, str]:
    chunk = db.fetchone("SELECT content FROM v2_chunks WHERE id=?", (evidence_id,))
    assert chunk is not None
    answer_message_id = "message_answer_exact_citation"
    prompt_message_id = "message_prompt_exact_citation"
    citation_id = "citation_exact"
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) "
        "VALUES('thread_exact_citation', 'client_a', '精确引用', ?, ?)",
        (FIXED_NOW.isoformat(), FIXED_NOW.isoformat()),
    )
    db.execute(
        "INSERT INTO chat_messages(id, thread_id, role, content, evidence_json, status, created_at) "
        "VALUES(?, 'thread_exact_citation', 'user', '请根据周复盘回答', '[]', 'success', ?)",
        (prompt_message_id, FIXED_NOW.isoformat()),
    )
    db.execute(
        """
        INSERT INTO chat_messages(
            id, thread_id, role, content, evidence_json, status, created_at
        ) VALUES(?, 'thread_exact_citation', 'assistant', '已发布回答', ?, 'success', ?)
        """,
        (
            answer_message_id,
            json.dumps(
                [
                    {
                        "id": citation_id,
                        "title": "周复盘",
                        "excerpt": str(chunk["content"]),
                        "sourceType": "knowledge_chunk",
                        "documentId": result["documentId"],
                        "knowledgeDocumentId": result["knowledgeDocumentId"],
                        "v2DocumentId": result["v2DocumentId"],
                        "chunkId": evidence_id,
                    }
                ],
                ensure_ascii=False,
            ),
            FIXED_NOW.isoformat(),
        ),
    )

    def _write_dependencies(connection) -> None:
        replace_projection_dependencies_in_transaction(
            db,
            connection,
            projection_type=CHAT_MESSAGE,
            projection_id=answer_message_id,
            client_id="client_a",
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            organization_id="",
            authorized_at=FIXED_NOW.isoformat(),
            source_dependencies=(result["sourceRegistryId"],),
            authorization_purpose=SOURCE_GROUNDED_PURPOSE,
            entity_dependencies=(
                chat_message_projection_dependency(
                    db,
                    message_id=prompt_message_id,
                    client_id="client_a",
                ),
            ),
        )

    db.run_in_transaction(_write_dependencies)
    return answer_message_id, citation_id


def test_original_open_receipt_matches_frontend_contract_and_actual_bytes(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)

    receipt = _resolve(db, result, purpose="original_open")
    payload = receipt.to_dict()

    assert set(payload) == {
        "contract", "receiptId", "generatedAt", "knowledgeCutoff", "purpose",
        "decision", "reasonCode", "scopeKind", "organizationId", "sandboxId",
        "actorId", "clientId", "documentId", "evidenceId", "answerMessageId",
        "citationId", "v2DocumentId",
        "knowledgeDocumentId", "versionFamilyId", "versionNumber",
        "predecessorDocumentId", "predecessorSourceId", "sourceId", "lifecycle",
        "lifecycleVersion", "versionState", "queryable", "representation",
        "sourceContentSha256", "representationSha256", "sectionCount", "chunkCount", "activationAttemptId",
        "activationGeneration", "materializationReceiptId", "materializationKind",
        "semanticReady", "semanticGeneration",
    }
    assert payload["contract"] == "DQA-AUTHORITY-RECEIPT-v1.1"
    assert payload["scopeKind"] == "local_isolated"
    assert payload["organizationId"] is None
    assert payload["purpose"] == "original_open"
    assert payload["representation"] == "original_bytes"
    assert payload["semanticReady"] is False
    assert len(payload["sourceContentSha256"]) == 64
    assert payload["representationSha256"] == payload["sourceContentSha256"]
    assert "authoritativePath" not in payload
    assert "contentSha256" not in payload


def test_document_qa_requires_current_real_chunk(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    evidence_id = _seed_semantic_receipt(db, result)

    receipt = _resolve(db, result, purpose="document_qa", evidence_id=evidence_id)

    assert receipt.evidenceId == evidence_id
    assert receipt.semanticReady is True
    assert receipt.semanticGeneration == 1


def test_citation_is_bound_to_exact_published_answer_and_chunk(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    evidence_id = _seed_semantic_receipt(db, result)
    answer_message_id, citation_id = _seed_published_citation(db, result, evidence_id)

    receipt = _resolve(
        db,
        result,
        purpose="citation",
        evidence_id=evidence_id,
        answer_message_id=answer_message_id,
        citation_id=citation_id,
    )

    assert receipt.evidenceId == evidence_id
    assert receipt.answerMessageId == answer_message_id
    assert receipt.citationId == citation_id


def test_wrong_or_missing_evidence_fails_closed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    _seed_semantic_receipt(db, result)

    for evidence_id, expected_code in (
        (None, "authority_evidence_required"),
        ("chunk_from_another_version", "authority_evidence_mismatch"),
    ):
        with pytest.raises(DocumentAuthorityError) as exc_info:
            _resolve(db, result, purpose="document_qa", evidence_id=evidence_id)
        assert exc_info.value.code == expected_code


def test_citation_without_exact_answer_binding_fails_closed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    evidence_id = _seed_semantic_receipt(db, result)

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(db, result, purpose="citation", evidence_id=evidence_id)
    assert exc_info.value.code == "authority_citation_binding_required"


def test_same_document_chunk_cannot_impersonate_published_citation(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    evidence_id = _seed_semantic_receipt(db, result)
    answer_message_id, citation_id = _seed_published_citation(db, result, evidence_id)
    db.execute(
        "UPDATE chat_messages SET evidence_json=? WHERE id=?",
        (
            json.dumps(
                [{
                    "id": citation_id,
                    "title": "错误引用",
                    "excerpt": "这段文本并不存在于当前真实证据切块中",
                    "sourceType": "knowledge_chunk",
                    "documentId": result["documentId"],
                    "knowledgeDocumentId": result["knowledgeDocumentId"],
                    "v2DocumentId": result["v2DocumentId"],
                    "chunkId": evidence_id,
                }],
                ensure_ascii=False,
            ),
            answer_message_id,
        ),
    )

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(
            db,
            result,
            purpose="citation",
            evidence_id=evidence_id,
            answer_message_id=answer_message_id,
            citation_id=citation_id,
        )
    assert exc_info.value.code == "authority_citation_chunk_mismatch"


def test_citation_requires_answer_source_authorization_snapshot(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    evidence_id = _seed_semantic_receipt(db, result)
    answer_message_id, citation_id = _seed_published_citation(db, result, evidence_id)
    db.execute(
        "DELETE FROM derived_projection_source_dependencies WHERE projection_id=?",
        (answer_message_id,),
    )

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(
            db,
            result,
            purpose="citation",
            evidence_id=evidence_id,
            answer_message_id=answer_message_id,
            citation_id=citation_id,
        )
    assert exc_info.value.code == "authority_answer_source_mismatch"


def test_partial_parse_blocks_machine_text_but_not_original_bytes(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    db.execute(
        "UPDATE v2_documents SET parse_status='partial_ready' WHERE id=?",
        (result["v2DocumentId"],),
    )

    original_receipt = _resolve(db, result, purpose="original_open")
    assert original_receipt.representation == "original_bytes"

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(
            db,
            result,
            purpose="document_edit",
            representation="machine_text",
        )
    assert exc_info.value.code == "authority_machine_text_not_ready"


def test_degraded_semantic_projection_cannot_be_reported_as_ready(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    evidence_id = _seed_semantic_receipt(db, result)
    db.execute(
        "UPDATE vector_projection_scopes SET status='degraded' WHERE client_id='client_a'"
    )

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(db, result, purpose="document_qa", evidence_id=evidence_id)
    assert exc_info.value.code == "authority_semantic_projection_degraded"


def test_duplicate_current_version_in_family_fails_whole_family(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    sibling = upsert_canonical_text_document(
        db,
        data_dir=tmp_path,
        client_id="client_a",
        canonical_kind="weekly_review_doc",
        origin_type="weekly_review",
        origin_id="review_receipt_sibling",
        title="周复盘冲突版本",
        text="这是不应同时保持当前状态的冲突兄弟版本。",
        visible_category="战略陪伴",
        secondary_category="周复盘",
        created_at=FIXED_NOW.isoformat(),
        updated_at=FIXED_NOW.isoformat(),
        owner_user_id="user_a",
    )
    assert sibling is not None
    db.execute(
        "UPDATE knowledge_documents SET version_chain_id=? WHERE id=?",
        (result["knowledgeDocumentId"], sibling["knowledgeDocumentId"]),
    )

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(db, result, purpose="original_open")
    assert exc_info.value.code == "authority_version_family_current_ambiguous"


def test_same_stable_id_in_different_type_slots_fails_closed() -> None:
    with pytest.raises(DocumentAuthorityError) as exc_info:
        _require_distinct_identity_slots(
            document_id="doc_same",
            v2_document_id="doc_same",
        )
    assert exc_info.value.code == "authority_identity_slot_collision"


def test_revoked_source_fails_even_when_projections_remain_green(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    db.execute(
        "UPDATE source_registry SET status='revoked', lifecycle_version=lifecycle_version+1 "
        "WHERE source_id=?",
        (result["sourceRegistryId"],),
    )

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(db, result, purpose="original_open")
    assert exc_info.value.code == "active_queryable_source_inactive"


def test_cross_sandbox_scope_fails_closed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    wrong_scope = {**_scope(), "sandbox_id": "sbx_other"}

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(
            db,
            result,
            purpose="original_open",
            actor_scope=wrong_scope,
        )
    assert exc_info.value.code == "active_queryable_materialization_receipt_mismatch"


def test_changed_authoritative_file_fails_closed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    materialization = db.fetchone(
        "SELECT published_path FROM document_materialization_receipts WHERE receipt_id=?",
        (result["materializationReceiptId"],),
    )
    assert materialization is not None
    Path(str(materialization["published_path"])).write_text("篡改后的正文", encoding="utf-8")

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(db, result, purpose="original_open")
    assert exc_info.value.code in {
        "active_queryable_materialization_file_mismatch",
        "authority_materialization_hash_mismatch",
    }


def test_completed_import_receipt_is_bound_to_published_path_and_bytes(tmp_path: Path) -> None:
    db = read_boundary_fixtures._db(tmp_path)
    source_id = read_boundary_fixtures._seed_complete_document(db, tmp_path)
    read_boundary_fixtures._seed_committed_import_receipt(db, source_id)
    document = db.fetchone(
        "SELECT path FROM documents WHERE id=?",
        (read_boundary_fixtures.DOCUMENT_ID,),
    )
    assert document is not None
    path = Path(str(document["path"]))
    content_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    db.execute(
        "UPDATE source_registry SET content_hash=? WHERE source_id=?",
        (content_hash, source_id),
    )
    db.execute(
        "UPDATE v2_documents SET content_hash=? WHERE id=?",
        (content_hash, read_boundary_fixtures.V2_DOCUMENT_ID),
    )
    db.execute(
        "UPDATE knowledge_documents SET binary_hash=?, normalized_hash=? WHERE id=?",
        (content_hash, content_hash, read_boundary_fixtures.KNOWLEDGE_DOCUMENT_ID),
    )
    db.execute(
        "UPDATE import_activation_attempts SET source_content_hash=? WHERE attempt_id='attempt_negative_boundary'",
        (content_hash,),
    )
    db.execute(
        """
        UPDATE document_activation_outbox
           SET source_content_hash=?, payload_json=?
         WHERE outbox_id='outbox_negative_boundary'
        """,
        (
            content_hash,
            json.dumps(
                {"finalManagedPath": str(path), "rawFileHash": content_hash},
                ensure_ascii=False,
            ),
        ),
    )

    receipt = db.run_in_transaction(
        lambda _connection: require_document_authority_receipt(
            db,
            actor_scope=read_boundary_fixtures._actor_scope(),
            scope_kind="local_isolated",
            client_id=read_boundary_fixtures.CLIENT_ID,
            document_id=read_boundary_fixtures.DOCUMENT_ID,
            purpose="original_open",
            now=FIXED_NOW,
        ),
        mode="DEFERRED",
    )

    assert receipt.activationAttemptId == "attempt_negative_boundary"
    assert receipt.materializationReceiptId == "outbox_negative_boundary"
    assert receipt.sourceContentSha256 == content_hash
    assert receipt.representationSha256 == content_hash
    assert "authoritativePath" not in receipt.to_dict()


def test_authorized_original_content_is_path_free_and_byte_exact(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    document = db.fetchone("SELECT path FROM documents WHERE id=?", (result["documentId"],))
    assert document is not None
    expected_bytes = Path(str(document["path"])).read_bytes()

    envelope = _authorized(
        db,
        result,
        purpose="original_open",
        representation="original_bytes",
    ).to_dict()

    assert envelope["contract"] == "DQA-AUTHORIZED-CONTENT-v1"
    assert base64.b64decode(envelope["content"]["body"]) == expected_bytes
    assert envelope["content"]["byteLength"] == len(expected_bytes)
    assert envelope["content"]["sha256"] == hashlib.sha256(expected_bytes).hexdigest()
    assert "path" not in json.dumps(envelope, ensure_ascii=False).lower()


def test_authorized_machine_text_does_not_require_vector_projection(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    db.execute(
        "UPDATE knowledge_documents SET vector_status='pending' WHERE id=?",
        (result["knowledgeDocumentId"],),
    )
    markdown_row = db.fetchone(
        "SELECT markdown_content FROM v2_documents WHERE id=?",
        (result["v2DocumentId"],),
    )
    assert markdown_row is not None
    markdown = str(markdown_row["markdown_content"])

    envelope = _authorized(
        db,
        result,
        purpose="document_edit",
        representation="machine_text",
    )

    assert envelope.content.encoding == "utf8"
    assert envelope.content.body == str(markdown)
    assert envelope.receipt.semanticReady is False


def test_authorized_evidence_chunk_is_exact_and_requires_semantic_receipt(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    evidence_id = _seed_semantic_receipt(db, result)
    expected_row = db.fetchone("SELECT content FROM v2_chunks WHERE id=?", (evidence_id,))
    assert expected_row is not None
    expected = str(expected_row["content"])

    envelope = _authorized(
        db,
        result,
        purpose="document_qa",
        representation="evidence_chunk",
        evidence_id=evidence_id,
    )

    assert envelope.content.body == str(expected)
    assert envelope.receipt.evidenceId == evidence_id
    assert envelope.receipt.semanticReady is True


@pytest.mark.parametrize(
    ("purpose", "representation"),
    [
        ("original_open", "machine_text"),
        ("document_edit", "original_bytes"),
        ("document_qa", "machine_text"),
        ("external_sync", "evidence_chunk"),
    ],
)
def test_purpose_representation_matrix_fails_closed(
    tmp_path: Path,
    purpose: str,
    representation: str,
) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(db, result, purpose=purpose, representation=representation)
    assert exc_info.value.code == "authority_representation_mismatch"


def test_knowledge_document_id_cannot_be_used_in_document_slot(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)

    with pytest.raises(DocumentAuthorityError):
        _resolve(
            db,
            result,
            purpose="original_open",
            document_id=result["knowledgeDocumentId"],
        )


def test_authorized_original_rejects_content_over_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    monkeypatch.setattr(
        "app.services.document_authority_receipt.MAX_AUTHORIZED_ORIGINAL_BYTES",
        1,
    )

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _authorized(
            db,
            result,
            purpose="original_open",
            representation="original_bytes",
        )
    assert exc_info.value.code == "authority_content_too_large"


def test_same_excerpt_sibling_chunk_cannot_impersonate_exact_citation(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    first = db.fetchone(
        "SELECT id, v2_section_id, content, searchable_text, char_count, created_at "
        "FROM v2_chunks WHERE v2_document_id=? ORDER BY chunk_index LIMIT 1",
        (result["v2DocumentId"],),
    )
    assert first is not None
    sibling_id = "chunk_same_excerpt_sibling"
    db.execute(
        "INSERT INTO v2_chunks(id, v2_document_id, v2_section_id, chunk_index, "
        "section_label, content, searchable_text, char_count, created_at) "
        "VALUES(?, ?, ?, 999, '同摘要兄弟块', ?, ?, ?, ?)",
        (
            sibling_id,
            result["v2DocumentId"],
            str(first["v2_section_id"]),
            str(first["content"]),
            str(first["searchable_text"]),
            int(first["char_count"] or 0),
            str(first["created_at"]),
        ),
    )
    db.execute(
        "UPDATE v2_documents SET chunk_count=chunk_count+1 WHERE id=?",
        (result["v2DocumentId"],),
    )
    db.execute(
        "UPDATE document_materialization_receipts SET projection_payload_sha256=? "
        "WHERE receipt_id=?",
        (
            projection_payload_sha256(db, result["v2DocumentId"]),
            result["materializationReceiptId"],
        ),
    )
    evidence_id = str(first["id"])
    _seed_semantic_receipt(db, result)
    answer_message_id, citation_id = _seed_published_citation(
        db,
        result,
        sibling_id,
    )

    with pytest.raises(DocumentAuthorityError) as exc_info:
        _resolve(
            db,
            result,
            purpose="citation",
            evidence_id=evidence_id,
            answer_message_id=answer_message_id,
            citation_id=citation_id,
        )
    assert exc_info.value.code == "authority_citation_document_mismatch"


def test_central_evidence_identity_resolver_returns_four_distinct_slots(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    evidence_id = _seed_semantic_receipt(db, result)

    identity = resolve_active_evidence_identity(
        db,
        client_id="client_a",
        actor_scope=_scope(),
        chunk_id=evidence_id,
    )

    assert identity.document_id == result["documentId"]
    assert identity.knowledge_document_id == result["knowledgeDocumentId"]
    assert identity.v2_document_id == result["v2DocumentId"]
    assert identity.chunk_id == evidence_id
    assert len(set(identity.__dict__.values())) == 4


def test_central_evidence_identity_resolver_never_treats_kd_id_as_chunk(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)

    with pytest.raises(EvidenceIdentityResolutionError) as exc_info:
        resolve_active_evidence_identity(
            db,
            client_id="client_a",
            actor_scope=_scope(),
            chunk_id=result["knowledgeDocumentId"],
        )
    assert exc_info.value.code == "evidence_identity_chain_ambiguous"
