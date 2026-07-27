"""文档删除—回收站—恢复真实前台的独立反对合同。

所有动态用例只运行在 ``tmp_path`` 的一次性数据库和文件目录中。
这些用例固定曾经复现的 P0 缺口；任何一条失败都禁止宣称这条真实前台链路可用。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.source_lifecycle import apply_remote_lifecycle_event
from app.services.trash_can import trash_file
from tests.test_document_source_lifecycle_endpoints import _seed_document
from tests.verified_workspace import bind_verified_organization_identity


REPO_ROOT = Path(__file__).resolve().parents[2]


def _workspace_document_ids(client: TestClient, client_id: str) -> tuple[set[str], set[str]]:
    response = client.get(f"/api/v1/clients/{client_id}/workspace")
    assert response.status_code == 200, response.text
    payload = response.json()
    document_ids = {str(item["id"]) for item in payload.get("documents", [])}
    card_document_ids = {
        str(item["documentId"]) for item in payload.get("documentCards", [])
    }
    return document_ids, card_document_ids


def test_deleted_document_is_absent_from_workspace_projection(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="workspace-hidden")
        before_documents, before_cards = _workspace_document_ids(client, seeded.client_id)
        assert seeded.document_id in before_documents
        assert seeded.document_id not in before_cards

        deleted = client.delete(
            f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"
        )
        assert deleted.status_code == 200, deleted.text

        after_documents, after_cards = _workspace_document_ids(client, seeded.client_id)
        assert seeded.document_id not in after_documents
        assert seeded.document_id not in after_cards


def test_one_revoked_source_hides_the_whole_document_even_if_rows_look_active(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="one-source-revoked")
        db = client.app.state.app_state.db
        db.execute(
            "UPDATE source_registry SET status='revoked' WHERE source_id=?",
            (seeded.source_ids[0],),
        )

        document = db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
            (seeded.document_id,),
        )
        v2_document = db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM v2_documents WHERE id=?",
            (seeded.v2_document_id,),
        )
        assert tuple(document) == ("active", 1)
        assert tuple(v2_document) == ("active", 1)
        workspace_documents, workspace_cards = _workspace_document_ids(client, seeded.client_id)
        assert seeded.document_id not in workspace_documents
        assert seeded.document_id not in workspace_cards


@pytest.mark.parametrize(
    ("table_name", "column_name"),
    [
        ("documents", "path"),
        ("documents", "original_source_path"),
        ("documents", "document_family_id"),
        ("documents", "origin_id"),
        ("v2_documents", "original_path"),
        ("v2_documents", "managed_path"),
        ("v2_documents", "document_family_id"),
        ("v2_documents", "origin_id"),
    ],
)
def test_revoked_source_linked_by_any_authority_alias_hides_the_whole_document(
    tmp_path: Path, table_name: str, column_name: str
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        suffix = f"alias-{table_name}-{column_name}"
        seeded = _seed_document(client, tmp_path, suffix=suffix)
        db = client.app.state.app_state.db
        row_id = seeded.document_id if table_name == "documents" else seeded.v2_document_id
        alias = str(seeded.file_path) if column_name.endswith("path") else f"{column_name}:{suffix}"
        db.execute(
            f"UPDATE {table_name} SET {column_name}=? WHERE id=?",
            (alias, row_id),
        )
        db.execute(
            "UPDATE source_registry SET raw_reference=?, status='revoked' WHERE source_id=?",
            (alias, seeded.source_ids[0]),
        )

        workspace_documents, workspace_cards = _workspace_document_ids(client, seeded.client_id)
        assert seeded.document_id not in workspace_documents
        assert seeded.document_id not in workspace_cards


def test_delete_preflight_resolves_sources_linked_by_document_and_v2_aliases(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="delete-alias-preflight")
        db = client.app.state.app_state.db
        document_alias = "family:delete-alias-preflight"
        v2_alias = str(tmp_path / "managed" / "delete-alias-preflight-managed.md")
        db.execute(
            "UPDATE documents SET document_family_id=? WHERE id=?",
            (document_alias, seeded.document_id),
        )
        db.execute(
            "UPDATE v2_documents SET managed_path=? WHERE id=?",
            (v2_alias, seeded.v2_document_id),
        )
        db.execute(
            "UPDATE source_registry SET raw_reference=? WHERE source_id=?",
            (document_alias, seeded.source_ids[0]),
        )
        db.execute(
            "UPDATE source_registry SET raw_reference=? WHERE source_id=?",
            (v2_alias, seeded.source_ids[1]),
        )

        deleted = client.delete(
            f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"
        )

        assert deleted.status_code == 200, deleted.text
        assert set(deleted.json()["sourceIds"]) == set(seeded.source_ids)


def test_family_member_alias_is_part_of_the_same_document_authority(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="family-member-alias")
        db = client.app.state.app_state.db
        family_id = "family:shared-authority"
        member_id = "doc-lifecycle-family-member"
        member_path = str(tmp_path / "managed" / "family-member.md")
        db.execute(
            "UPDATE documents SET document_family_id=? WHERE id=?",
            (family_id, seeded.document_id),
        )
        db.execute(
            """
            INSERT INTO documents(
                id, client_id, folder_id, title, path, original_source_path,
                kind, source, excerpt, tags_json, created_at, document_family_id
            ) VALUES(?, ?, NULL, '同族物理成员', ?, ?, 'markdown', 'managed',
                     '同一份资料的另一个物理成员', '[]', '2026-07-20T00:00:00+00:00', ?)
            """,
            (member_id, seeded.client_id, member_path, member_path, family_id),
        )
        db.execute(
            "UPDATE source_registry SET raw_reference=?, status='revoked' WHERE source_id=?",
            (member_path, seeded.source_ids[0]),
        )

        workspace_documents, workspace_cards = _workspace_document_ids(client, seeded.client_id)
        assert seeded.document_id not in workspace_documents
        assert seeded.document_id not in workspace_cards


def test_remote_tombstone_resolves_a_v2_path_alias_and_closes_all_projections(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_organization_workspace(client, "remote-v2-path-alias")
        seeded = _seed_document(
            client, tmp_path, suffix="remote-v2-path-alias", source_count=1
        )
        db = client.app.state.app_state.db
        alias = str(tmp_path / "managed" / "remote-v2-path-alias.md")
        db.execute(
            "UPDATE v2_documents SET managed_path=? WHERE id=?",
            (alias, seeded.v2_document_id),
        )
        source = db.fetchone(
            """
            SELECT lifecycle_version, org_id, sandbox_id
              FROM source_registry WHERE source_id=?
            """,
            (seeded.source_ids[0],),
        )
        db.execute(
            "UPDATE source_registry SET raw_reference=? WHERE source_id=?",
            (alias, seeded.source_ids[0]),
        )

        apply_remote_lifecycle_event(
            db,
            source_id=seeded.source_ids[0],
            incoming_status="revoked",
            incoming_lifecycle_version=int(source["lifecycle_version"]) + 1,
            organization_id=str(source["org_id"]),
            sandbox_id=str(source["sandbox_id"]),
            event_id="remote-v2-path-alias-event",
            occurred_at="2026-07-20T00:00:00+00:00",
        )

        assert tuple(
            db.fetchone(
                "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
                (seeded.document_id,),
            )
        ) == ("revoked", 0)
        assert tuple(
            db.fetchone(
                "SELECT lifecycle_status, is_searchable FROM v2_documents WHERE id=?",
                (seeded.v2_document_id,),
            )
        ) == ("revoked", 0)


def test_source_less_historical_document_remains_visible_in_files_ui(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="historical-no-source", source_count=0)

        workspace_documents, workspace_cards = _workspace_document_ids(client, seeded.client_id)
        assert seeded.document_id in workspace_documents
        # Historical metadata remains visible in the file list, but source-less
        # content is not promoted into an AI-readable document card without an
        # explicit authority reconciliation receipt.
        assert seeded.document_id not in workspace_cards


def test_recoverable_list_contains_only_requested_workspace(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        first = _seed_document(client, tmp_path, suffix="recoverable-a")
        second = _seed_document(client, tmp_path, suffix="recoverable-b")
        for seeded in (first, second):
            deleted = client.delete(
                f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"
            )
            assert deleted.status_code == 200, deleted.text

        response = client.get(
            f"/api/v1/clients/{first.client_id}/documents/recoverable"
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        if isinstance(payload, list):
            items = payload
        else:
            items = (
                payload.get("items")
                or payload.get("documents")
                or payload.get("recoverableDocuments")
            )
        assert isinstance(items, list)
        assert {str(item["documentId"]) for item in items} == {first.document_id}
        assert all(str(item.get("clientId") or first.client_id) == first.client_id for item in items)
        assert all(item.get("retentionUntil") for item in items)
        assert all(item.get("revokeCommandId") for item in items)
        assert all(item.get("effectState") == "completed" for item in items)
        assert all(item.get("restorable") is True for item in items)


def test_restored_document_disappears_from_recoverable_list(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="recoverable-then-restored")
        endpoint = f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"
        deleted = client.delete(endpoint)
        assert deleted.status_code == 200, deleted.text

        before = client.get(f"/api/v1/clients/{seeded.client_id}/documents/recoverable")
        assert before.status_code == 200, before.text
        assert [item["documentId"] for item in before.json()["items"]] == [seeded.document_id]

        restored = client.post(
            endpoint + "/restore",
            json={"revokeCommandId": deleted.json()["lifecycleCommandId"]},
        )
        assert restored.status_code == 200, restored.text
        after = client.get(f"/api/v1/clients/{seeded.client_id}/documents/recoverable")
        assert after.status_code == 200, after.text
        assert after.json()["items"] == []


def test_restore_reopens_the_same_stable_ids(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="stable-id")
        db = client.app.state.app_state.db
        endpoint = f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"

        deleted = client.delete(endpoint)
        assert deleted.status_code == 200, deleted.text
        restored = client.post(
            endpoint + "/restore",
            headers={"Idempotency-Key": "frontend-opposition-stable-id"},
            json={"revokeCommandId": deleted.json()["lifecycleCommandId"]},
        )
        assert restored.status_code == 200, restored.text

        assert str(db.fetchone("SELECT id FROM documents WHERE id=?", (seeded.document_id,))["id"]) == seeded.document_id
        assert str(db.fetchone("SELECT id FROM v2_documents WHERE id=?", (seeded.v2_document_id,))["id"]) == seeded.v2_document_id
        restored_sources = {
            str(row["source_id"])
            for row in db.fetchall(
                "SELECT source_id FROM source_registry WHERE source_id IN (?, ?)",
                seeded.source_ids,
            )
        }
        assert restored_sources == set(seeded.source_ids)
        assert seeded.file_path.is_file()
        # This low-level fixture deliberately has no knowledge-version/chunk or
        # import-publication receipt.  Restore must preserve its stable rows and
        # reactivate source authorization, but must not invent queryability for
        # an incomplete document.  Real imported documents are covered by the
        # end-to-end restore/read test in test_revoked_reimport_contract.py.
        assert tuple(
            db.fetchone(
                "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
                (seeded.document_id,),
            )
        ) == ("active", 0)
        workspace_documents, workspace_cards = _workspace_document_ids(client, seeded.client_id)
        assert seeded.document_id not in workspace_documents
        assert seeded.document_id not in workspace_cards


@pytest.mark.parametrize("scope_column", ["organization_id", "sandbox_id"])
def test_restore_rejects_a_receipt_outside_the_frozen_scope(
    tmp_path: Path, scope_column: str
) -> None:
    with TestClient(create_app(tmp_path / scope_column), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix=f"scope-{scope_column}")
        db = client.app.state.app_state.db
        endpoint = f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"
        deleted = client.delete(endpoint)
        assert deleted.status_code == 200, deleted.text
        command_id = str(deleted.json()["lifecycleCommandId"])
        recycled_path = Path(str(deleted.json()["recycledPath"]))

        db.execute(
            f"UPDATE source_lifecycle_commands SET {scope_column}=? WHERE command_id=?",
            (f"foreign-{scope_column}", command_id),
        )
        refused = client.post(
            endpoint + "/restore",
            json={"revokeCommandId": command_id},
        )

        assert refused.status_code == 404, refused.text
        assert refused.json()["detail"] == "没有可用于恢复的撤销回执"
        assert str(
            db.fetchone(
                "SELECT lifecycle_status FROM documents WHERE id=?", (seeded.document_id,)
            )["lifecycle_status"]
        ) == "revoked"
        assert recycled_path.is_file()
        assert not seeded.file_path.exists()
        assert int(
            db.scalar(
                "SELECT COUNT(*) FROM source_lifecycle_commands WHERE command_type='restore' AND target_id=?",
                (seeded.document_id,),
            )
            or 0
        ) == 0


def _create_organization_workspace(client: TestClient, suffix: str) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": f"回收站范围-{suffix}",
            "cloudApiUrl": f"https://trash-{suffix}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org_trash_{suffix}",
        user_id=f"user_trash_{suffix}",
        primary_role="admin",
        online=False,
    )
    return sandbox_id


def _create_client(client: TestClient, suffix: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": f"回收站客户-{suffix}",
            "alias": suffix,
            "domain": "独立反对测试",
            "type": "公益组织",
            "intro": "一次性范围验证",
            "stage": "active",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def test_recoverable_list_never_leaks_another_organization_or_sandbox(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_a = _create_organization_workspace(client, "recover-list-a")
        first = _seed_document(client, tmp_path, suffix="recover-org-a")
        deleted_a = client.delete(
            f"/api/v1/clients/{first.client_id}/documents/{first.document_id}"
        )
        assert deleted_a.status_code == 200, deleted_a.text

        _create_organization_workspace(client, "recover-list-b")
        second = _seed_document(client, tmp_path, suffix="recover-org-b")
        deleted_b = client.delete(
            f"/api/v1/clients/{second.client_id}/documents/{second.document_id}"
        )
        assert deleted_b.status_code == 200, deleted_b.text

        activated = client.post(f"/api/v1/workspaces/{sandbox_a}/activate")
        assert activated.status_code == 200, activated.text
        bind_verified_organization_identity(
            client,
            sandbox_a,
            organization_id="org_trash_recover-list-a",
            user_id="user_trash_recover-list-a",
            primary_role="admin",
            online=False,
        )
        response = client.get(
            f"/api/v1/clients/{first.client_id}/documents/recoverable"
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["organizationId"] == "org_trash_recover-list-a"
        assert payload["sandboxId"] == sandbox_a
        assert {item["documentId"] for item in payload["items"]} == {first.document_id}
        assert second.document_id not in {item["documentId"] for item in payload["items"]}


def test_legacy_trash_clear_never_deletes_another_workspace(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_a = _create_organization_workspace(client, "a")
        client_a = _create_client(client, "a")
        _create_organization_workspace(client, "b")
        client_b = _create_client(client, "b")
        db = client.app.state.app_state.db
        data_dir = client.app.state.app_state.data_dir

        source_a = tmp_path / "scope-a.md"
        source_b = tmp_path / "scope-b.md"
        source_a.write_text("workspace-a", encoding="utf-8")
        source_b.write_text("workspace-b", encoding="utf-8")
        trash_file(db, data_dir, source_path=source_a, client_id=client_a, reason="user_delete")
        trash_file(db, data_dir, source_path=source_b, client_id=client_b, reason="user_delete")
        foreign_row = db.fetchone(
            "SELECT trashed_path FROM trashed_files WHERE client_id=?", (client_b,)
        )
        foreign_path = Path(str(foreign_row["trashed_path"]))
        own_row = db.fetchone(
            "SELECT trashed_path FROM trashed_files WHERE client_id=?", (client_a,)
        )
        own_path = Path(str(own_row["trashed_path"]))

        activated = client.post(f"/api/v1/workspaces/{sandbox_a}/activate")
        assert activated.status_code == 200, activated.text
        cleared = client.post("/api/v1/trash/clear")

        if cleared.status_code == 200:
            assert db.fetchone(
                "SELECT id FROM trashed_files WHERE client_id=?", (client_b,)
            ) is not None
            assert foreign_path.is_file()
        else:
            assert cleared.status_code in {401, 403, 404, 405, 409}
        assert db.fetchone(
            "SELECT id FROM trashed_files WHERE client_id=?", (client_a,)
        ) is not None
        assert db.fetchone(
            "SELECT id FROM trashed_files WHERE client_id=?", (client_b,)
        ) is not None
        assert own_path.is_file()
        assert foreign_path.is_file()


def test_renderer_exposes_recoverable_list_and_restore_action() -> None:
    api_source = (REPO_ROOT / "src/renderer/lib/api.ts").read_text(encoding="utf-8")
    app_source = (REPO_ROOT / "src/renderer/App.tsx").read_text(encoding="utf-8")

    assert "export async function listRecoverableClientDocuments" in api_source
    assert "export async function restoreClientDocument" in api_source
    assert "documents/${encodeURIComponent(documentId)}/restore" in api_source
    assert "restoreClientDocument(" in app_source
    assert 'data-testid="client-document-trash-open"' in app_source
    assert "client-document-trash-restore-" in app_source
