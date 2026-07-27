from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.source_registry_store import register_source


NOW = "2026-07-20T00:00:00+00:00"


def test_readiness_joins_current_knowledge_document_by_frontend_document_id(
    tmp_path: Path,
) -> None:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    try:
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "体检连线客户",
                "alias": "体检连线客户",
                "domain": "公益",
                "type": "内部陪伴",
                "intro": "验证 readiness 不再按旧 ID 接错知识层。",
                "stage": "推进中",
            },
        )
        assert created.status_code == 200
        client_id = created.json()["id"]
        db = app.state.app_state.db
        source_path = tmp_path / "data" / "client_workspace" / client_id / "资料.md"
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_text("示例仁慈基金会心桥计划试点周期六个月。", encoding="utf-8")
        db.execute(
            """
            INSERT INTO documents(
                id, client_id, title, path, original_source_path, kind, source,
                excerpt, tags_json, created_at, is_searchable, lifecycle_status
            ) VALUES('doc_ready', ?, '资料', ?, ?, 'md', 'file_import',
                     '', '[]', ?, 1, 'active')
            """,
            (client_id, str(source_path), str(source_path), NOW),
        )
        db.execute(
            """
            INSERT INTO v2_documents(
                id, client_id, document_id, original_path, managed_path,
                markdown_path, file_name, kind, parse_status, preview_text,
                doc_index_text, content_hash, markdown_content,
                classification_confidence, section_count, chunk_count,
                imported_at, updated_at, is_searchable, lifecycle_status
            ) VALUES('v2doc_doc_ready', ?, 'doc_ready', ?, ?, ?, '资料.md',
                     'md', 'ready', '预览', '索引', 'hash_ready',
                     '示例仁慈基金会心桥计划试点周期六个月。', 1.0, 1, 1,
                     ?, ?, 1, 'active')
            """,
            (client_id, str(source_path), str(source_path), str(source_path), NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO knowledge_documents(
                id, client_id, document_id, doc_uid, original_path,
                import_source_path, current_human_path, human_folder_category,
                reclassified_at, reclass_reason, reclass_confidence,
                normalized_path, kind, primary_category, secondary_category,
                classification_confidence, needs_review, dedup_status,
                vector_status, binary_hash, normalized_hash, created_at, updated_at
            ) VALUES('kd_doc_ready', ?, 'doc_ready', 'v2uid_doc_ready', ?,
                     ?, ?, '客户原始资料', ?, '测试', 1.0, ?, 'md',
                     '客户原始资料', '', 1.0, 0, 'unique', 'chunk_indexed',
                     'hash_ready', 'hash_ready', ?, ?)
            """,
            (
                client_id,
                str(source_path),
                str(source_path),
                str(source_path),
                NOW,
                str(source_path),
                NOW,
                NOW,
            ),
        )
        db.execute(
            """
            INSERT INTO document_cards(
                id, knowledge_document_id, title, one_line_summary, summary_200,
                keywords_json, tags_json, entities_json, created_at, updated_at
            ) VALUES('card_ready', 'kd_doc_ready', '资料卡', '摘要', '摘要',
                     '[]', '[]', '[]', ?, ?)
            """,
            (NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO knowledge_surrogates(
                id, knowledge_document_id, client_id, source_type, title,
                folder_category, surrogate_md_path, overview_summary,
                retrieval_summary, document_role, core_questions_json,
                query_hints_json, distinct_findings_json, entities_json,
                time_markers_json, source_links_json, created_at, updated_at
            ) VALUES('surr_ready', 'kd_doc_ready', ?, 'v2_instant', '资料',
                     '客户原始资料', ?, '概览', '检索摘要', 'evidence',
                     '[]', '[]', '[]', '[]', '[]', '[]', ?, ?)
            """,
            (client_id, str(source_path), NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO knowledge_master_index(
                id, client_id, surrogate_id, title, folder_category,
                document_role, retrieval_summary, searchable_text,
                surrogate_md_path, updated_at
            ) VALUES('v2doc_doc_ready', ?, 'surr_ready', '资料',
                     '客户原始资料', 'evidence', '检索摘要', '可检索正文', ?, ?)
            """,
            (client_id, str(source_path), NOW),
        )
        register_source(
            db,
            source_type="file_import",
            source_channel="local_workspace",
            client_id=client_id,
            raw_reference="v2doc_doc_ready",
            content="示例仁慈基金会心桥计划试点周期六个月。",
        )

        response = client.get(
            f"/api/v1/clients/{client_id}/workspace/data-center-readiness"
        )

        assert response.status_code == 200
        summary = response.json()["summary"]
        assert summary["documentCards"] == 1
        assert summary["surrogates"] == 1
        assert summary["masterIndexEntries"] == 1
        assert summary["vectorReadyDocuments"] == 1
    finally:
        client.__exit__(None, None, None)


def test_readiness_does_not_count_revoked_source_projection_as_ready(
    tmp_path: Path,
) -> None:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    try:
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "撤销体检客户",
                "alias": "撤销体检客户",
                "domain": "公益",
                "type": "内部陪伴",
                "intro": "验证来源总闸撤销后，体检页不能继续把旧投影算成可用资料。",
                "stage": "推进中",
            },
        )
        assert created.status_code == 200
        client_id = created.json()["id"]
        db = app.state.app_state.db
        source_path = tmp_path / "data" / "client_workspace" / client_id / "撤销资料.md"
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_text("这是一份已经被撤销的测试资料。", encoding="utf-8")
        db.execute(
            """
            INSERT INTO documents(
                id, client_id, title, path, original_source_path, kind, source,
                excerpt, tags_json, created_at, is_searchable, lifecycle_status
            ) VALUES('doc_revoked_ready', ?, '撤销资料', ?, ?, 'md', 'file_import',
                     '', '[]', ?, 1, 'active')
            """,
            (client_id, str(source_path), str(source_path), NOW),
        )
        db.execute(
            """
            INSERT INTO v2_documents(
                id, client_id, document_id, original_path, managed_path,
                markdown_path, file_name, kind, parse_status, preview_text,
                doc_index_text, content_hash, markdown_content,
                classification_confidence, section_count, chunk_count,
                imported_at, updated_at, is_searchable, lifecycle_status
            ) VALUES('v2doc_doc_revoked_ready', ?, 'doc_revoked_ready', ?, ?, ?, '撤销资料.md',
                     'md', 'ready', '预览', '索引', 'hash_revoked_ready',
                     '这是一份已经被撤销的测试资料。', 1.0, 1, 1,
                     ?, ?, 1, 'active')
            """,
            (client_id, str(source_path), str(source_path), str(source_path), NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO knowledge_documents(
                id, client_id, document_id, doc_uid, original_path,
                import_source_path, current_human_path, human_folder_category,
                reclassified_at, reclass_reason, reclass_confidence,
                normalized_path, kind, primary_category, secondary_category,
                classification_confidence, needs_review, dedup_status,
                vector_status, binary_hash, normalized_hash, created_at, updated_at
            ) VALUES('kd_doc_revoked_ready', ?, 'doc_revoked_ready', 'v2uid_doc_revoked_ready', ?,
                     ?, ?, '客户原始资料', ?, '测试', 1.0, ?, 'md',
                     '客户原始资料', '', 1.0, 0, 'unique', 'chunk_indexed',
                     'hash_revoked_ready', 'hash_revoked_ready', ?, ?)
            """,
            (
                client_id,
                str(source_path),
                str(source_path),
                str(source_path),
                NOW,
                str(source_path),
                NOW,
                NOW,
            ),
        )
        db.execute(
            """
            INSERT INTO document_cards(
                id, knowledge_document_id, title, one_line_summary, summary_200,
                keywords_json, tags_json, entities_json, created_at, updated_at
            ) VALUES('card_revoked_ready', 'kd_doc_revoked_ready', '撤销资料卡', '摘要', '摘要',
                     '[]', '[]', '[]', ?, ?)
            """,
            (NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO knowledge_surrogates(
                id, knowledge_document_id, client_id, source_type, title,
                folder_category, surrogate_md_path, overview_summary,
                retrieval_summary, document_role, core_questions_json,
                query_hints_json, distinct_findings_json, entities_json,
                time_markers_json, source_links_json, created_at, updated_at
            ) VALUES('surr_revoked_ready', 'kd_doc_revoked_ready', ?, 'v2_instant', '撤销资料',
                     '客户原始资料', ?, '概览', '检索摘要', 'evidence',
                     '[]', '[]', '[]', '[]', '[]', '[]', ?, ?)
            """,
            (client_id, str(source_path), NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO knowledge_master_index(
                id, client_id, surrogate_id, title, folder_category,
                document_role, retrieval_summary, searchable_text,
                surrogate_md_path, updated_at
            ) VALUES('v2doc_doc_revoked_ready', ?, 'surr_revoked_ready', '撤销资料',
                     '客户原始资料', 'evidence', '检索摘要', '可检索正文', ?, ?)
            """,
            (client_id, str(source_path), NOW),
        )
        source_id = register_source(
            db,
            source_type="file_import",
            source_channel="local_workspace",
            client_id=client_id,
            raw_reference="v2doc_doc_revoked_ready",
            content="这是一份已经被撤销的测试资料。",
        )
        db.execute(
            "UPDATE source_registry SET status='revoked', lifecycle_version=lifecycle_version + 1 WHERE source_id=?",
            (source_id,),
        )

        response = client.get(
            f"/api/v1/clients/{client_id}/workspace/data-center-readiness"
        )

        assert response.status_code == 200
        payload = response.json()
        summary = payload["summary"]
        assert summary["readyDocuments"] == 0
        assert summary["documentCards"] == 0
        assert summary["surrogates"] == 0
        assert summary["masterIndexEntries"] == 0
        assert summary["vectorReadyDocuments"] == 0
        assert payload["documents"][0]["parseStatus"] == "failed"
        assert "撤销" in payload["documents"][0]["parseError"]
    finally:
        client.__exit__(None, None, None)
