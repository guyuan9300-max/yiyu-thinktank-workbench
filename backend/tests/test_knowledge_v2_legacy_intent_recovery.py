from __future__ import annotations

from pathlib import Path

import pytest

from app.services import knowledge_base
from app.services.data_center_access import DataCenterAccessContext
from app.services.knowledge_v2 import ingest_document_knowledge, retrieve_knowledge_bundle
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID
from tests.test_source_registry_fail_closed_gate import _client, _db


def _insert_document(db, *, client_id: str, document_id: str, path: Path, title: str) -> None:
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, folder_id, title, path, kind, source, excerpt,
            tags_json, created_at
        ) VALUES(?, ?, NULL, ?, ?, 'txt', 'import', '', '[]', ?)
        """,
        (document_id, client_id, title, str(path), "2026-03-15T00:00:00"),
    )


def _ingest_text(db, tmp_path: Path, *, client_id: str, document_id: str, title: str, text: str):
    source_path = tmp_path / title
    source_path.write_text(text, encoding="utf-8")
    _insert_document(
        db,
        client_id=client_id,
        document_id=document_id,
        path=source_path,
        title=title,
    )
    return ingest_document_knowledge(
        db,
        data_dir=tmp_path / "data",
        client_id=client_id,
        import_id=None,
        document_id=document_id,
        source_path=source_path,
        original_source_path=source_path,
        title=title,
        kind="txt",
        source="import",
        fallback_excerpt=text[:120],
        created_at="2026-03-15T00:00:00",
        ai_service=None,
        background_work_dispatcher=None,
    )


def test_legacy_derived_intro_is_background_not_objective_evidence(tmp_path: Path) -> None:
    """旧“客户介绍派生稿”意图必须保留，但不能伪装成原始事实。"""

    db = _db(tmp_path)
    _client(db)
    result = _ingest_text(
        db,
        tmp_path,
        client_id="client_a",
        document_id="doc_derived_intro",
        title="CFXC核心业务介绍.txt",
        text=(
            "下面这份说明，完全基于你提供的材料。为了便于你后续直接做 PPT 或对外介绍，"
            "我用定位—交付—工作模式的结构来写。"
        ),
    )

    row = db.fetchone(
        """
        SELECT vd.material_layer, vd.visible_category, vd.secondary_category,
               kd.primary_category
          FROM v2_documents vd
          JOIN knowledge_documents kd ON kd.document_id = vd.document_id
         WHERE vd.document_id = ?
        """,
        ("doc_derived_intro",),
    )
    assert row is not None
    assert str(row["material_layer"]) == "background"
    # 物理入口已经统一成“资料库”，业务类别仍保存在知识元数据中；二者不能混成一列。
    assert str(row["visible_category"]) == "资料库"
    assert str(row["primary_category"]) == "战略陪伴"
    assert str(row["secondary_category"]) == "派生整理稿"
    assert result["material_layer"] == "background"


def test_semantic_recall_can_add_a_nonlexical_new_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新导入资料即使没有词面重合，也可由受权向量召回加入读取包。"""

    db = _db(tmp_path)
    _client(db)
    _ingest_text(
        db,
        tmp_path,
        client_id="client_a",
        document_id="doc_action_note",
        title="行动安排纪要.txt",
        text="后续安排包括：确认负责人、同步截止时间、更新风险清单。",
    )

    row = db.fetchone(
        """
        SELECT vd.id AS v2_id, kd.id AS knowledge_id,
               (SELECT mi.id
                  FROM knowledge_master_index mi
                  JOIN knowledge_surrogates ks ON ks.id = mi.surrogate_id
                 WHERE ks.knowledge_document_id = kd.id
                 ORDER BY mi.updated_at DESC LIMIT 1) AS master_id
          FROM v2_documents vd
          JOIN knowledge_documents kd ON kd.document_id = vd.document_id
         WHERE vd.document_id = ?
        """,
        ("doc_action_note",),
    )
    assert row is not None
    semantic_ids = {
        str(row["v2_id"] or ""),
        str(row["knowledge_id"] or ""),
        str(row["master_id"] or ""),
        "doc_action_note",
    }

    def _semantic_hit(
        _data_dir, _client_id, _prompt, *, allowed_entry_ids=None, **_kwargs
    ) -> dict[str, float]:
        assert semantic_ids.intersection(set(allowed_entry_ids or ()))
        return {entry_id: 0.92 for entry_id in semantic_ids if entry_id}

    monkeypatch.setattr(knowledge_base, "search_master_index_qdrant", _semantic_hit)
    bundle = retrieve_knowledge_bundle(
        db,
        tmp_path / "data",
        "client_a",
        "如何建立闭环治理节奏？",
        access_context=DataCenterAccessContext(
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            role="ceo",
        ),
    )

    assert bundle.retrieval_summary["semanticHitCount"] >= 1, bundle.retrieval_summary
    assert bundle.retrieval_summary["docHitCount"] >= 1
    assert bundle.retrieval_summary["rawChunkHitCount"] >= 1
    assert "raw_file" in bundle.retrieval_summary["selectedCanonicalKinds"]
    assert any(
        "负责人" in citation.excerpt or "截止时间" in citation.excerpt
        for citation in bundle.citations
    )
