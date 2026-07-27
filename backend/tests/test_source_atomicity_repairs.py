from __future__ import annotations

from pathlib import Path

import pytest

from app.db import Database
from app.services.contradiction_detector import insert_fact
from app.services.consultation_context_access import (
    read_authorized_consultation_atomic_facts,
)
from app.services.fact_extractor import AtomicFact
from app.services.ingest_pipeline import IngestMetadata, IngestPipeline, IngestRequest
from app.services.knowledge_v2 import (
    _system_document_path,
    fetch_document_cards,
    ingest_document_knowledge,
    materialize_workspace_native_documents,
    retrieve_knowledge_bundle,
    upsert_canonical_text_document,
)
from app.services.data_center_access import DataCenterAccessContext
from app.services.derived_projection_access import (
    ProjectionDependency,
    authorize_derived_projection,
    replace_projection_dependencies_in_transaction,
)
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID
from app.services.shared_document_lineage import (
    eligible_shared_document_reference_ids,
)
from app.services.task_context_brief_engine import build_task_context_brief_material_pack
from app.services.vector_projection import capture_projection_dataset, resolve_projection_scope
from app.services.workspace_answer_source_authority import (
    SOURCE_EVIDENCE_INVALIDATED,
    workspace_answer_source_failure,
)
from tests.test_source_registry_fail_closed_gate import NOW, _client, _db


def _insert_judgment(
    db: Database,
    *,
    judgment_id: str,
    summary: str,
    invalidated_by: str = "",
    status: str = "awaiting_review",
) -> None:
    db.execute(
        """
        INSERT INTO judgment_versions(
            id, client_id, target_type, target_id, topic, version, status,
            summary, evidence_ids_json, risk_level, confidence, created_at,
            updated_at, authority_level, invalidated_by
        ) VALUES(?, 'client_a', 'client', 'client_a', ?, 1, ?, ?, '[]',
                 'medium', 'medium', ?, ?, 'candidate', ?)
        """,
        (judgment_id, judgment_id, status, summary, NOW, NOW, invalidated_by),
    )


def _request() -> IngestRequest:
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


def _insert_judgment_task(db: Database, *, token: str) -> None:
    db.execute(
        "INSERT INTO task_lists(id, name, color, sort_order, is_default) "
        "VALUES('list_judgment', '判断复核', '#5B7BFE', 0, 1)"
    )
    db.execute(
        """
        INSERT INTO tasks(
            id, title, description, status, priority, list_id, creator_id,
            owner_name, progress_status, ddl, due_date, duration_minutes,
            scope_mode, client_id, current_blocker, next_action, recent_decision,
            evidence_count, source_type, tags_json, tag_ids_json, created_at, updated_at
        ) VALUES(
            'task_judgment', ?, ?, 'todo', 'high', 'list_judgment',
            'test_local_operator', '测试负责人', 'todo', '', '2026-07-31', 60,
            'COLLAB_SHARED', 'client_a', '', '核对判断依据', '', 0, 'manual',
            '[]', '[]', ?, ?
        )
        """,
        (f"{token}判断复核", f"请核对{token}的当前判断", NOW, NOW),
    )


def test_ingest_fact_failure_rolls_back_then_retry_is_single_and_restart_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)
    pipeline = IngestPipeline(db, ai=None, v25_auto_derive=False, v25_auto_conflict=False)
    original_execute = db.execute

    def fail_fact(query: str, params: tuple = ()) -> None:
        if "INSERT INTO atomic_facts" in " ".join(str(query).split()):
            raise RuntimeError("injected first fact failure")
        original_execute(query, params)

    monkeypatch.setattr(db, "execute", fail_fact)
    with pytest.raises(RuntimeError, match="injected first fact failure"):
        pipeline.ingest(_request())
    monkeypatch.setattr(db, "execute", original_execute)

    result = pipeline.ingest(_request())
    assert result.written is True
    assert db.scalar("SELECT COUNT(*) FROM source_registry WHERE client_id='client_a'") == 1
    assert db.scalar("SELECT COUNT(*) FROM atomic_facts WHERE client_id='client_a'") == 1

    db.conn.close()
    reopened = Database(tmp_path / "app.db")
    assert reopened.scalar("SELECT COUNT(*) FROM source_registry WHERE client_id='client_a'") == 1
    assert reopened.scalar("SELECT COUNT(*) FROM atomic_facts WHERE client_id='client_a'") == 1


def test_contradiction_duplicate_is_idempotent_across_restart(tmp_path: Path) -> None:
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
    first_id = insert_fact(db.conn, client_id="client_a", fact=fact, now=NOW)
    db.conn.commit()
    second_id = insert_fact(db.conn, client_id="client_a", fact=fact, now=NOW)
    db.conn.commit()
    assert second_id == first_id

    db.conn.close()
    reopened = Database(tmp_path / "app.db")
    assert reopened.scalar("SELECT COUNT(*) FROM source_registry WHERE client_id='client_a'") == 1
    assert reopened.scalar("SELECT COUNT(*) FROM atomic_facts WHERE client_id='client_a'") == 1


def test_native_materialization_is_idempotent_and_excludes_invalidated_judgments(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _client(db)
    _insert_judgment(
        db,
        judgment_id="judgment_current",
        summary="当前仍待验证的战略判断。",
    )
    _insert_judgment(
        db,
        judgment_id="judgment_old",
        summary="已经被新版本推翻的旧判断。",
        invalidated_by="judgment_current",
    )

    first = materialize_workspace_native_documents(
        db, data_dir=tmp_path, client_id="client_a"
    )
    second = materialize_workspace_native_documents(
        db, data_dir=tmp_path, client_id="client_a"
    )

    assert first["judgment_doc"] == 1
    assert second["judgment_doc"] == 1
    assert db.scalar(
        "SELECT COUNT(*) FROM documents WHERE canonical_kind='judgment_doc'"
    ) == 1
    assert db.scalar(
        "SELECT COUNT(*) FROM documents WHERE origin_id='judgment_old'"
    ) == 0
    assert db.scalar(
        """
        SELECT COUNT(*) FROM source_registry
         WHERE client_id='client_a' AND source_channel='canonical_judgment_doc'
        """
    ) == 1


def test_materialized_judgment_is_retired_when_later_version_invalidates_it(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _client(db)
    old_text = "红松桥方案必须暂停，这是旧判断的唯一暗号。"
    new_text = "蓝鲸港方案继续推进，这是新判断的唯一暗号。"
    _insert_judgment(db, judgment_id="judgment_v1", summary=old_text)

    materialize_workspace_native_documents(db, data_dir=tmp_path, client_id="client_a")
    old_projection = db.fetchone(
        """
        SELECT d.id AS document_id, vd.id AS v2_document_id,
               kd.id AS knowledge_document_id, sr.source_id
          FROM documents d
          JOIN v2_documents vd ON vd.document_id=d.id AND vd.client_id=d.client_id
          JOIN knowledge_documents kd ON kd.document_id=d.id AND kd.client_id=d.client_id
          JOIN source_registry sr ON sr.client_id=vd.client_id AND sr.raw_reference=vd.id
         WHERE d.client_id='client_a' AND d.origin_id='judgment_v1'
           AND sr.status='active'
        """
    )
    assert old_projection is not None
    old_document_id = str(old_projection["document_id"])
    old_v2_document_id = str(old_projection["v2_document_id"])
    old_knowledge_document_id = str(old_projection["knowledge_document_id"])
    old_source_id = str(old_projection["source_id"])

    access = DataCenterAccessContext(
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        viewer_user_id="test_local_operator",
        role="admin",
    )
    before = retrieve_knowledge_bundle(
        db, tmp_path, "client_a", "红松桥方案", access_context=access
    )
    assert old_text in before.context_text

    _insert_judgment(db, judgment_id="judgment_v2", summary=new_text)
    db.execute(
        """
        UPDATE judgment_versions
           SET invalidated_by='judgment_v2', status='superseded', updated_at=?
         WHERE id='judgment_v1' AND client_id='client_a'
        """,
        ("2026-07-20T01:00:00+00:00",),
    )

    materialize_workspace_native_documents(db, data_dir=tmp_path, client_id="client_a")

    assert db.fetchone(
        "SELECT status FROM source_registry WHERE source_id=?", (old_source_id,)
    )["status"] == "superseded"
    assert tuple(
        db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
            (old_document_id,),
        )
    ) == ("superseded", 0)
    assert tuple(
        db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM v2_documents WHERE id=?",
            (old_v2_document_id,),
        )
    ) == ("superseded", 0)
    assert db.scalar(
        """
        SELECT COUNT(*)
          FROM source_registry sr
          JOIN v2_documents vd ON vd.id=sr.raw_reference
          JOIN documents d ON d.id=vd.document_id
         WHERE d.origin_id='judgment_v2' AND sr.status='active'
        """
    ) == 1

    after = retrieve_knowledge_bundle(
        db, tmp_path, "client_a", "红松桥方案", access_context=access
    )
    current = retrieve_knowledge_bundle(
        db, tmp_path, "client_a", "蓝鲸港方案", access_context=access
    )
    assert old_text not in after.context_text
    assert old_document_id not in {
        item.knowledge_document_id for item in after.citations
    }
    assert new_text in current.context_text

    # 反对性场景：即使落后的缓存/索引错误地把三个投影都标回 active，最终读取门
    # 仍必须回查 judgment_versions，不能让已经失效的业务判断复活。
    db.execute(
        "UPDATE source_registry SET status='active' WHERE source_id=?",
        (old_source_id,),
    )
    db.execute(
        "UPDATE documents SET lifecycle_status='active', is_searchable=1 WHERE id=?",
        (old_document_id,),
    )
    db.execute(
        "UPDATE v2_documents SET lifecycle_status='active', is_searchable=1 WHERE id=?",
        (old_v2_document_id,),
    )
    db.execute(
        "UPDATE knowledge_documents SET lifecycle_status='current' WHERE document_id=?",
        (old_document_id,),
    )
    stale_projection = retrieve_knowledge_bundle(
        db, tmp_path, "client_a", "红松桥方案", access_context=access
    )
    assert old_text not in stale_projection.context_text
    assert old_document_id not in {
        item.knowledge_document_id for item in stale_projection.citations
    }


def test_invalidated_judgment_is_blocked_by_all_read_gates_before_maintenance(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _client(db)
    token = "红松桥方案"
    old_text = f"{token}必须暂停，这是旧判断的唯一暗号。"
    _insert_judgment(db, judgment_id="judgment_window_v1", summary=old_text)
    _insert_judgment_task(db, token=token)
    materialize_workspace_native_documents(db, data_dir=tmp_path, client_id="client_a")

    old_projection = db.fetchone(
        """
        SELECT d.id AS document_id, vd.id AS v2_document_id,
               kd.id AS knowledge_document_id, sr.source_id
          FROM documents d
          JOIN v2_documents vd ON vd.document_id=d.id AND vd.client_id=d.client_id
          JOIN knowledge_documents kd ON kd.document_id=d.id AND kd.client_id=d.client_id
          JOIN source_registry sr ON sr.client_id=vd.client_id AND sr.raw_reference=vd.id
         WHERE d.client_id='client_a' AND d.origin_id='judgment_window_v1'
           AND sr.status='active'
        """
    )
    assert old_projection is not None
    old_document_id = str(old_projection["document_id"])
    old_v2_document_id = str(old_projection["v2_document_id"])
    old_knowledge_document_id = str(old_projection["knowledge_document_id"])
    old_source_id = str(old_projection["source_id"])
    # Make the public lineage fully explicit so this test exercises its judgment
    # gate rather than failing earlier on an absent owner.
    db.execute(
        "UPDATE sandboxes SET organization_id='' WHERE id=?",
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    db.execute(
        "UPDATE source_registry SET source_owner='test_local_operator', "
        "user_id='test_local_operator', org_id='', sandbox_id=? WHERE source_id=?",
        (DEFAULT_LOCAL_SANDBOX_ID, old_source_id),
    )
    db.execute(
        "UPDATE documents SET owner_user_id='test_local_operator' WHERE id=?",
        (old_document_id,),
    )
    db.execute(
        "UPDATE v2_documents SET owner_user_id='test_local_operator' WHERE id=?",
        (old_v2_document_id,),
    )
    db.execute(
        """
            INSERT INTO atomic_facts(
                id, client_id, subject_text, attribute, value_text, value_normalized,
                confidence, source_v2_document_id, evidence_text,
                verification_status, status, created_at, updated_at
            ) VALUES(
                'fact_judgment_window', 'client_a', '红松桥方案', '当前结论', ?, ?,
                0.95, ?, ?, 'verified', 'active', ?, ?
            )
        """,
        (old_text, old_text, old_v2_document_id, old_text, NOW, NOW),
    )

    access = DataCenterAccessContext(
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        viewer_user_id="test_local_operator",
        role="admin",
    )

    before_pack = build_task_context_brief_material_pack(db, "task_judgment")
    assert any(
        str(item.get("sourceId") or "").startswith(f"{old_v2_document_id}:")
        for item in before_pack["dataCenterDocumentChunks"]
    )
    scope = resolve_projection_scope(db, "client_a")
    assert old_v2_document_id in {
        str(row["id"]) for row in capture_projection_dataset(db, scope).documents
    }
    assert old_v2_document_id in eligible_shared_document_reference_ids(
        db,
        reference_ids=[old_v2_document_id],
        client_id="client_a",
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
    )
    assert {
        str(row["id"])
        for row in read_authorized_consultation_atomic_facts(
            db,
            client_id="client_a",
            access_context=access,
            keywords=[token],
            limit=10,
        )
    } == {"fact_judgment_window"}
    assert workspace_answer_source_failure(
        db,
        client_id="client_a",
        evidence=[{"documentId": old_knowledge_document_id}],
    ) is None
    db.run_in_transaction(
        lambda connection: replace_projection_dependencies_in_transaction(
            db,
            connection,
            projection_type="judgment-window-cache",
            projection_id="judgment-window-cache-v1",
            client_id="client_a",
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            organization_id="",
            authorized_at=NOW,
            source_dependencies=(),
            entity_dependencies=(
                ProjectionDependency(
                    "judgment_version",
                    "judgment_window_v1",
                    NOW,
                ),
            ),
        )
    )
    assert authorize_derived_projection(
        db,
        projection_type="judgment-window-cache",
        projection_id="judgment-window-cache-v1",
        client_id="client_a",
    ).allowed

    _insert_judgment(
        db,
        judgment_id="judgment_window_v2",
        summary="蓝鲸港方案继续推进，这是替代判断。",
    )
    db.execute(
        """
        UPDATE judgment_versions
           SET invalidated_by='judgment_window_v2', status='superseded', updated_at=?
         WHERE id='judgment_window_v1' AND client_id='client_a'
        """,
        ("2026-07-20T02:00:00+00:00",),
    )

    # Deliberately do not call materialize_workspace_native_documents here.
    # Physical stale rows are still active, yet every ordinary/derived read must
    # immediately consult judgment_versions and fail closed.
    assert db.fetchone(
        "SELECT status FROM source_registry WHERE source_id=?", (old_source_id,)
    )["status"] == "active"
    assert db.fetchone(
        "SELECT lifecycle_status FROM v2_documents WHERE id=?", (old_v2_document_id,)
    )["lifecycle_status"] == "active"

    after_pack = build_task_context_brief_material_pack(db, "task_judgment")
    assert not any(
        str(item.get("sourceId") or "").startswith(f"{old_v2_document_id}:")
        for item in after_pack["dataCenterDocumentChunks"]
    )
    assert old_v2_document_id not in {
        str(row["id"]) for row in capture_projection_dataset(db, scope).documents
    }
    assert old_v2_document_id not in eligible_shared_document_reference_ids(
        db,
        reference_ids=[old_v2_document_id],
        client_id="client_a",
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
    )
    assert read_authorized_consultation_atomic_facts(
        db,
        client_id="client_a",
        access_context=access,
        keywords=[token],
        limit=10,
    ) == []
    assert workspace_answer_source_failure(
        db,
        client_id="client_a",
        evidence=[{"documentId": old_knowledge_document_id}],
    ) == SOURCE_EVIDENCE_INVALIDATED
    cache_authorization = authorize_derived_projection(
        db,
        projection_type="judgment-window-cache",
        projection_id="judgment-window-cache-v1",
        client_id="client_a",
    )
    assert cache_authorization.allowed is False
    assert cache_authorization.reason == "entity_dependency_changed"
    bundle = retrieve_knowledge_bundle(
        db, tmp_path, "client_a", token, access_context=access
    )
    assert old_text not in bundle.context_text


def test_judgment_retirement_batch_rolls_back_all_rows_then_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)
    _insert_judgment(db, judgment_id="judgment_batch_a", summary="批次判断甲。")
    _insert_judgment(db, judgment_id="judgment_batch_b", summary="批次判断乙。")
    materialize_workspace_native_documents(db, data_dir=tmp_path, client_id="client_a")
    db.execute(
        """
        UPDATE judgment_versions
           SET status='rejected', updated_at=?
         WHERE id IN ('judgment_batch_a', 'judgment_batch_b')
        """,
        ("2026-07-20T03:00:00+00:00",),
    )

    import app.services.source_lifecycle as source_lifecycle

    real_revoke = source_lifecycle.revoke_active_source_in_transaction
    calls = 0

    def fail_on_second_revoke(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = real_revoke(*args, **kwargs)
        if calls == 2:
            raise RuntimeError("injected second judgment retirement failure")
        return result

    monkeypatch.setattr(
        source_lifecycle,
        "revoke_active_source_in_transaction",
        fail_on_second_revoke,
    )
    with pytest.raises(RuntimeError, match="injected second judgment retirement failure"):
        materialize_workspace_native_documents(
            db, data_dir=tmp_path, client_id="client_a"
        )

    # The first retirement happened before the injected second-row failure, but
    # the enclosing batch transaction must have restored both rows.
    assert db.scalar(
        """
        SELECT COUNT(*) FROM source_registry sr
        JOIN v2_documents vd ON vd.id=sr.raw_reference
        JOIN documents d ON d.id=vd.document_id
        WHERE d.origin_id IN ('judgment_batch_a', 'judgment_batch_b')
          AND sr.status='active'
        """
    ) == 2
    assert db.scalar(
        """
        SELECT COUNT(*) FROM documents
        WHERE origin_id IN ('judgment_batch_a', 'judgment_batch_b')
          AND lifecycle_status='active' AND is_searchable=1
        """
    ) == 2

    monkeypatch.setattr(
        source_lifecycle,
        "revoke_active_source_in_transaction",
        real_revoke,
    )
    materialize_workspace_native_documents(db, data_dir=tmp_path, client_id="client_a")
    assert db.scalar(
        """
        SELECT COUNT(*) FROM source_registry sr
        JOIN v2_documents vd ON vd.id=sr.raw_reference
        JOIN documents d ON d.id=vd.document_id
        WHERE d.origin_id IN ('judgment_batch_a', 'judgment_batch_b')
          AND sr.status='active'
        """
    ) == 0
    assert db.scalar(
        """
        SELECT COUNT(*) FROM documents
        WHERE origin_id IN ('judgment_batch_a', 'judgment_batch_b')
          AND lifecycle_status='revoked' AND is_searchable=0
        """
    ) == 2


def test_read_time_materialization_cannot_reactivate_revoked_canonical_source(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _client(db)
    _insert_judgment(
        db,
        judgment_id="judgment_revoked",
        summary="这一判断随后被用户明确撤销。",
    )
    materialize_workspace_native_documents(db, data_dir=tmp_path, client_id="client_a")
    document = db.fetchone(
        "SELECT id FROM documents WHERE origin_id='judgment_revoked'"
    )
    assert document is not None
    document_id = str(document["id"])
    v2_document_id = f"v2doc_{document_id}"
    source = db.fetchone(
        "SELECT source_id FROM source_registry WHERE raw_reference=? AND status='active'",
        (v2_document_id,),
    )
    assert source is not None
    source_id = str(source["source_id"])
    db.execute(
        "UPDATE source_registry SET status='revoked' WHERE source_id=?",
        (source_id,),
    )
    db.execute(
        "UPDATE documents SET lifecycle_status='revoked', is_searchable=0 WHERE id=?",
        (document_id,),
    )
    db.execute(
        "UPDATE v2_documents SET lifecycle_status='revoked', is_searchable=0 WHERE id=?",
        (v2_document_id,),
    )

    result = materialize_workspace_native_documents(
        db, data_dir=tmp_path, client_id="client_a"
    )

    assert result["judgment_doc"] == 0
    assert db.scalar(
        "SELECT COUNT(*) FROM source_registry WHERE raw_reference=?", (v2_document_id,)
    ) == 1
    assert db.scalar(
        "SELECT COUNT(*) FROM source_registry WHERE raw_reference=? AND status='active'",
        (v2_document_id,),
    ) == 0
    assert db.scalar(
        "SELECT is_searchable FROM documents WHERE id=?", (document_id,)
    ) == 0
    assert db.scalar(
        "SELECT is_searchable FROM v2_documents WHERE id=?", (v2_document_id,)
    ) == 0


def test_canonical_immutable_publish_failure_preserves_old_file_and_leaves_no_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)
    managed_path = _system_document_path(
        tmp_path, "client_a", "weekly_review_doc", "review_a", "周复盘"
    )
    managed_path.write_text("旧版内容\n", encoding="utf-8")
    def fail_link(_source: Path, _target: Path) -> None:
        raise OSError("injected immutable publish failure")

    monkeypatch.setattr("app.services.knowledge_v2.os.link", fail_link)
    with pytest.raises(OSError, match="injected immutable publish failure"):
        upsert_canonical_text_document(
            db,
            data_dir=tmp_path,
            client_id="client_a",
            canonical_kind="weekly_review_doc",
            origin_type="weekly_review",
            origin_id="review_a",
            title="周复盘",
            text="新版内容",
            visible_category="战略陪伴",
            secondary_category="周复盘",
            created_at=NOW,
            updated_at=NOW,
            owner_user_id="user_a",
        )

    assert managed_path.read_text(encoding="utf-8") == "旧版内容\n"
    assert list(tmp_path.rglob("*.staged")) == []
    assert db.scalar("SELECT COUNT(*) FROM source_registry WHERE client_id='client_a'") == 0
    assert db.scalar("SELECT COUNT(*) FROM documents WHERE client_id='client_a'") == 0


def test_raw_extraction_failure_preserves_original_and_restart_has_no_orphan(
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
            created_at=NOW,
            background_work_dispatcher=object(),
        )

    assert source_path.read_text(encoding="utf-8") == "客户确认六个月试点。"
    db.conn.close()
    reopened = Database(tmp_path / "app.db")
    assert reopened.scalar("SELECT COUNT(*) FROM source_registry WHERE client_id='client_a'") == 0
    assert reopened.scalar("SELECT COUNT(*) FROM documents WHERE id='doc_a'") == 0
    assert reopened.scalar("SELECT COUNT(*) FROM v2_documents WHERE document_id='doc_a'") == 0


def test_raw_import_keeps_one_source_identity_through_card_and_retrieval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实文件主线：来源回执、资料名片和检索证据必须指向同一份文档。"""

    db = _db(tmp_path)
    _client(db)
    db.execute(
        """
        INSERT INTO operators(id, name, role, team, color, is_current, created_at, updated_at)
        VALUES('test_local_operator', '测试负责人', 'admin', '测试', '#5B7BFE', 1, ?, ?)
        """,
        (NOW, NOW),
    )
    db.set_setting("current_operator_id", "test_local_operator")
    source_path = tmp_path / "real-evidence.txt"
    source_path.write_text(
        "示例仁慈项目证据：萤火虫课程已经覆盖三所学校，下一阶段需要验证教师留存率。",
        encoding="utf-8",
    )
    db.execute(
        """
        INSERT INTO documents(id, client_id, title, path, kind, source, excerpt, tags_json, created_at)
        VALUES('doc_real', 'client_a', '示例仁慈项目证据', ?, 'txt', 'file_import', '', '[]', ?)
        """,
        (str(source_path), NOW),
    )
    # 本测试验证 SQLite 主干；向量接入由知识检索的独立合同测试覆盖。
    monkeypatch.setattr(
        "app.services.knowledge_base.upsert_master_index_record",
        lambda *_args, **_kwargs: None,
    )

    result = ingest_document_knowledge(
        db,
        data_dir=tmp_path,
        client_id="client_a",
        import_id=None,
        document_id="doc_real",
        source_path=source_path,
        original_source_path=source_path,
        title="示例仁慈项目证据",
        kind="txt",
        source="file_import",
        fallback_excerpt="",
        created_at=NOW,
        background_work_dispatcher=object(),
    )

    source_row = db.fetchone(
        """
        SELECT source_id, client_id, sandbox_id, raw_reference, status, user_id, source_owner
          FROM source_registry
         WHERE client_id = 'client_a' AND raw_reference = ?
        """,
        (result["knowledge_document_id"],),
    )
    assert source_row is not None
    assert source_row["sandbox_id"] == DEFAULT_LOCAL_SANDBOX_ID
    assert source_row["status"] == "active"
    assert source_row["user_id"] == "test_local_operator"
    assert source_row["source_owner"] == "test_local_operator"
    assert db.fetchone("SELECT owner_user_id FROM documents WHERE id='doc_real'")["owner_user_id"] == "test_local_operator"
    assert db.fetchone("SELECT owner_user_id FROM v2_documents WHERE document_id='doc_real'")["owner_user_id"] == "test_local_operator"

    access = DataCenterAccessContext(
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        viewer_user_id="test_local_operator",
        role="admin",
    )
    cards = fetch_document_cards(db, "client_a", tmp_path, access_context=access)
    assert [(card["documentId"], card["title"]) for card in cards] == [
        ("doc_real", "示例仁慈项目证据")
    ]

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_a",
        "教师留存率",
        access_context=access,
        allowed_document_ids=["doc_real"],
    )
    assert {item.knowledge_document_id for item in bundle.citations} == {"doc_real"}
    assert "三所学校" in bundle.context_text

    duplicate_path = tmp_path / "same-content-new-name.txt"
    duplicate_path.write_bytes(source_path.read_bytes())
    db.execute(
        """
        INSERT INTO documents(id, client_id, title, path, kind, source, excerpt, tags_json, created_at)
        VALUES('doc_real_duplicate', 'client_a', '另一文件名', ?, 'txt', 'file_import', '', '[]', ?)
        """,
        (str(duplicate_path), NOW),
    )
    duplicate_result = ingest_document_knowledge(
        db,
        data_dir=tmp_path,
        client_id="client_a",
        import_id=None,
        document_id="doc_real_duplicate",
        source_path=duplicate_path,
        original_source_path=duplicate_path,
        title="另一文件名",
        kind="txt",
        source="file_import",
        fallback_excerpt="",
        created_at=NOW,
        background_work_dispatcher=object(),
    )
    assert duplicate_result["dedup_skipped"] is True
    assert duplicate_result["dedup_reason"] == "content_hash"
    assert db.scalar("SELECT COUNT(*) FROM v2_documents WHERE client_id='client_a'") == 1
    assert db.scalar("SELECT COUNT(*) FROM source_registry WHERE client_id='client_a'") == 1
