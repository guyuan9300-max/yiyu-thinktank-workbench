from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.consultation_context_access import (
    read_authorized_consultation_atomic_facts,
)
from app.services.data_center_access import DataCenterAccessContext
from app.services.derived_projection_access import (
    eligible_workbench_document_source_ids,
)
from app.services.document_source_authority import resolve_document_authority
from app.services.judgment_projection_authority import (
    current_judgment_source_receipt_predicate,
)
from app.services.knowledge_v2 import (
    fetch_document_cards,
    materialize_workspace_native_documents,
)
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID
from tests.test_source_atomicity_repairs import _insert_judgment
from tests.test_source_registry_fail_closed_gate import NOW, _client, _db


LEGACY_TOKEN = "LEGACY_JUDGMENT_MUST_FAIL_CLOSED"


def _access() -> DataCenterAccessContext:
    return DataCenterAccessContext(
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        viewer_user_id="test_local_operator",
        role="ceo",
    )


def _legacy_malformed_judgment_projection(tmp_path: Path, *, db=None):
    """Mirror the observed v1 projection: judgment lineage wearing raw-file labels."""

    db = db or _db(tmp_path)
    _client(db)
    _insert_judgment(
        db,
        judgment_id="judgment_legacy_v1",
        summary=f"{LEGACY_TOKEN} 旧的一期判断。",
    )
    materialize_workspace_native_documents(
        db, data_dir=tmp_path, client_id="client_a"
    )
    projection = db.fetchone(
        """
        SELECT d.id AS document_id, vd.id AS v2_document_id, sr.source_id
          FROM documents d
          JOIN v2_documents vd
            ON vd.document_id = d.id AND vd.client_id = d.client_id
          JOIN source_registry sr
            ON sr.raw_reference = vd.id AND sr.client_id = vd.client_id
         WHERE d.client_id = 'client_a'
           AND d.origin_id = 'judgment_legacy_v1'
           AND sr.status = 'active'
        """
    )
    assert projection is not None
    document_id = str(projection["document_id"])
    v2_document_id = str(projection["v2_document_id"])
    source_id = str(projection["source_id"])

    # This is the malformed legacy linkage found in the candidate runtime.
    # The semantic lineage remains explicit, but both physical kind labels lie.
    db.execute(
        """
        UPDATE documents
           SET canonical_kind = 'raw_file', origin_type = 'file_import'
         WHERE id = ?
        """,
        (document_id,),
    )
    db.execute(
        """
        UPDATE v2_documents
           SET canonical_kind = 'raw_file', origin_type = 'file_import'
         WHERE id = ?
        """,
        (v2_document_id,),
    )
    db.execute(
        """
        UPDATE knowledge_documents
           SET doc_uid = 'uid_legacy_judgment',
               original_path = '/tmp/legacy-judgment.md',
               kind = 'md',
               primary_category = '判断',
               secondary_category = '历史判断',
               classification_confidence = 1.0,
               needs_review = 0,
               dedup_status = 'unique',
               vector_status = 'chunk_indexed',
               version = 1,
               binary_hash = 'legacy-judgment-hash',
               normalized_hash = 'legacy-judgment-hash',
               created_at = ?,
               updated_at = ?,
               lifecycle_status = 'current'
         WHERE client_id = 'client_a'
           AND document_id = ?
        """,
        (NOW, NOW, document_id),
    )
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, evidence_text,
            status, created_at, updated_at
        ) VALUES(
            'fact_legacy_judgment', 'client_a', ?, '阶段判断', ?, ?, 0.95,
            ?, ?, 'active', ?, ?
        )
        """,
        (
            LEGACY_TOKEN,
            "旧的一期判断不应再进入任何生成上下文。",
            "legacy-stale",
            v2_document_id,
            LEGACY_TOKEN,
            NOW,
            NOW,
        ),
    )

    _insert_judgment(
        db,
        judgment_id="judgment_current_v2",
        summary="当前二期判断已经替代旧判断。",
    )
    db.execute(
        """
        UPDATE judgment_versions
           SET invalidated_by = 'judgment_current_v2',
               status = 'superseded',
               stale_reason = 'new_document',
               updated_at = '2026-07-20T02:00:00+00:00'
         WHERE id = 'judgment_legacy_v1'
        """
    )
    return db, document_id, v2_document_id, source_id


def test_workspace_files_hide_legacy_judgment_wearing_raw_file_labels(
    tmp_path: Path,
) -> None:
    """The real Files tab must share the same judgment authority as generation."""

    app = create_app(tmp_path / "runtime")
    with TestClient(app) as client:
        db = client.app.state.app_state.db
        _db_state, document_id, _v2_document_id, _source_id = (
            _legacy_malformed_judgment_projection(tmp_path / "runtime", db=db)
        )

        response = client.get("/api/v1/clients/client_a/workspace?compactPayload=true")

        assert response.status_code == 200, response.text
        documents = response.json()["documents"]
        assert all(item["id"] != document_id for item in documents)
        assert all(LEGACY_TOKEN not in str(item) for item in documents)


def test_legacy_malformed_judgment_fails_closed_across_all_generation_inputs(
    tmp_path: Path,
) -> None:
    """One shared authority decision must protect receipts, cards, facts and DNA."""

    db, document_id, _v2_document_id, source_id = (
        _legacy_malformed_judgment_projection(tmp_path)
    )

    eligible_receipts = db.scalar(
        f"""
        SELECT COUNT(1)
          FROM source_registry sr
         WHERE sr.source_id = ?
           AND {current_judgment_source_receipt_predicate('sr')}
        """,
        (source_id,),
    )
    cards = fetch_document_cards(
        db,
        "client_a",
        data_dir=tmp_path,
        access_context=_access(),
    )
    consultation_facts = read_authorized_consultation_atomic_facts(
        db,
        client_id="client_a",
        access_context=_access(),
        keywords=[LEGACY_TOKEN],
        limit=5,
    )
    dna_source_ids = eligible_workbench_document_source_ids(
        db,
        source_registry_ids=[source_id],
        client_id="client_a",
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        raise_on_error=True,
    )
    direct_authority = resolve_document_authority(
        db,
        document_id=document_id,
        client_id="client_a",
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        viewer_user_id="test_local_operator",
        include_personal=True,
        require_source=False,
    )

    assert int(eligible_receipts or 0) == 0
    assert all(LEGACY_TOKEN not in str(card) for card in cards)
    assert consultation_facts == []
    assert dna_source_ids == set()
    assert direct_authority.accepted is False
    assert direct_authority.reason == "judgment_projection_not_current"


def test_legacy_malformed_judgment_is_physically_retired_by_official_maintenance(
    tmp_path: Path,
) -> None:
    db, document_id, v2_document_id, source_id = (
        _legacy_malformed_judgment_projection(tmp_path)
    )

    result = materialize_workspace_native_documents(
        db, data_dir=tmp_path, client_id="client_a"
    )

    assert result["judgment_doc"] == 1
    document_state = db.fetchone(
        "SELECT lifecycle_status, is_searchable FROM documents WHERE id = ?",
        (document_id,),
    )
    v2_state = db.fetchone(
        "SELECT lifecycle_status, is_searchable FROM v2_documents WHERE id = ?",
        (v2_document_id,),
    )
    assert tuple(document_state) == ("superseded", 0)
    assert tuple(v2_state) == ("superseded", 0)
    assert db.fetchone(
        "SELECT status FROM source_registry WHERE source_id = ?", (source_id,)
    )["status"] == "superseded"
    assert db.fetchone(
        "SELECT lifecycle_status FROM knowledge_documents WHERE document_id = ?",
        (document_id,),
    )["lifecycle_status"] == "superseded"

    current_rows = db.fetchall(
        """
        SELECT d.origin_id, d.canonical_kind, d.lifecycle_status,
               vd.origin_type, vd.source_entity_type, vd.source_entity_id,
               sr.status AS source_status
          FROM documents d
          JOIN v2_documents vd
            ON vd.document_id = d.id AND vd.client_id = d.client_id
          JOIN source_registry sr
            ON sr.raw_reference = vd.id AND sr.client_id = vd.client_id
         WHERE d.client_id = 'client_a'
           AND d.origin_id = 'judgment_current_v2'
        """
    )
    assert len(current_rows) == 1
    assert tuple(current_rows[0]) == (
        "judgment_current_v2",
        "judgment_doc",
        "active",
        "judgment_version",
        "judgment_version",
        "judgment_current_v2",
        "active",
    )
