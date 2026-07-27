from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services import document_materialization_receipts
from tests.verified_workspace import bind_verified_organization_identity


def _create_client(client: TestClient) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "合成编辑器资料空间",
            "alias": "",
            "domain": "隔离测试",
            "type": "synthetic",
            "intro": "只验证手动文档物化合同",
            "stage": "active",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _bind_organization(client: TestClient, name: str) -> None:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": name,
            "cloudApiUrl": f"https://{name}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    bind_verified_organization_identity(
        client,
        str(response.json()["activeSandboxId"]),
        organization_id=f"org_{name.replace('-', '_')}",
        user_id="user_materialized_editor",
        online=False,
    )


def test_from_text_publishes_one_scoped_queryable_document(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        client_id = _create_client(client)
        response = client.post(
            f"/api/v1/clients/{client_id}/documents/from-text",
            json={
                "title": "合成富文本创建",
                "content": "只包含合成正文。\\n\\n验证创建、物化回执和工作台读取。",
            },
        )
        assert response.status_code == 200, response.text
        document_id = str(response.json()["documentId"])

        db = client.app.state.app_state.db
        row = db.fetchone(
            """
            SELECT d.organization_id AS document_org,
                   d.owner_user_id AS document_owner,
                   vd.organization_id AS v2_org,
                   vd.owner_user_id AS v2_owner,
                   sr.org_id AS source_org,
                   sr.sandbox_id AS source_sandbox,
                   c.sandbox_id AS client_sandbox,
                   mr.state AS receipt_state
              FROM documents d
              JOIN clients c ON c.id=d.client_id
              JOIN v2_documents vd
                ON vd.client_id=d.client_id AND vd.document_id=d.id
              JOIN document_materialization_receipts mr
                ON mr.client_id=d.client_id AND mr.document_id=d.id
              JOIN source_registry sr ON sr.source_id=mr.source_registry_id
             WHERE d.id=?
            """,
            (document_id,),
        )
        assert row is not None
        assert str(row["document_org"]) == str(row["v2_org"]) == str(row["source_org"])
        assert str(row["document_owner"]) == str(row["v2_owner"])
        assert str(row["document_owner"])
        assert str(row["source_sandbox"]) == str(row["client_sandbox"])
        assert str(row["receipt_state"]) == "committed"

        workspace = client.get(f"/api/v1/clients/{client_id}/workspace?compactPayload=true")
        assert workspace.status_code == 200, workspace.text
        visible_ids = {str(item["id"]) for item in workspace.json()["documents"]}
        assert visible_ids == {document_id}


def test_from_text_accepts_null_title_and_infers_first_meaningful_line(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        client_id = _create_client(client)
        response = client.post(
            f"/api/v1/clients/{client_id}/documents/from-text",
            json={
                "title": None,
                "content": "\n\n# RUN004 合成内容块标题\n\n仅验证无标题草稿的自动命名与物化。",
            },
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["title"] == "RUN004 合成内容块标题"
        document_id = str(body["documentId"])
        row = client.app.state.app_state.db.fetchone(
            "SELECT title, path FROM documents WHERE id = ? AND client_id = ?",
            (document_id, client_id),
        )
        assert row is not None
        assert "RUN004 合成内容块标题" in str(row["title"])
        assert Path(str(row["path"])).is_file()


def test_from_text_receipt_failure_rolls_back_and_quarantines_file(
    tmp_path: Path,
    monkeypatch,
) -> None:
    def fail_publish(*_args, **_kwargs):
        raise RuntimeError("forced materialization receipt failure")

    monkeypatch.setattr(
        document_materialization_receipts,
        "publish_document_materialization_receipt",
        fail_publish,
    )
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        client_id = _create_client(client)
        response = client.post(
            f"/api/v1/clients/{client_id}/documents/from-text",
            json={
                "title": "必须回滚的合成富文本",
                "content": "这次强制在最终物化回执失败，不能留下工作台幽灵文档。",
            },
        )
        assert response.status_code == 500, response.text

        db = client.app.state.app_state.db
        for table_name in (
            "documents",
            "v2_documents",
            "knowledge_documents",
            "source_registry",
            "document_materialization_receipts",
        ):
            assert (
                int(
                    db.scalar(
                        f"SELECT COUNT(*) FROM {table_name} WHERE client_id=?",
                        (client_id,),
                    )
                    or 0
                )
                == 0
            ), table_name
        workspace = client.get(f"/api/v1/clients/{client_id}/workspace?compactPayload=true")
        assert workspace.status_code == 200, workspace.text
        assert workspace.json()["documents"] == []

        failed_root = (
            client.app.state.app_state.data_dir
            / "client_workspace"
            / client_id
            / "_failed_generated"
        )
        assert len(list(failed_root.glob("doc_*_*.docx"))) == 1


def _authorized_text(
    client: TestClient,
    client_id: str,
    document_id: str,
):
    return client.get(
        f"/api/v1/clients/{client_id}/documents/{document_id}/authorized-content",
        params={
            "purpose": "document_edit",
            "representation": "machine_text",
        },
    )


def test_materialized_document_edit_keeps_id_and_publishes_one_new_version(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    with TestClient(create_app(data_dir)) as client:
        _bind_organization(client, "materialized-edit")
        client_id = _create_client(client)
        created = client.post(
            f"/api/v1/clients/{client_id}/documents/from-text",
            json={
                "title": "合成稳定编号编辑",
                "content": "第一版合成正文。",
            },
        )
        assert created.status_code == 200, created.text
        document_id = str(created.json()["documentId"])

        opened = _authorized_text(client, client_id, document_id)
        assert opened.status_code == 200, opened.text
        first_revision = str(opened.json()["content"]["revision"])
        assert first_revision

        updated = client.patch(
            f"/api/v1/documents/{document_id}/content",
            json={
                "title": "合成稳定编号编辑（二版）",
                "content": "第一版合成正文。\\n\\n第二版新增的唯一标记。",
            },
            headers={
                "X-Yiyu-Client-Id": client_id,
                "If-Match": first_revision,
            },
        )
        assert updated.status_code == 200, updated.text
        assert str(updated.json()["documentId"]) == document_id
        second_revision = str(updated.json()["revision"])
        assert second_revision and second_revision != first_revision

        stale = client.patch(
            f"/api/v1/documents/{document_id}/content",
            json={"title": "旧窗口", "content": "旧窗口不得覆盖二版"},
            headers={
                "X-Yiyu-Client-Id": client_id,
                "If-Match": first_revision,
            },
        )
        assert stale.status_code == 409

        reopened = _authorized_text(client, client_id, document_id)
        assert reopened.status_code == 200, reopened.text
        assert str(reopened.json()["content"]["revision"]) == second_revision
        assert "第二版新增的唯一标记" in str(
            reopened.json()["content"]["body"]
        )
        assert int(reopened.json()["receipt"]["versionNumber"]) == 2

        third = client.patch(
            f"/api/v1/documents/{document_id}/content",
            json={
                "title": "合成稳定编号编辑（三版）",
                "content": "第三版继续沿用同一编号，并形成三代完整来源链。",
            },
            headers={
                "X-Yiyu-Client-Id": client_id,
                "If-Match": second_revision,
            },
        )
        assert third.status_code == 200, third.text
        third_revision = str(third.json()["revision"])
        third_opened = _authorized_text(client, client_id, document_id)
        assert third_opened.status_code == 200, third_opened.text
        assert str(third_opened.json()["content"]["revision"]) == third_revision
        assert int(third_opened.json()["receipt"]["versionNumber"]) == 3
        assert "三代完整来源链" in str(third_opened.json()["content"]["body"])

        db = client.app.state.app_state.db
        source_states = db.fetchall(
            """
            SELECT status, COUNT(*) AS count
              FROM source_registry
             WHERE client_id=? AND raw_reference=?
             GROUP BY status
             ORDER BY status
            """,
            (client_id, f"v2doc_{document_id}"),
        )
        assert {
            str(row["status"]): int(row["count"]) for row in source_states
        } == {"active": 1, "superseded": 2}
        assert (
            int(
                db.scalar(
                    """
                    SELECT COUNT(*)
                      FROM document_materialization_receipts
                     WHERE client_id=? AND document_id=?
                    """,
                    (client_id, document_id),
                )
                or 0
            )
            == 3
        )
        workspace = client.get(
            f"/api/v1/clients/{client_id}/workspace?compactPayload=true"
        )
        assert workspace.status_code == 200, workspace.text
        assert [
            str(item["id"]) for item in workspace.json()["documents"]
        ] == [document_id]

    with TestClient(create_app(data_dir)) as restarted:
        reopened = _authorized_text(restarted, client_id, document_id)
        assert reopened.status_code == 200, reopened.text
        assert str(reopened.json()["content"]["revision"]) == third_revision
        assert "三代完整来源链" in str(
            reopened.json()["content"]["body"]
        )


def test_materialized_document_edit_receipt_failure_restores_previous_version(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        _bind_organization(client, "materialized-edit-rollback")
        client_id = _create_client(client)
        created = client.post(
            f"/api/v1/clients/{client_id}/documents/from-text",
            json={"title": "合成编辑回滚", "content": "提交前的权威正文。"},
        )
        assert created.status_code == 200, created.text
        document_id = str(created.json()["documentId"])
        before = _authorized_text(client, client_id, document_id)
        assert before.status_code == 200, before.text
        revision = str(before.json()["content"]["revision"])
        body = str(before.json()["content"]["body"])

        def fail_publish(*_args, **_kwargs):
            raise RuntimeError("forced overwrite receipt failure")

        monkeypatch.setattr(
            document_materialization_receipts,
            "publish_document_materialization_receipt",
            fail_publish,
        )
        failed = client.patch(
            f"/api/v1/documents/{document_id}/content",
            json={
                "title": "不应提交的编辑",
                "content": "这段正文必须同时从原件、投影和来源版本回滚。",
            },
            headers={
                "X-Yiyu-Client-Id": client_id,
                "If-Match": revision,
            },
        )
        assert failed.status_code == 500

        after = _authorized_text(client, client_id, document_id)
        assert after.status_code == 200, after.text
        assert str(after.json()["content"]["revision"]) == revision
        assert str(after.json()["content"]["body"]) == body
        db = client.app.state.app_state.db
        assert (
            int(
                db.scalar(
                    """
                    SELECT COUNT(*) FROM source_registry
                     WHERE client_id=? AND raw_reference=?
                    """,
                    (client_id, f"v2doc_{document_id}"),
                )
                or 0
            )
            == 1
        )
        assert (
            int(
                db.scalar(
                    """
                    SELECT COUNT(*) FROM document_materialization_receipts
                     WHERE client_id=? AND document_id=?
                    """,
                    (client_id, document_id),
                )
                or 0
            )
            == 1
        )


def test_materialized_document_restore_reopens_authorized_content(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        _bind_organization(client, "materialized-restore")
        client_id = _create_client(client)
        created = client.post(
            f"/api/v1/clients/{client_id}/documents/from-text",
            json={
                "title": "合成恢复后重开",
                "content": "恢复后必须继续读取同一稳定编号的权威正文。",
            },
        )
        assert created.status_code == 200, created.text
        document_id = str(created.json()["documentId"])
        before = _authorized_text(client, client_id, document_id)
        assert before.status_code == 200, before.text

        revoked = client.delete(
            f"/api/v1/clients/{client_id}/documents/{document_id}",
            headers={"Idempotency-Key": f"revoke-{document_id}"},
        )
        assert revoked.status_code == 200, revoked.text
        assert _authorized_text(client, client_id, document_id).status_code in {
            404,
            409,
        }

        restored = client.post(
            f"/api/v1/clients/{client_id}/documents/{document_id}/restore",
            json={"revokeCommandId": revoked.json()["lifecycleCommandId"]},
            headers={"Idempotency-Key": f"restore-{document_id}"},
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["documentId"] == document_id

        reopened = _authorized_text(client, client_id, document_id)
        assert reopened.status_code == 200, reopened.text
        assert reopened.json()["receipt"]["documentId"] == document_id
        assert int(reopened.json()["receipt"]["lifecycleVersion"]) > int(
            before.json()["receipt"]["lifecycleVersion"]
        )
        assert "恢复后必须继续读取同一稳定编号" in str(
            reopened.json()["content"]["body"]
        )
