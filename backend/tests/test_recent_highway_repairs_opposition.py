from __future__ import annotations

from pathlib import Path
import pytest

from app.services.ingest_pipeline import IngestMetadata, IngestPipeline, IngestRequest
from app.services.fact_extractor import AtomicFact
from tests.test_business_command_http_gate import (
    _client_record,
    _headers,
    _make_client,
    _proposal,
    _seed_document,
    _workspace,
)
from tests.verified_workspace import bind_verified_organization_identity


def _fact_request() -> IngestRequest:
    return IngestRequest(
        path="workbench_file",
        client_id="client_a",
        subject_text="试点项目",
        attribute="阶段",
        value_text="六个月试点",
        metadata=IngestMetadata(
            source_type="client_internal_doc",
            content_role="fact",
            actor_type="human",
            actor_id="user_a",
        ),
    )


def test_source_receipt_and_fact_write_are_one_atomic_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_source_registry_fail_closed_gate import _client, _db

    db = _db(tmp_path)
    _client(db)
    pipeline = IngestPipeline(db, ai=None, v25_auto_derive=False, v25_auto_conflict=False)
    original_execute = db.execute

    def fail_fact_insert(query: str, params: tuple = ()) -> None:
        if "INSERT INTO atomic_facts" in " ".join(str(query).split()):
            raise RuntimeError("injected fact insert failure after source registration")
        original_execute(query, params)

    monkeypatch.setattr(db, "execute", fail_fact_insert)
    with pytest.raises(RuntimeError, match="injected fact insert failure"):
        pipeline.ingest(_fact_request())

    assert db.scalar("SELECT COUNT(*) FROM source_registry WHERE client_id='client_a'") == 0


def test_duplicate_fact_does_not_leave_unreferenced_source_receipt(tmp_path: Path) -> None:
    from tests.test_source_registry_fail_closed_gate import _client, _db

    db = _db(tmp_path)
    _client(db)
    pipeline = IngestPipeline(db, ai=None, v25_auto_derive=False, v25_auto_conflict=False)

    first = pipeline.ingest(_fact_request())
    second = pipeline.ingest(_fact_request())
    assert first.written is True
    assert second.written is False
    assert db.scalar(
        """
        SELECT COUNT(*)
        FROM source_registry sr
        LEFT JOIN atomic_facts af ON af.source_registry_id = sr.source_id
        WHERE sr.client_id = 'client_a' AND af.id IS NULL
        """
    ) == 0


def test_contradiction_duplicate_does_not_leave_unreferenced_source_receipt(tmp_path: Path) -> None:
    from app.services.contradiction_detector import insert_fact
    from tests.test_source_registry_fail_closed_gate import _client, _db

    db = _db(tmp_path)
    _client(db)
    fact = AtomicFact(
        subject_text="预算",
        attribute="金额",
        value_text="30万元",
        value_normalized="300000",
        evidence_text="同一证据",
        confidence=0.9,
    )
    insert_fact(db.conn, client_id="client_a", fact=fact, now="2026-07-20T00:00:00+00:00")
    db.conn.commit()
    insert_fact(db.conn, client_id="client_a", fact=fact, now="2026-07-20T00:01:00+00:00")
    db.conn.commit()

    assert db.scalar(
        """
        SELECT COUNT(*)
        FROM source_registry sr
        LEFT JOIN atomic_facts af ON af.source_registry_id = sr.source_id
        WHERE sr.client_id = 'client_a' AND af.id IS NULL
        """
    ) == 0


def test_canonical_knowledge_file_failure_rolls_back_source_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.knowledge_v2 import upsert_canonical_text_document
    from tests.test_source_registry_fail_closed_gate import _client, _db

    db = _db(tmp_path)
    _client(db)

    def fail_publish(*_args, **_kwargs) -> None:
        raise OSError("injected managed-file failure")

    monkeypatch.setattr(
        "app.services.knowledge_v2._publish_immutable_managed_text",
        fail_publish,
    )
    with pytest.raises(OSError, match="injected managed-file failure"):
        upsert_canonical_text_document(
            db,
            data_dir=tmp_path,
            client_id="client_a",
            canonical_kind="weekly_review_doc",
            origin_type="weekly_review",
            origin_id="review_a",
            title="周复盘",
            text="本周完成试点访谈，下周验证服务流程。",
            visible_category="战略陪伴",
            secondary_category="周复盘",
            created_at="2026-07-20T00:00:00+00:00",
            updated_at="2026-07-20T00:00:00+00:00",
            owner_user_id="user_a",
        )

    assert db.scalar("SELECT COUNT(*) FROM source_registry WHERE client_id='client_a'") == 0
    assert db.scalar("SELECT COUNT(*) FROM documents WHERE client_id='client_a'") == 0


def test_raw_knowledge_extraction_failure_compensates_receipt_and_placeholder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.knowledge_v2 import ingest_document_knowledge
    from tests.test_source_registry_fail_closed_gate import _client, _db

    db = _db(tmp_path)
    _client(db)
    source_path = tmp_path / "evidence.txt"
    source_path.write_text("客户确认六个月试点。", encoding="utf-8")
    db.execute(
        """
        INSERT INTO documents(id, client_id, title, path, kind, source, excerpt, tags_json, created_at)
        VALUES('doc_a', 'client_a', '测试资料', ?, 'txt', 'file_import', '', '[]', ?)
        """,
        (str(source_path), "2026-07-20T00:00:00+00:00"),
    )

    def fail_extract(*_args, **_kwargs):
        raise RuntimeError("injected extraction failure")

    monkeypatch.setattr("app.services.knowledge_v2.extract_document_with_metadata", fail_extract)
    with pytest.raises(RuntimeError, match="injected extraction failure"):
        ingest_document_knowledge(
            db,
            data_dir=tmp_path,
            client_id="client_a",
            import_id=None,
            document_id="doc_a",
            source_path=source_path,
            original_source_path=source_path,
            title="测试资料",
            kind="txt",
            source="file_import",
            fallback_excerpt="",
            created_at="2026-07-20T00:00:00+00:00",
            background_work_dispatcher=object(),
        )

    assert db.scalar("SELECT COUNT(*) FROM source_registry WHERE client_id='client_a'") == 0
    assert db.scalar("SELECT COUNT(*) FROM documents WHERE id='doc_a'") == 0


def test_legacy_document_read_cannot_cross_current_client_without_client_proof(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "legacy-read-cross-client")
        client_a = _client_record(client, "甲客户")
        _client_record(client, "乙客户")
        document_id, _ = _seed_document(client, tmp_path, client_a)

        response = client.get(f"/api/v1/documents/{document_id}/text")
        assert response.status_code in {400, 409}, response.text


def test_private_document_read_requires_owner_or_explicit_share(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        sandbox_id, organization_id = _workspace(client, "private-document-read")
        client_id = _client_record(client, "私有文档客户")
        document_id, _ = _seed_document(client, tmp_path, client_id, owner_user_id="user_owner")
        state = client.app.state.app_state
        state.db.execute(
            "UPDATE documents SET visibility_scope='private' WHERE id=?",
            (document_id,),
        )
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id=organization_id,
            user_id="user_other",
            primary_role="employee",
            online=False,
        )

        response = client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        )
        assert response.status_code in {401, 403}, response.text


def test_promoted_draft_cannot_be_adopted_into_a_second_side_effect(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "proposal-repeat-adoption")
        client_id = _client_record(client, "重复采纳客户")
        draft = _proposal(client, client_id)
        endpoint = f"/api/v1/data-center/proposal-drafts/{draft.id}/promote"

        first = client.post(
            endpoint,
            json={"promoteTo": "task", "createdBy": "user_owner"},
            headers=_headers(client_id, str(draft.revision or "")),
        )
        assert first.status_code == 200, first.text
        current_revision = str(first.json()["draft"]["revision"])
        second = client.post(
            endpoint,
            json={"promoteTo": "task", "createdBy": "user_owner"},
            headers=_headers(client_id, current_revision),
        )

        assert second.status_code == 409, second.text
        assert client.app.state.app_state.db.scalar(
            "SELECT COUNT(*) FROM tasks "
            "WHERE source_type='data_center_proposal_draft' AND source_id=?",
            (draft.id,),
        ) == 1


def test_document_overwrite_db_failure_has_zero_file_side_effect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docx import Document

    with _make_client(tmp_path / "data") as client:
        _workspace(client, "document-db-failure")
        client_id = _client_record(client, "文档原子性客户")
        document_id, path = _seed_document(client, tmp_path, client_id)
        opened = client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        )
        revision = str(opened.json()["revision"])
        state = client.app.state.app_state
        original_execute = state.db.execute

        def fail_metadata_update(query: str, params: tuple = ()) -> None:
            if "UPDATE documents SET title" in " ".join(str(query).split()):
                raise RuntimeError("injected document metadata failure")
            original_execute(query, params)

        monkeypatch.setattr(state.db, "execute", fail_metadata_update)
        response = client.patch(
            f"/api/v1/documents/{document_id}/content",
            json={"title": "失败后的标题", "content": "不应落盘的新正文"},
            headers=_headers(client_id, revision),
        )

        assert response.status_code == 500
        assert "旧版本正文" in "\n".join(paragraph.text for paragraph in Document(path).paragraphs)
        assert "不应落盘的新正文" not in "\n".join(paragraph.text for paragraph in Document(path).paragraphs)
