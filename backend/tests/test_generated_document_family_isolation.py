from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.db import to_json
from app.main import create_app
from app.services.knowledge_v2 import backfill_client_document_family_metadata


NOW = "2026-07-24T04:10:00Z"


def _seed_source_free_answer(client: TestClient) -> tuple[str, str]:
    created = client.post(
        "/api/v1/clients",
        json={
            "name": "生成文档家族隔离测试",
            "alias": "",
            "domain": "测试",
            "type": "内部",
            "intro": "验证同题重复导出互不撤销",
            "stage": "active",
        },
    )
    assert created.status_code == 200, created.text
    client_id = str(created.json()["id"])
    db = client.app.state.app_state.db
    thread_id = "generated-family-thread"
    user_id = "generated-family-user"
    answer_id = "generated-family-answer"
    db.execute(
        """
        INSERT INTO chat_threads(id, client_id, title, created_at, updated_at)
        VALUES(?, ?, '重复导出', ?, ?)
        """,
        (thread_id, client_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO chat_messages(
            id, thread_id, role, content, evidence_json, status, created_at
        ) VALUES(?, ?, 'user', '请整理年度服务重点', '[]', 'success', ?)
        """,
        (user_id, thread_id, NOW),
    )
    summary = {
        "answerTruthContract": {
            "version": "v1",
            "verdict": "accepted",
            "failureReason": None,
        },
        "strictSourceScope": {"status": "not_applicable"},
        "answerUsability": {"usableForDerivative": True},
    }
    db.execute(
        """
        INSERT INTO chat_messages(
            id, thread_id, role, content, answer_mode, evidence_status,
            retrieval_summary_json, evidence_json, status, created_at
        ) VALUES(?, ?, 'assistant', '年度服务重点正文', 'general_answer', 'none',
                 ?, '[]', 'success', ?)
        """,
        (answer_id, thread_id, to_json(summary), NOW),
    )
    return client_id, answer_id


def test_deleting_one_repeated_answer_export_does_not_revoke_its_sibling(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        client_id, answer_id = _seed_source_free_answer(client)
        exports = [
            client.post(
                f"/api/v1/clients/{client_id}/knowledge/export-answer",
                json={"messageId": answer_id},
            )
            for _ in range(2)
        ]
        assert all(response.status_code == 200 for response in exports)
        first_id, second_id = (str(response.json()["documentId"]) for response in exports)
        assert first_id != second_id

        db = client.app.state.app_state.db
        family_rows = db.fetchall(
            """
            SELECT id, document_family_id, origin_type
              FROM documents WHERE id IN (?, ?) ORDER BY id
            """,
            (first_id, second_id),
        )
        assert len(family_rows) == 2
        assert len({str(row["document_family_id"]) for row in family_rows}) == 2
        assert all(str(row["origin_type"]) == "answer_export_doc" for row in family_rows)
        backfill_client_document_family_metadata(db, client_id)
        after_backfill = db.fetchall(
            """
            SELECT document_family_id, origin_type
              FROM documents WHERE id IN (?, ?) ORDER BY id
            """,
            (first_id, second_id),
        )
        assert len({str(row["document_family_id"]) for row in after_backfill}) == 2
        assert all(
            str(row["origin_type"]) == "answer_export_doc"
            for row in after_backfill
        )
        # Simulate rows created before generated documents received independent
        # stable families.  The lifecycle endpoint must repair the selected
        # target before freezing its source set.
        legacy_shared_family = "file_import:年度服务重点"
        db.execute(
            """
            UPDATE documents
               SET document_family_id=?, origin_type='file_import'
             WHERE id IN (?, ?)
            """,
            (legacy_shared_family, first_id, second_id),
        )
        db.execute(
            """
            UPDATE v2_documents
               SET document_family_id=?, origin_type='file_import'
             WHERE document_id IN (?, ?)
            """,
            (legacy_shared_family, first_id, second_id),
        )

        deleted = client.delete(
            f"/api/v1/clients/{client_id}/documents/{second_id}"
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["sourceIds"]

        first = db.fetchone(
            """
            SELECT d.lifecycle_status, d.is_searchable, vd.lifecycle_status AS v2_status,
                   vd.is_searchable AS v2_searchable, sr.status AS source_status
              FROM documents d
              JOIN v2_documents vd
                ON vd.client_id=d.client_id AND vd.document_id=d.id
              JOIN document_materialization_receipts mr
                ON mr.client_id=d.client_id AND mr.document_id=d.id
              JOIN source_registry sr ON sr.source_id=mr.source_registry_id
             WHERE d.id=?
            """,
            (first_id,),
        )
        assert first is not None
        assert str(first["lifecycle_status"]) == "active"
        assert int(first["is_searchable"]) == 1
        assert str(first["v2_status"]) == "active"
        assert int(first["v2_searchable"]) == 1
        assert str(first["source_status"]) == "active"

        workspace = client.get(
            f"/api/v1/clients/{client_id}/workspace?compactPayload=true"
        )
        assert workspace.status_code == 200, workspace.text
        visible_ids = {str(item["id"]) for item in workspace.json()["documents"]}
        assert first_id in visible_ids
        assert second_id not in visible_ids
