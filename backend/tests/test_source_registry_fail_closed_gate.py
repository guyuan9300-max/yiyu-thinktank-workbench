from __future__ import annotations

from pathlib import Path

import pytest

from app.db import Database
from app.services.contradiction_detector import insert_fact
from app.services.fact_extractor import AtomicFact
from app.services.ingest_pipeline import IngestMetadata, IngestPipeline, IngestRequest
from app.services.knowledge_v2 import ingest_document_knowledge, upsert_canonical_text_document
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID, ensure_sandbox_registry
from app.services.smart_file_import import commit_session
from app.services.source_envelope import (
    SourceEnvelope,
    SourceEnvelopeError,
    register_source_envelope,
)
from app.services.source_registry_store import register_source
from app.services.source_lifecycle import (
    SourceLifecycleError,
    load_authorized_active_source_versions,
)


NOW = "2026-07-20T00:00:00+00:00"


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "app.db")
    ensure_sandbox_registry(db)
    return db


def _client(db: Database, *, client_id: str = "client_a", sandbox_id: str = DEFAULT_LOCAL_SANDBOX_ID) -> None:
    db.execute(
        """
        INSERT INTO clients(id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at)
        VALUES(?, ?, '测试客户', '测试', '公益', '陪伴', '', '推进中', ?, ?)
        """,
        (client_id, sandbox_id, NOW, NOW),
    )


def _force_registration_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(*_args, **_kwargs):
        raise RuntimeError("injected source registry outage")

    monkeypatch.setattr("app.services.source_registry_store.register_source", _raise)


def test_source_envelope_rejects_cross_org_and_sandbox_before_insert(tmp_path: Path) -> None:
    db = _db(tmp_path)
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, cloud_api_url, cloud_instance_id,
            organization_id, organization_name, identity_state, identity_error,
            is_legacy_default, metadata_json, created_at, updated_at
        ) VALUES('sbx_org_a', 'organization', '组织甲', 'active', '', 'cloud_a',
                 'org_a', '组织甲', 'verified', '', 0, '{}', ?, ?)
        """,
        (NOW, NOW),
    )
    _client(db, sandbox_id="sbx_org_a")

    with pytest.raises(SourceEnvelopeError):
        register_source_envelope(
            db,
            SourceEnvelope(
                source_type="file_import",
                source_channel="local_workspace",
                client_id="client_a",
                org_id="org_b",
                content="跨组织",
            ),
        )
    with pytest.raises(SourceEnvelopeError):
        register_source_envelope(
            db,
            SourceEnvelope(
                source_type="file_import",
                source_channel="local_workspace",
                client_id="client_a",
                sandbox_id="sbx_other",
                content="跨沙箱",
            ),
        )

    assert db.scalar("SELECT COUNT(*) FROM source_registry") == 0


def test_register_source_reuses_exact_active_file_receipt(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)

    first = register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner="test-user",
        client_id="client_a",
        user_id="test-user",
        content="同一份示例仁慈资料",
        source_role="file",
        raw_reference="v2doc_doc_duplicate",
        strict_4_required=False,
    )
    second = register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner="test-user",
        client_id="client_a",
        user_id="test-user",
        content="同一份示例仁慈资料",
        source_role="file",
        raw_reference="v2doc_doc_duplicate",
        strict_4_required=False,
    )

    assert second == first
    assert db.scalar(
        """
        SELECT COUNT(*) FROM source_registry
         WHERE client_id='client_a'
           AND raw_reference='v2doc_doc_duplicate'
           AND status='active'
        """
    ) == 1


def test_source_envelope_reuses_exact_active_file_receipt(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)

    first = register_source_envelope(
        db,
        SourceEnvelope(
            source_type="file_import",
            source_channel="local_workspace",
            source_owner="test-user",
            client_id="client_a",
            user_id="test-user",
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            content="同一份示例仁慈资料",
            source_role="file",
            raw_reference="v2doc_doc_duplicate",
        ),
    )
    second = register_source_envelope(
        db,
        SourceEnvelope(
            source_type="file_import",
            source_channel="local_workspace",
            source_owner="test-user",
            client_id="client_a",
            user_id="test-user",
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            content="同一份示例仁慈资料",
            source_role="file",
            raw_reference="v2doc_doc_duplicate",
        ),
    )

    assert second == first
    assert db.scalar(
        """
        SELECT COUNT(*) FROM source_registry
         WHERE client_id='client_a'
           AND raw_reference='v2doc_doc_duplicate'
           AND status='active'
        """
    ) == 1


def test_source_envelope_rejects_ambiguous_active_file_receipts(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    for source_id, content_hash in (
        ("src_duplicate_a", "hash_a"),
        ("src_duplicate_b", "hash_b"),
    ):
        db.execute(
            """
            INSERT INTO source_registry(
                source_id, source_type, source_channel, source_owner,
                client_id, user_id, sandbox_id, cloud_instance_id,
                capture_time, visibility_scope, content_hash, version_id,
                source_role, raw_reference, status, created_at, updated_at,
                lifecycle_version
            ) VALUES(?, 'file_import', 'local_workspace', 'test-user',
                     'client_a', 'test-user', ?, '', ?, 'org', ?, 'v1',
                     'file', 'v2doc_doc_duplicate', 'active', ?, ?, 1)
            """,
            (source_id, DEFAULT_LOCAL_SANDBOX_ID, NOW, content_hash, NOW, NOW),
        )

    with pytest.raises(SourceEnvelopeError, match="ambiguous active file receipts"):
        register_source_envelope(
            db,
            SourceEnvelope(
                source_type="file_import",
                source_channel="local_workspace",
                source_owner="test-user",
                client_id="client_a",
                user_id="test-user",
                sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
                content="新的资料内容",
                source_role="file",
                raw_reference="v2doc_doc_duplicate",
            ),
        )


def test_source_envelope_rejects_different_content_on_active_file_slot(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    register_source_envelope(
        db,
        SourceEnvelope(
            source_type="file_import",
            source_channel="local_workspace",
            source_owner="test-user",
            client_id="client_a",
            user_id="test-user",
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            content="旧资料内容",
            source_role="file",
            raw_reference="v2doc_doc_duplicate",
        ),
    )

    with pytest.raises(SourceEnvelopeError, match="different active source receipt"):
        register_source_envelope(
            db,
            SourceEnvelope(
                source_type="file_import",
                source_channel="local_workspace",
                source_owner="test-user",
                client_id="client_a",
                user_id="test-user",
                sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
                content="新的资料内容",
                source_role="file",
                raw_reference="v2doc_doc_duplicate",
            ),
        )


def test_active_source_version_loader_rejects_duplicate_active_raw_reference(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    for source_id in ("src_duplicate_a", "src_duplicate_b"):
        db.execute(
            """
            INSERT INTO source_registry(
                source_id, source_type, source_channel, source_owner,
                client_id, user_id, org_id, sandbox_id, cloud_instance_id,
                capture_time, visibility_scope, content_hash, version_id,
                source_role, raw_reference, status, created_at, updated_at,
                lifecycle_version
            ) VALUES(?, 'file_import', 'local_workspace', 'test-user',
                     'client_a', 'test-user', '', ?, '', ?, 'org', ?,
                     'v1', 'file', 'v2doc_doc_duplicate', 'active', ?, ?, 1)
            """,
            (
                source_id,
                DEFAULT_LOCAL_SANDBOX_ID,
                NOW,
                f"hash_{source_id}",
                NOW,
                NOW,
            ),
        )

    with pytest.raises(SourceLifecycleError) as exc:
        load_authorized_active_source_versions(
            db,
            actor_scope={
                "actor_id": "system:test",
                "organization_id": "",
                "sandbox_id": DEFAULT_LOCAL_SANDBOX_ID,
                "client_id": "client_a",
            },
            source_ids=("src_duplicate_a", "src_duplicate_b"),
        )

    assert exc.value.code == "source_lineage_ambiguous"


def test_ingest_pipeline_registration_failure_writes_no_active_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)
    pipeline = IngestPipeline(db, ai=None)
    _force_registration_failure(monkeypatch)

    with pytest.raises(SourceEnvelopeError):
        pipeline.ingest(
            IngestRequest(
                path="workbench_file",
                client_id="client_a",
                subject_text="项目甲",
                attribute="阶段",
                value_text="试点",
                metadata=IngestMetadata(
                    source_type="client_internal_doc",
                    content_role="fact",
                ),
            )
        )

    assert db.scalar("SELECT COUNT(*) FROM atomic_facts WHERE status='active'") == 0


def test_ingest_pipeline_success_persists_verified_source_receipt(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    pipeline = IngestPipeline(
        db,
        ai=None,
        v25_auto_derive=False,
        v25_auto_conflict=False,
    )

    result = pipeline.ingest(
        IngestRequest(
            path="workbench_file",
            client_id="client_a",
            subject_text="项目甲",
            attribute="阶段",
            value_text="试点",
            metadata=IngestMetadata(
                source_type="client_internal_doc",
                content_role="fact",
                actor_type="human",
                actor_id="user_a",
            ),
        )
    )

    row = db.fetchone(
        """
        SELECT af.source_registry_id, sr.client_id, sr.sandbox_id, sr.status
          FROM atomic_facts af
          JOIN source_registry sr ON sr.source_id = af.source_registry_id
         WHERE af.id = ?
        """,
        (result.fact_id,),
    )
    assert row is not None
    assert row["source_registry_id"]
    assert row["client_id"] == "client_a"
    assert row["sandbox_id"] == DEFAULT_LOCAL_SANDBOX_ID
    assert row["status"] == "active"


def test_contradiction_detector_registration_failure_does_not_insert_or_touch_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)
    fact = AtomicFact(
        subject_text="预算",
        attribute="金额",
        value_text="30万元",
        value_normalized="300000",
        evidence_text="原文",
        confidence=0.9,
    )
    _force_registration_failure(monkeypatch)

    with pytest.raises(SourceEnvelopeError):
        insert_fact(db.conn, client_id="client_a", fact=fact, now=NOW)

    assert db.scalar("SELECT COUNT(*) FROM atomic_facts WHERE status='active'") == 0


def test_smart_import_registration_failure_rolls_back_entire_transaction_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)
    db.execute(
        """
        INSERT INTO import_story_sessions(
            id, sandbox_id, client_id, narrator_user_id, title, status,
            total_chunks, total_files, created_at, updated_at
        ) VALUES('session_a', ?, 'client_a', 'user_a', '测试导入', 'ready_for_review',
                 0, 0, ?, ?)
        """,
        (DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
    )
    plan = {
        "entities": [{"name": "李老师", "kind": "person"}],
        "opinions": [{"holder": "李老师", "subject": "试点", "polarity": "支持", "raw_quote": "同意"}],
        "commitments": [],
        "risk_signals": [],
        "events": [],
        "files_classified": [],
    }
    monkeypatch.setattr(
        "app.services.smart_file_import.aggregate_session_to_plan",
        lambda *_args, **_kwargs: plan,
    )
    _force_registration_failure(monkeypatch)

    with pytest.raises(SourceEnvelopeError):
        commit_session(
            db,
            None,
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            session_id="session_a",
            data_dir=tmp_path,
            background_work_dispatcher=object(),
            background_work_registry=object(),
        )

    assert db.scalar("SELECT COUNT(*) FROM entities WHERE client_id='client_a'") == 0
    assert db.scalar("SELECT COUNT(*) FROM atomic_facts WHERE client_id='client_a'") == 0
    assert db.fetchone("SELECT status FROM import_story_sessions WHERE id='session_a'")["status"] == "ready_for_review"

    db.conn.close()
    reopened = Database(tmp_path / "app.db")
    assert reopened.scalar("SELECT COUNT(*) FROM entities WHERE client_id='client_a'") == 0
    assert reopened.scalar("SELECT COUNT(*) FROM atomic_facts WHERE client_id='client_a'") == 0


def test_knowledge_registration_failure_removes_pending_document_and_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)
    source_path = tmp_path / "evidence.txt"
    source_path.write_text("客户确认六个月试点。", encoding="utf-8")
    db.execute(
        """
        INSERT INTO documents(id, client_id, title, path, kind, source, excerpt, tags_json, created_at)
        VALUES('doc_a', 'client_a', '测试资料', ?, 'txt', 'file_import', '', '[]', ?)
        """,
        (str(source_path), NOW),
    )
    _force_registration_failure(monkeypatch)

    with pytest.raises(SourceEnvelopeError):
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
            created_at=NOW,
            background_work_dispatcher=object(),
        )

    assert db.scalar("SELECT COUNT(*) FROM documents WHERE id='doc_a'") == 0
    assert db.scalar("SELECT COUNT(*) FROM v2_documents WHERE document_id='doc_a'") == 0
    assert db.scalar("SELECT COUNT(*) FROM v2_chunks WHERE v2_document_id='v2doc_doc_a'") == 0

    db.conn.close()
    reopened = Database(tmp_path / "app.db")
    assert reopened.scalar("SELECT COUNT(*) FROM documents WHERE id='doc_a'") == 0
    assert reopened.scalar("SELECT COUNT(*) FROM v2_documents WHERE document_id='doc_a'") == 0
    assert reopened.scalar("SELECT COUNT(*) FROM v2_chunks WHERE v2_document_id='v2doc_doc_a'") == 0


def test_canonical_knowledge_registration_failure_prevents_all_searchable_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)
    _force_registration_failure(monkeypatch)

    with pytest.raises(SourceEnvelopeError):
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
            created_at=NOW,
            updated_at=NOW,
            owner_user_id="user_a",
        )

    assert db.scalar("SELECT COUNT(*) FROM documents WHERE client_id='client_a'") == 0
    assert db.scalar("SELECT COUNT(*) FROM v2_documents WHERE client_id='client_a'") == 0
    assert db.scalar("SELECT COUNT(*) FROM v2_sections") == 0
    assert db.scalar("SELECT COUNT(*) FROM v2_chunks") == 0
