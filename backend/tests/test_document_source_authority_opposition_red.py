"""统一来源权限的独立红灯合同。

这些用例只使用 ``tmp_path`` 下的一次性数据库。它们刻意固定两类仍未被
现有来源生命周期门覆盖的 P0 反例；在生产代码满足合同前，失败就是预期证据。
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.document_source_authority import (
    resolve_document_authority,
    resolve_document_ids_for_lineage_reference,
)
from app.services.source_registry_store import register_source, supersede_version
from tests.test_document_source_lifecycle_endpoints import _seed_document


def _workspace_document_ids(
    client: TestClient, client_id: str
) -> tuple[set[str], set[str]]:
    response = client.get(f"/api/v1/clients/{client_id}/workspace")
    assert response.status_code == 200, response.text
    payload = response.json()
    return (
        {str(item["id"]) for item in payload.get("documents", [])},
        {str(item["documentId"]) for item in payload.get("documentCards", [])},
    )


def _materialize_ai_queryable_fixture(db, seeded) -> None:
    """把“文件实体”补成可供 AI 使用的完整资料，避免混淆两种可见性。

    生命周期接口的基础夹具只代表前台文件列表里存在一个资料实体；它没有
    知识版本、正文目录、检索切块和旧资料人工核验回执，因此不能出现在
    ``documentCards``。本辅助函数只服务本测试，把这些正式读取前置条件补齐。
    生产代码绝不能为了让测试通过而放宽同样的门槛。
    """

    scope = db.fetchone(
        """
        SELECT COALESCE(s.organization_id, '') AS organization_id,
               COALESCE(c.sandbox_id, '') AS sandbox_id
          FROM clients c
          LEFT JOIN sandboxes s ON s.id=c.sandbox_id
         WHERE c.id=?
        """,
        (seeded.client_id,),
    )
    assert scope is not None
    organization_id = str(scope["organization_id"] or "")
    v2_row = db.fetchone(
        "SELECT content_hash FROM v2_documents WHERE id=?",
        (seeded.v2_document_id,),
    )
    assert v2_row is not None
    content_hash = str(v2_row["content_hash"] or "")
    knowledge_document_id = f"kd-{seeded.document_id}"
    section_id = f"section-{seeded.document_id}"
    chunk_id = f"chunk-{seeded.document_id}"

    db.execute(
        """
        UPDATE documents
           SET organization_id=?, visibility_scope='project_public',
               content_domain='work', lifecycle_status='active',
               is_searchable=1, content_search_eligible=1,
               owner_user_id='test-user'
         WHERE id=? AND client_id=?
        """,
        (organization_id, seeded.document_id, seeded.client_id),
    )
    db.execute(
        """
        UPDATE v2_documents
           SET organization_id=?, visibility_scope='project_public',
               content_domain='work', lifecycle_status='active',
               is_searchable=1, content_search_eligible=1,
               owner_user_id='test-user', parse_status='ready',
               section_count=1, chunk_count=1
         WHERE id=? AND client_id=?
        """,
        (organization_id, seeded.v2_document_id, seeded.client_id),
    )
    db.execute(
        """
        INSERT INTO knowledge_documents(
            id, client_id, document_id, doc_uid, original_path, kind,
            primary_category, secondary_category, classification_confidence,
            needs_review, dedup_status, vector_status, version, binary_hash,
            normalized_hash, created_at, updated_at, lifecycle_status,
            version_chain_id, version_number
        ) VALUES(?, ?, ?, ?, ?, 'markdown', '客户原始资料', '测试资料',
                 1.0, 0, 'unique', 'chunk_indexed', 1, ?, ?,
                 '2026-07-20T00:00:00+00:00',
                 '2026-07-20T00:00:00+00:00', 'current', ?, 1)
        """,
        (
            knowledge_document_id,
            seeded.client_id,
            seeded.document_id,
            f"uid-{seeded.document_id}",
            str(seeded.file_path),
            content_hash,
            content_hash,
            knowledge_document_id,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_sections(
            id, v2_document_id, section_index, title, content,
            searchable_text, char_count, created_at
        ) VALUES(?, ?, 0, '测试章节', '稳定来源原文', '稳定来源原文', 6,
                 '2026-07-20T00:00:00+00:00')
        """,
        (section_id, seeded.v2_document_id),
    )
    db.execute(
        """
        INSERT INTO v2_chunks(
            id, v2_document_id, v2_section_id, chunk_index, section_label,
            content, searchable_text, char_count, created_at
        ) VALUES(?, ?, ?, 0, '测试章节', '稳定来源原文', '稳定来源原文', 6,
                 '2026-07-20T00:00:00+00:00')
        """,
        (chunk_id, seeded.v2_document_id, section_id),
    )
    db.execute(
        """
        INSERT INTO legacy_document_authority_allowlist(
            document_id, client_id, contract_version, reason,
            approved_by, approved_at
        ) VALUES(?, ?, 'legacy-active-queryable-v1',
                 'test_fixture_reconciled', 'test-suite',
                 '2026-07-20T00:00:00+00:00')
        """,
        (seeded.document_id, seeded.client_id),
    )


def test_superseded_predecessor_with_active_successor_keeps_document_readable(
    tmp_path: Path,
) -> None:
    """RA-01：历史旧版本不得否决同一来源槽位的有效后继版本。"""

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(
            client,
            tmp_path,
            suffix="superseded-with-active-successor",
            source_count=2,
        )
        db = client.app.state.app_state.db
        _materialize_ai_queryable_fixture(db, seeded)
        predecessor_id, successor_id = seeded.source_ids

        supersede_version(db, predecessor_id, successor_id)

        predecessor = db.fetchone(
            "SELECT status FROM source_registry WHERE source_id=?",
            (predecessor_id,),
        )
        successor = db.fetchone(
            "SELECT status, prev_version_id FROM source_registry WHERE source_id=?",
            (successor_id,),
        )
        assert str(predecessor["status"]) == "superseded"
        assert (str(successor["status"]), str(successor["prev_version_id"])) == (
            "active",
            predecessor_id,
        )

        document_ids, card_document_ids = _workspace_document_ids(client, seeded.client_id)

        assert seeded.document_id in document_ids
        assert seeded.document_id in card_document_ids


def test_untyped_alias_collision_fails_closed_instead_of_merging_documents(
    tmp_path: Path,
) -> None:
    """RA-03：不同别名类型的同一裸值有歧义时，不得授权任何文档。"""

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(
            client,
            tmp_path,
            suffix="untyped-alias-collision",
            source_count=1,
        )
        db = client.app.state.app_state.db
        colliding_document_id = "doc-untyped-alias-collision-peer"
        colliding_path = tmp_path / "managed" / "untyped-alias-collision-peer.md"
        db.execute(
            """
            INSERT INTO documents(
                id, client_id, folder_id, title, path, original_source_path,
                kind, source, excerpt, tags_json, created_at, origin_id
            ) VALUES(?, ?, NULL, '裸值碰撞文档', ?, ?, 'markdown', 'managed',
                     '该文档的来源标识故意与另一文档主键同值', '[]',
                     '2026-07-20T00:00:00+00:00', ?)
            """,
            (
                colliding_document_id,
                seeded.client_id,
                str(colliding_path),
                str(colliding_path),
                seeded.document_id,
            ),
        )

        resolved = resolve_document_ids_for_lineage_reference(
            db,
            raw_reference=seeded.document_id,
            client_id=seeded.client_id,
        )

        assert resolved == (), (
            "同一裸值同时命中文档主键和另一文档的来源标识时必须拒绝授权，"
            f"不能静默合并为 {resolved!r}"
        )


def test_revoked_predecessor_does_not_block_current_version_read_authority(
    tmp_path: Path,
) -> None:
    """RA-04：旧版本被新版本替代后，只能留作历史，不得否决当前版本。"""

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(
            client,
            tmp_path,
            suffix="revoked-predecessor-current-version",
            source_count=1,
        )
        db = client.app.state.app_state.db
        scope = db.fetchone(
            """
            SELECT c.sandbox_id, s.organization_id
              FROM clients c
              LEFT JOIN sandboxes s ON s.id = c.sandbox_id
             WHERE c.id = ?
            """,
            (seeded.client_id,),
        )
        sandbox_id = str(scope["sandbox_id"] or "")
        organization_id = str(scope["organization_id"] or "")
        family_id = "file_import:示例仁慈基金会共同版本链"
        current_document_id = "doc-lifecycle-current-version"
        current_v2_document_id = "v2-lifecycle-current-version"
        current_path = tmp_path / "managed" / "示例仁慈基金会-当前版本.md"
        current_path.write_text("示例仁慈基金会当前版本可以被战略陪伴读取。", encoding="utf-8")

        for table, row_id in (
            ("documents", seeded.document_id),
            ("v2_documents", seeded.v2_document_id),
        ):
            db.execute(
                f"""
                UPDATE {table}
                   SET document_family_id = ?, canonical_kind = 'raw_file',
                       origin_type = 'file_import', origin_id = ?,
                       lifecycle_status = 'revoked', is_searchable = 0
                 WHERE id = ?
                """,
                (family_id, seeded.document_id, row_id),
            )
        db.execute(
            """
            INSERT INTO documents(
                id, client_id, folder_id, title, path, original_source_path,
                kind, source, excerpt, tags_json, created_at,
                document_family_id, canonical_kind, origin_type, origin_id,
                organization_id, visibility_scope, content_domain,
                lifecycle_status, is_searchable
            ) VALUES(?, ?, NULL, '示例仁慈基金会-当前版本', ?, ?, 'markdown',
                     'managed', '当前版本', '[]', '2026-07-20T00:01:00+00:00',
                     ?, 'raw_file', 'file_import', ?, ?, 'project_public',
                     'work', 'active', 1)
            """,
            (
                current_document_id,
                seeded.client_id,
                str(current_path),
                str(current_path),
                family_id,
                current_document_id,
                organization_id,
            ),
        )
        db.execute(
            """
            INSERT INTO v2_documents(
                id, client_id, document_id, original_path, managed_path,
                markdown_path, file_name, kind, material_layer, visible_category,
                secondary_category, parse_status, preview_text, doc_index_text,
                content_hash, markdown_content, classification_confidence,
                section_count, chunk_count, imported_at, updated_at,
                document_family_id, canonical_kind, origin_type, origin_id,
                organization_id, visibility_scope, content_domain,
                lifecycle_status, is_searchable
            ) VALUES(?, ?, ?, ?, ?, ?, '示例仁慈基金会-当前版本.md', 'markdown',
                     'evidence', '项目与业务', '测试资料', 'ready',
                     '当前版本', '当前版本', 'hash-current', '当前版本',
                     1.0, 1, 1, '2026-07-20T00:01:00+00:00',
                     '2026-07-20T00:01:00+00:00',
                     ?, 'raw_file', 'file_import', ?, ?, 'project_public',
                     'work', 'active', 1)
            """,
            (
                current_v2_document_id,
                seeded.client_id,
                current_document_id,
                str(current_path),
                str(current_path),
                str(current_path),
                family_id,
                current_document_id,
                organization_id,
            ),
        )
        db.execute(
            """
            INSERT INTO knowledge_documents(
                id, client_id, document_id, doc_uid, original_path,
                kind, primary_category, secondary_category, binary_hash,
                normalized_hash, created_at, updated_at, lifecycle_status,
                superseded_by_id, version_chain_id, version_number
            ) VALUES(
                'kd-lifecycle-old-version', ?, ?, 'uid-old-version', ?,
                'markdown', '项目与业务', '测试资料', 'hash-old',
                'hash-old', '2026-07-20T00:00:00+00:00',
                '2026-07-20T00:01:00+00:00', 'superseded',
                'kd-lifecycle-current-version', 'kd-lifecycle-old-version', 1
            )
            """,
            (seeded.client_id, seeded.document_id, str(seeded.file_path)),
        )
        db.execute(
            """
            INSERT INTO knowledge_documents(
                id, client_id, document_id, doc_uid, original_path,
                kind, primary_category, secondary_category, binary_hash,
                normalized_hash, created_at, updated_at, lifecycle_status,
                superseded_by_id, version_chain_id, version_number
            ) VALUES(
                'kd-lifecycle-current-version', ?, ?, 'uid-current-version', ?,
                'markdown', '项目与业务', '测试资料', 'hash-current',
                'hash-current', '2026-07-20T00:01:00+00:00',
                '2026-07-20T00:01:00+00:00', 'current',
                NULL, 'kd-lifecycle-old-version', 2
            )
            """,
            (seeded.client_id, current_document_id, str(current_path)),
        )
        register_source(
            db,
            source_type="file_import",
            source_channel="local_workspace",
            source_owner="test-user",
            client_id=seeded.client_id,
            project_id="project-a",
            user_id="test-user",
            org_id=organization_id,
            sandbox_id=sandbox_id,
            visibility_scope="project_public",
            content="示例仁慈基金会当前版本可以被战略陪伴读取。",
            source_role="file",
            raw_reference=current_v2_document_id,
            strict_4_required=False,
        )

        current_decision = resolve_document_authority(
            db,
            document_id=current_document_id,
            client_id=seeded.client_id,
            project_ids={"project-a"},
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            relation_proven=True,
        )
        old_decision = resolve_document_authority(
            db,
            document_id=seeded.document_id,
            client_id=seeded.client_id,
            project_ids={"project-a"},
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            relation_proven=True,
        )

        assert current_decision.accepted, current_decision.reason
        assert old_decision.accepted is False
        assert old_decision.reason == "document_not_current_version"
