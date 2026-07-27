from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.services import knowledge_base
from app.services.data_center_access import DataCenterAccessContext
from app.services.knowledge_v2 import retrieve_knowledge_bundle
from app.services.plan_executor import ExactDeepReadError, _attach_exact_deep_reading
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID
from app.services.source_envelope import SourceEnvelope, register_source_envelope


def _access_context(*, sandbox_id: str = DEFAULT_LOCAL_SANDBOX_ID) -> DataCenterAccessContext:
    return DataCenterAccessContext(
        sandbox_id=sandbox_id,
        viewer_user_id="test_local_operator",
        role="admin",
    )


def _insert_searchable_document(
    db: Database,
    *,
    source_path: Path,
    document_id: str,
    title: str,
    section_text: str,
    v2_document_id: str | None = None,
    authorize_for_read: bool = True,
) -> None:
    resolved_v2_document_id = v2_document_id or f"v2_{document_id}"
    source_path.write_text(section_text, encoding="utf-8")
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            document_family_id, canonical_kind, origin_id, organization_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable,
            content_search_eligible, owner_user_id
        )
        VALUES(?, 'client_1', ?, ?, 'txt', 'file_import', ?, '[]',
               '2026-07-19T00:00:00', ?, 'raw_file', ?, '',
               'project_public', 'work', 'active', 1, 1, '')
        """,
        (
            document_id,
            title,
            str(source_path),
            section_text[:80],
            f"family_{document_id}",
            document_id,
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
        ) VALUES(?, 'client_1', ?, ?, ?, 'txt', '客户原始资料',
                 '测试资料', 1.0, 0, 'unique', 'chunk_indexed', 1, ?, ?,
                 '2026-07-19T00:00:00', '2026-07-19T00:00:00',
                 'current', ?, 1)
        """,
        (
            f"knowledge_{document_id}",
            document_id,
            f"uid_{document_id}",
            str(source_path),
            f"hash_{document_id}",
            f"hash_{document_id}",
            f"knowledge_{document_id}",
        ),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            material_layer, visible_category, secondary_category, parse_status,
            preview_text, doc_index_text, content_hash, markdown_content,
            classification_confidence, section_count, chunk_count, imported_at, updated_at,
            document_family_id, canonical_kind, origin_id, organization_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable,
            content_search_eligible, owner_user_id
        )
        VALUES(?, 'client_1', ?, ?, ?, ?, 'txt',
               'evidence', '项目资料', '测试资料', 'ready',
               ?, ?, ?, ?, 1.0, 1, 1,
               '2026-07-19T00:00:00', '2026-07-19T00:00:00',
               ?, 'raw_file', ?, '', 'project_public', 'work', 'active', 1, 1, '')
        """,
        (
            resolved_v2_document_id,
            document_id,
            str(source_path),
            str(source_path),
            source_path.name,
            section_text[:80],
            title,
            f"hash_{document_id}",
            section_text,
            f"family_{document_id}",
            document_id,
        ),
    )
    if authorize_for_read:
        # This suite exercises retrieval ranking and caller whitelists, not
        # import activation.  Use an explicitly reconciled legacy document and
        # active source receipt so the shared read boundary stays strict.
        db.execute(
            """
            INSERT INTO legacy_document_authority_allowlist(
                document_id, client_id, contract_version, reason,
                approved_by, approved_at
            ) VALUES(?, 'client_1', 'legacy-active-queryable-v1',
                     'test_fixture_reconciled', 'test-suite',
                     '2026-07-19T00:00:00')
            """,
            (document_id,),
        )
        register_source_envelope(
            db,
            SourceEnvelope(
                source_type="file_import",
                source_channel="local_workspace",
                source_owner="test_local_operator",
                client_id="client_1",
                sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
                content=section_text,
                raw_reference=resolved_v2_document_id,
            ),
        )
    db.execute(
        """
        INSERT INTO v2_sections(
            id, v2_document_id, section_index, title, content,
            searchable_text, char_count, created_at
        )
        VALUES(?, ?, 0, '项目进展', ?, ?, ?, '2026-07-19T00:00:00')
        """,
        (
            f"section_{document_id}",
            resolved_v2_document_id,
            section_text,
            section_text,
            len(section_text),
        ),
    )
    db.execute(
        """
        INSERT INTO v2_chunks(
            id, v2_document_id, v2_section_id, chunk_index, section_label,
            content, searchable_text, char_count, created_at
        ) VALUES(?, ?, ?, 0, '项目进展', ?, ?, ?, '2026-07-19T00:00:00')
        """,
        (
            f"chunk_{document_id}",
            resolved_v2_document_id,
            f"section_{document_id}",
            section_text,
            section_text,
            len(section_text),
        ),
    )


def _seed_two_documents(tmp_path: Path, *, authorize_for_read: bool = True) -> Database:
    db = Database(tmp_path / "app.db")
    db.execute(
        """
        INSERT INTO sandboxes(id, kind, name, status, created_at, updated_at)
        VALUES(?, 'local', '本地测试沙箱', 'active',
               '2026-07-19T00:00:00', '2026-07-19T00:00:00')
        """,
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    db.execute(
        """
        INSERT INTO clients(id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at)
        VALUES('client_1', ?, '测试客户', '测试客户', '公益', '陪伴', '', '推进中',
               '2026-07-19T00:00:00', '2026-07-19T00:00:00')
        """,
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    _insert_searchable_document(
        db,
        source_path=tmp_path / "alpha.txt",
        document_id="doc_alpha",
        title="甲项目进展",
        section_text="项目进展：甲资料的中段事实是萤火虫计划已经进入第二阶段。",
        authorize_for_read=authorize_for_read,
    )
    _insert_searchable_document(
        db,
        source_path=tmp_path / "beta.txt",
        document_id="doc_beta",
        title="乙项目进展",
        section_text=(
            "项目进展：乙资料的独有事实是海豚计划仍停留在第一阶段，"
            "负责人李明在2024年确认该判断。"
        ),
        authorize_for_read=authorize_for_read,
    )
    return db


def test_retrieval_keeps_historic_client_wide_pool_without_explicit_whitelist(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "项目进展",
        access_context=_access_context(),
    )

    cited_ids = {item.knowledge_document_id for item in bundle.citations}
    assert cited_ids == {"doc_alpha", "doc_beta"}
    assert bundle.retrieval_summary["allowedDocumentIds"] == ["doc_alpha", "doc_beta"]


def test_complete_projections_without_source_authority_remain_unqueryable(tmp_path: Path) -> None:
    """Green-looking caches never authorize AI retrieval on their own."""

    db = _seed_two_documents(tmp_path, authorize_for_read=False)

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "项目进展",
        access_context=_access_context(),
    )

    assert bundle.citations == []
    assert bundle.failure_reason == "no_candidate_documents"
    assert bundle.retrieval_summary["allowedDocumentIds"] == []


def test_retrieval_uses_semantic_master_index_without_weakening_access_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """向量层应补足无字面重合的召回，但只能在已授权文档池内排序。"""

    db = _seed_two_documents(tmp_path)
    semantic_call: dict[str, object] = {}

    def fake_semantic_search(*_args, **kwargs):
        semantic_call.update(kwargs)
        return {
            "v2_doc_alpha": 0.92,
            "v2_doc_beta": 0.91,
        }

    monkeypatch.setattr(
        "app.services.knowledge_base.search_master_index_qdrant",
        fake_semantic_search,
    )

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "resilience pivot rationale",
        access_context=_access_context(),
        allowed_document_ids=["doc_alpha"],
    )

    assert {item.knowledge_document_id for item in bundle.citations} == {"doc_alpha"}
    assert "萤火虫计划" in bundle.context_text
    assert "海豚计划" not in bundle.context_text
    assert "李明" not in bundle.context_text
    assert "2024年" not in bundle.context_text
    assert "semantic_vector" in bundle.citations[0].matched_terms
    assert bundle.retrieval_summary["semanticHitCount"] == 1
    assert bundle.retrieval_summary["authorizedDocumentCandidateCount"] == 1
    assert bundle.retrieval_summary["semanticAuthorizedCandidateCount"] == 1
    assert bundle.retrieval_summary["sqlCandidateQueryElapsedMs"] >= 0
    assert bundle.retrieval_summary["semanticQueryElapsedMs"] >= 0
    assert bundle.retrieval_summary["retrievalElapsedMs"] >= 0
    assert "v2_doc_alpha" in semantic_call["allowed_entry_ids"]
    assert "v2_doc_beta" not in semantic_call["allowed_entry_ids"]


@pytest.mark.parametrize("inactive_status", ["revoked", "superseded"])
def test_inactive_source_receipt_cannot_be_revived_by_old_vector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inactive_status: str,
) -> None:
    """来源被撤销或替代后，历史向量即使高相似也必须零命中。"""

    db = _seed_two_documents(tmp_path)
    source_id = register_source_envelope(
        db,
        SourceEnvelope(
            source_type="file_import",
            source_channel="local_workspace",
            client_id="client_1",
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            content="甲资料的旧版本",
            raw_reference="v2_doc_alpha",
        ),
    )
    db.execute(
        "UPDATE source_registry SET status = ? WHERE source_id = ?",
        (inactive_status, source_id),
    )
    monkeypatch.setattr(
        "app.services.knowledge_base.search_master_index_qdrant",
        lambda *_args, **_kwargs: {"v2_doc_alpha": 0.999},
    )

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "resilience pivot rationale",
        access_context=_access_context(),
        allowed_document_ids=["doc_alpha"],
    )

    assert bundle.citations == []
    assert "萤火虫计划" not in bundle.context_text
    assert bundle.failure_reason == "no_candidate_documents"
    assert bundle.retrieval_summary["authorizedDocumentCandidateCount"] == 0
    assert bundle.retrieval_summary["semanticAuthorizedCandidateCount"] == 0


def test_qdrant_master_search_filters_before_ranking_and_after_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """授权池既下推到向量库，也在返回结果上再次核验。"""

    class FakeQdrantClient:
        search_kwargs: dict[str, object]

        def search(self, **kwargs):
            self.search_kwargs = kwargs
            return [
                SimpleNamespace(payload={"entry_id": "v2_doc_alpha"}, score=0.91),
                SimpleNamespace(payload={"entry_id": "v2_doc_beta"}, score=0.99),
            ]

    fake_client = FakeQdrantClient()
    monkeypatch.setattr(
        knowledge_base,
        "_resolve_vector_runtime",
        lambda *_args, **_kwargs: ("test-signature", knowledge_base.QDRANT_VECTOR_SIZE),
    )
    monkeypatch.setattr(
        knowledge_base,
        "ensure_qdrant_collections",
        lambda *_args, **_kwargs: fake_client,
    )
    monkeypatch.setattr(
        knowledge_base,
        "_pick_collection_with_fallback",
        lambda *_args, **_kwargs: "master_test",
    )
    monkeypatch.setattr(
        knowledge_base,
        "embed_texts",
        lambda *_args, **_kwargs: ([[0.0] * knowledge_base.QDRANT_VECTOR_SIZE], "test"),
    )

    scores = knowledge_base.search_master_index_qdrant(
        tmp_path,
        "client_1",
        "resilience pivot rationale",
        allowed_entry_ids={"v2_doc_alpha"},
    )

    assert scores == {"v2_doc_alpha": 0.91}
    assert fake_client.search_kwargs["query_filter"] is not None


def test_qdrant_master_search_uses_current_query_points_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """当前桌面依赖的 Qdrant 新接口必须真的可用，不能静默退成零命中。"""

    class CurrentQdrantClient:
        query_kwargs: dict[str, object]

        def query_points(self, **kwargs):
            self.query_kwargs = kwargs
            return SimpleNamespace(
                points=[SimpleNamespace(payload={"entry_id": "v2_doc_alpha"}, score=0.93)]
            )

    current_client = CurrentQdrantClient()
    monkeypatch.setattr(
        knowledge_base,
        "_resolve_vector_runtime",
        lambda *_args, **_kwargs: ("test-signature", knowledge_base.QDRANT_VECTOR_SIZE),
    )
    monkeypatch.setattr(
        knowledge_base,
        "ensure_qdrant_collections",
        lambda *_args, **_kwargs: current_client,
    )
    monkeypatch.setattr(
        knowledge_base,
        "_pick_collection_with_fallback",
        lambda *_args, **_kwargs: "master_test",
    )
    monkeypatch.setattr(
        knowledge_base,
        "embed_texts",
        lambda *_args, **_kwargs: ([[0.0] * knowledge_base.QDRANT_VECTOR_SIZE], "test"),
    )

    scores = knowledge_base.search_master_index_qdrant(
        tmp_path,
        "client_1",
        "resilience pivot rationale",
        allowed_entry_ids={"v2_doc_alpha"},
    )

    assert scores == {"v2_doc_alpha": 0.93}
    assert current_client.query_kwargs["query_filter"] is not None
    assert "query" in current_client.query_kwargs
    assert "query_vector" not in current_client.query_kwargs


def test_retrieval_without_access_context_fails_closed(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)

    bundle = retrieve_knowledge_bundle(db, tmp_path, "client_1", "项目进展")

    assert bundle.citations == []
    assert "萤火虫计划" not in bundle.context_text
    assert "海豚计划" not in bundle.context_text
    assert bundle.failure_reason == "no_candidate_documents"


def test_retrieval_cross_sandbox_context_fails_closed(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "项目进展",
        access_context=_access_context(sandbox_id="sandbox_other"),
    )

    assert bundle.citations == []
    assert "萤火虫计划" not in bundle.context_text
    assert "海豚计划" not in bundle.context_text
    assert bundle.failure_reason == "no_candidate_documents"


def test_retrieval_hard_whitelist_never_reads_another_same_client_document(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "项目进展",
        access_context=_access_context(),
        priority_document_ids=["doc_alpha"],
        allowed_document_ids=["doc_alpha"],
    )

    assert {item.knowledge_document_id for item in bundle.citations} == {"doc_alpha"}
    assert "萤火虫计划" in bundle.context_text
    assert "海豚计划" not in bundle.context_text
    assert bundle.retrieval_summary["allowedDocumentIds"] == ["doc_alpha"]
    assert bundle.retrieval_summary["allowedDocumentHitCount"] == 1


def test_retrieval_explicit_empty_whitelist_exposes_no_document(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, status, created_at, updated_at
        ) VALUES(
            'fact_secret', 'client_1', '项目进展', '秘密代号', '海豚计划', '海豚计划',
            1.0, 'v2_doc_beta', 'active',
            '2026-07-19T00:00:00', '2026-07-19T00:00:00'
        )
        """
    )

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "项目进展",
        access_context=_access_context(),
        allowed_document_ids=[],
    )

    assert bundle.citations == []
    assert "萤火虫计划" not in bundle.context_text
    assert "海豚计划" not in bundle.context_text
    assert bundle.retrieval_summary["allowedDocumentIds"] == []
    assert bundle.failure_reason == "no_candidate_documents"


def test_private_document_atomic_fact_cannot_enter_model_context(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)
    db.execute(
        "UPDATE documents SET visibility_scope = 'private', owner_user_id = 'other_user' WHERE id = 'doc_beta'"
    )
    db.execute(
        "UPDATE v2_documents SET visibility_scope = 'private', owner_user_id = 'other_user' WHERE id = 'v2_doc_beta'"
    )
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, status, created_at, updated_at
        ) VALUES(
            'fact_private', 'client_1', '项目进展', '秘密代号', '黑鲸暗号', '黑鲸暗号',
            1.0, 'v2_doc_beta', 'active',
            '2026-07-19T00:00:00', '2026-07-19T00:00:00'
        )
        """
    )

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "项目进展 秘密代号",
        access_context=_access_context(),
    )

    assert "黑鲸暗号" not in bundle.context_text
    assert bundle.retrieval_summary["atomicFactHitCount"] == 0


def test_revoked_source_atomic_fact_cannot_enter_model_context(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)
    source_id = register_source_envelope(
        db,
        SourceEnvelope(
            source_type="workbench_file",
            source_channel="smart_file_import",
            client_id="client_1",
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            content="乙资料来源",
            raw_reference="v2_doc_beta",
        ),
    )
    db.execute("UPDATE source_registry SET status = 'revoked' WHERE source_id = ?", (source_id,))
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, status, created_at, updated_at
        ) VALUES(
            'fact_revoked', 'client_1', '项目进展', '秘密代号', '撤销暗号', '撤销暗号',
            1.0, 'v2_doc_beta', 'active',
            '2026-07-19T00:00:00', '2026-07-19T00:00:00'
        )
        """
    )

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "项目进展 秘密代号",
        access_context=_access_context(),
    )

    assert "撤销暗号" not in bundle.context_text
    assert bundle.retrieval_summary["atomicFactHitCount"] == 0


def test_unproven_atomic_fact_without_source_document_is_fail_closed(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, status, created_at, updated_at
        ) VALUES(
            'fact_orphan', 'client_1', '项目进展', '秘密代号', '孤儿暗号', '孤儿暗号',
            1.0, NULL, 'active',
            '2026-07-19T00:00:00', '2026-07-19T00:00:00'
        )
        """
    )

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "项目进展 秘密代号",
        access_context=_access_context(),
    )

    assert "孤儿暗号" not in bundle.context_text
    assert bundle.retrieval_summary["atomicFactHitCount"] == 0


def test_hard_whitelist_still_respects_both_document_eligibility_layers(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)
    conflicts = (
        ("documents", "is_searchable", 0),
        ("v2_documents", "is_searchable", 0),
        ("documents", "lifecycle_status", "superseded"),
        ("v2_documents", "lifecycle_status", "superseded"),
    )

    for table_name, column_name, blocked_value in conflicts:
        id_column = "id" if table_name == "documents" else "document_id"
        active_value = 1 if column_name == "is_searchable" else "active"
        db.execute(
            f"UPDATE {table_name} SET {column_name} = ? WHERE {id_column} = 'doc_alpha'",
            (blocked_value,),
        )
        bundle = retrieve_knowledge_bundle(
            db,
            tmp_path,
            "client_1",
            "萤火虫计划",
            access_context=_access_context(),
            allowed_document_ids=["doc_alpha"],
        )
        assert bundle.citations == []
        assert "萤火虫计划" not in bundle.context_text
        assert bundle.failure_reason == "no_candidate_documents"
        db.execute(
            f"UPDATE {table_name} SET {column_name} = ? WHERE {id_column} = 'doc_alpha'",
            (active_value,),
        )


def test_whitelist_uses_physical_document_id_not_v2_namespace(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.execute(
        """
        INSERT INTO sandboxes(id, kind, name, status, created_at, updated_at)
        VALUES(?, 'local', '本地测试沙箱', 'active',
               '2026-07-19T00:00:00', '2026-07-19T00:00:00')
        """,
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    db.execute(
        """
        INSERT INTO clients(id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at)
        VALUES('client_1', ?, '测试客户', '测试客户', '公益', '陪伴', '', '推进中',
               '2026-07-19T00:00:00', '2026-07-19T00:00:00')
        """,
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    _insert_searchable_document(
        db,
        source_path=tmp_path / "allowed.txt",
        document_id="doc_allowed",
        title="允许文档",
        section_text="允许内容是青鸟计划，已经进入第二阶段，并形成了完整的行动记录与验收证据。",
    )
    _insert_searchable_document(
        db,
        source_path=tmp_path / "secret.txt",
        document_id="doc_secret",
        v2_document_id="doc_allowed",
        title="未选文档",
        section_text="未选内容是黑鲸秘密，仍停留在内部讨论阶段，绝不能进入本次选择的模型上下文。",
    )

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "青鸟计划",
        access_context=_access_context(),
        priority_document_ids=["doc_allowed"],
        allowed_document_ids=["doc_allowed"],
    )

    assert {item.knowledge_document_id for item in bundle.citations} == {"doc_allowed"}
    assert "青鸟计划" in bundle.context_text
    assert "黑鲸秘密" not in bundle.context_text


def test_document_client_mismatch_fails_closed(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)
    db.execute(
        """
        INSERT INTO clients(id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at)
        VALUES('client_2', ?, '另一客户', '另一客户', '公益', '陪伴', '', '推进中',
               '2026-07-19T00:00:00', '2026-07-19T00:00:00')
        """,
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    db.execute("UPDATE documents SET client_id = 'client_2' WHERE id = 'doc_beta'")

    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path,
        "client_1",
        "海豚计划",
        access_context=_access_context(),
        allowed_document_ids=["doc_beta"],
    )

    assert bundle.citations == []
    assert "海豚计划" not in bundle.context_text
    assert bundle.failure_reason == "no_candidate_documents"


def test_plan_generation_deep_read_receipt_and_text_stay_inside_exact_selection(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)
    selected_row = dict(db.fetchone("SELECT * FROM documents WHERE id = 'doc_alpha'"))
    selected_row["_source_ids"] = ["src_alpha"]
    receipt = {
        "client_id": "client_1",
        "model_visible_document_ids": ["doc_alpha"],
        "model_visible_source_ids": ["src_alpha"],
    }

    documents = _attach_exact_deep_reading(
        db,
        documents=[selected_row],
        prompt="项目进展 第二阶段",
        source_receipt=receipt,
    )

    assert [item["id"] for item in documents] == ["doc_alpha"]
    rendered_text = "\n".join(
        segment["excerpt"]
        for segment in documents[0]["_deep_segments"]
    )
    assert "萤火虫计划" in rendered_text
    assert "海豚计划" not in rendered_text
    assert receipt["deep_read"]["allowed_document_ids"] == ["doc_alpha"]
    assert receipt["deep_read"]["documents"][0]["read_mode"] == "indexed_original_segments_complete"
    assert receipt["deep_read"]["fallback_document_ids"] == []


def test_exact_deep_read_loads_every_indexed_section_in_stable_order(tmp_path: Path) -> None:
    """精确选中整份资料时，不能沿用问答检索只拿相关性最高的两段。"""
    db = _seed_two_documents(tmp_path)
    v2_document_id = "v2_doc_alpha"
    db.execute("DELETE FROM v2_sections WHERE v2_document_id = ?", (v2_document_id,))
    db.execute("DELETE FROM v2_chunks WHERE v2_document_id = ?", (v2_document_id,))
    section_markers = ["第一章总览", "第二章人物", "第三章时间线", "第四章风险", "第五章行动"]
    for section_index, marker in enumerate(section_markers):
        section_id = f"section_complete_{section_index}"
        content = f"{marker}：这是必须进入完整深读提示词的第{section_index + 1}段原文。"
        db.execute(
            """
            INSERT INTO v2_sections(
                id, v2_document_id, section_index, title, content,
                searchable_text, char_count, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, '2026-07-19T00:00:00')
            """,
            (section_id, v2_document_id, section_index, marker, content, content, len(content)),
        )
        db.execute(
            """
            INSERT INTO v2_chunks(
                id, v2_document_id, v2_section_id, chunk_index, section_label,
                content, searchable_text, char_count, created_at
            ) VALUES(?, ?, ?, 0, ?, ?, ?, ?, '2026-07-19T00:00:00')
            """,
            (
                f"chunk_complete_{section_index}",
                v2_document_id,
                section_id,
                marker,
                content,
                content,
                len(content),
            ),
        )
    db.execute(
        "UPDATE v2_documents SET section_count = 5, chunk_count = 5 WHERE id = ?",
        (v2_document_id,),
    )
    selected_row = dict(db.fetchone("SELECT * FROM documents WHERE id = 'doc_alpha'"))
    receipt = {"client_id": "client_1", "model_visible_document_ids": ["doc_alpha"]}

    documents = _attach_exact_deep_reading(
        db,
        documents=[selected_row],
        # 只命中第五章，旧实现会按相关性截成最多两段。
        prompt="第五章行动",
        source_receipt=receipt,
    )

    segments = documents[0]["_deep_segments"]
    assert [segment["section_label"] for segment in segments] == section_markers
    assert all(marker in segments[index]["excerpt"] for index, marker in enumerate(section_markers))
    assert receipt["deep_read"]["documents"][0]["segment_count"] == 5
    assert receipt["deep_read"]["documents"][0]["read_mode"] == "indexed_original_segments_complete"
    assert receipt["deep_read"]["documents"][0]["v2_document_id"] == v2_document_id
    assert [
        segment["section_index"]
        for segment in receipt["deep_read"]["documents"][0]["segments"]
    ] == [0, 1, 2, 3, 4]
    assert all(
        len(segment["content_sha256"]) == 64
        for segment in receipt["deep_read"]["documents"][0]["segments"]
    )
    assert receipt["deep_read"]["completeness_verified"] is True


def test_exact_deep_read_fails_closed_when_index_section_is_missing(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)
    db.execute(
        "UPDATE v2_documents SET section_count = 2, chunk_count = 1 WHERE id = 'v2_doc_alpha'"
    )
    selected_row = dict(db.fetchone("SELECT * FROM documents WHERE id = 'doc_alpha'"))
    receipt = {"client_id": "client_1", "model_visible_document_ids": ["doc_alpha"]}

    with pytest.raises(ExactDeepReadError, match="deep_read_index_incomplete"):
        _attach_exact_deep_reading(
            db,
            documents=[selected_row],
            prompt="完整深读",
            source_receipt=receipt,
        )

    deep_read = receipt["deep_read"]
    assert deep_read["failure_reason"] == "deep_read_index_incomplete"
    assert deep_read["failure_message"] == "所选资料的索引不完整，无法保证逐章逐段完整深读，请先重新索引。"
    assert deep_read["incomplete_document_ids"] == ["doc_alpha"]
    assert deep_read["documents"][0]["expected_section_count"] == 2
    assert deep_read["documents"][0]["actual_section_count"] == 1
    assert deep_read["completeness_verified"] is False


def test_exact_deep_read_fails_when_a_section_has_no_index_chunk(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)
    db.execute(
        """
        INSERT INTO v2_sections(
            id, v2_document_id, section_index, title, content,
            searchable_text, char_count, created_at
        ) VALUES(
            'section_alpha_2', 'v2_doc_alpha', 1, '第二章', '第二章完整原文',
            '第二章完整原文', 7, '2026-07-19T00:00:00'
        )
        """
    )
    # 元数据声称两章索引完成，但第二章没有任何 chunk，不能宣称完整深读。
    db.execute(
        "UPDATE v2_documents SET section_count = 2, chunk_count = 1 WHERE id = 'v2_doc_alpha'"
    )
    selected_row = dict(db.fetchone("SELECT * FROM documents WHERE id = 'doc_alpha'"))
    receipt = {"client_id": "client_1", "model_visible_document_ids": ["doc_alpha"]}

    with pytest.raises(ExactDeepReadError, match="deep_read_index_incomplete"):
        _attach_exact_deep_reading(
            db,
            documents=[selected_row],
            prompt="完整深读",
            source_receipt=receipt,
        )

    assert receipt["deep_read"]["documents"][0]["actual_section_count"] == 2
    assert receipt["deep_read"]["documents"][0]["actual_chunk_count"] == 1
    assert receipt["deep_read"]["documents"][0]["index_complete"] is False


def test_exact_deep_read_requires_index_and_keeps_failure_receipt(tmp_path: Path) -> None:
    db = _seed_two_documents(tmp_path)
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            document_family_id, canonical_kind, origin_id
        ) VALUES(
            'doc_unindexed', 'client_1', '尚未索引的长文', ?, 'txt', 'file_import',
            '这只是短摘要，不能冒充完整深读。', '[]', '2026-07-19T00:00:00',
            'family_unindexed', 'raw_file', 'doc_unindexed'
        )
        """,
        (str(tmp_path / "unindexed.txt"),),
    )
    selected_row = dict(db.fetchone("SELECT * FROM documents WHERE id = 'doc_unindexed'"))
    receipt = {
        "client_id": "client_1",
        "model_visible_document_ids": ["doc_unindexed"],
    }

    with pytest.raises(ExactDeepReadError, match="deep_read_index_required") as raised:
        _attach_exact_deep_reading(
            db,
            documents=[selected_row],
            prompt="完整深读",
            source_receipt=receipt,
        )

    assert raised.value.receipt is receipt
    assert receipt["deep_read"]["unindexed_document_ids"] == ["doc_unindexed"]
    assert receipt["deep_read"]["fallback_document_ids"] == []
    assert receipt["deep_read"]["failure_reason"] == "deep_read_index_required"


def test_exact_deep_read_rejects_unbounded_prompt_with_hash_receipt(tmp_path: Path) -> None:
    db = Database(tmp_path / "budget.db")
    db.execute(
        """
        INSERT INTO clients(id, name, alias, domain, type, intro, stage, created_at, updated_at)
        VALUES('client_1', '测试客户', '测试客户', '公益', '陪伴', '', '推进中',
               '2026-07-19T00:00:00', '2026-07-19T00:00:00')
        """
    )
    document_ids: list[str] = []
    documents: list[dict] = []
    for index in range(8):
        document_id = f"doc_budget_{index}"
        document_ids.append(document_id)
        _insert_searchable_document(
            db,
            source_path=tmp_path / f"budget-{index}.txt",
            document_id=document_id,
            title=f"预算资料 {index}",
            section_text=(f"预算资料{index}的完整正文与验收证据。" * 400),
        )
        documents.append(dict(db.fetchone("SELECT * FROM documents WHERE id = ?", (document_id,))))
    receipt = {
        "client_id": "client_1",
        "model_visible_document_ids": document_ids,
    }

    with pytest.raises(ExactDeepReadError, match="deep_read_character_budget_exceeded"):
        _attach_exact_deep_reading(
            db,
            documents=documents,
            prompt="预算资料 完整正文 验收证据",
            source_receipt=receipt,
        )

    assert receipt["deep_read"]["visible_character_count"] > 32000
    assert receipt["deep_read"]["visible_character_limit"] == 32000
    assert len(receipt["deep_read"]["content_sha256"]) == 64
    assert receipt["deep_read"]["failure_reason"] == "deep_read_character_budget_exceeded"
