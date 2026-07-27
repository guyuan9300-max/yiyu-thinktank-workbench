from __future__ import annotations

from pathlib import Path
from threading import Event, Thread

import pytest
from fastapi.testclient import TestClient

from app.main import DEFAULT_ORG_ID, create_app
from app.services import client_lifecycle


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("YIYU_CLOUD_DATA_DIR", str(tmp_path / "cloud-data"))
    monkeypatch.setenv("YIYU_CLOUD_BOOTSTRAP_ADMIN_PASSWORD", "Admin123!")
    return TestClient(create_app(), raise_server_exceptions=False)


def _admin_headers(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@yiyu-system.com", "password": "Admin123!"},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['accessToken']}"}


def _payload(operation_id: str, *, narrative: str = "删除前的项目故事") -> dict:
    return {
        "operationId": operation_id,
        "dimensions": {
            "essence": {
                "narrative": narrative,
                "confidence": "high",
                "references": [],
            }
        },
        "overallConfidence": 0.9,
        "generator": "backend_local_ai",
        "modelName": "test-model",
        "dataLayerGaps": [],
        "trigger": "broadcast_document_activation",
        "factBundleSummary": {"documentCount": 1},
        "clientName": "删除墓碑测试客户",
        "clientAlias": "墓碑测试",
    }


def test_deleted_client_rejects_same_and_different_narrative_operations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _admin_headers(client)
        client_id = "client_deleted_narrative_retry"
        original_payload = _payload("op_before_delete_001")

        created = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=original_payload,
        )
        deleted = client.delete(f"/api/v1/clients/{client_id}", headers=headers)
        same_operation_retry = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=original_payload,
        )
        different_operation_retry = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload("op_after_delete_002", narrative="不得复活的新内容"),
        )

        assert created.status_code == 200, created.text
        assert deleted.status_code == 200, deleted.text
        assert same_operation_retry.status_code == 410, same_operation_retry.text
        assert different_operation_retry.status_code == 410, different_operation_retry.text
        db = client.app.state.app_state.db
        assert db.scalar("SELECT COUNT(*) FROM clients WHERE id = ?", (client_id,)) == 0
        tombstone = db.fetchone(
            """
            SELECT organization_id, reason, deletion_version
            FROM client_deletion_tombstones
            WHERE client_id = ?
            """,
            (client_id,),
        )
        assert tombstone is not None
        assert str(tombstone["organization_id"]) == DEFAULT_ORG_ID
        assert str(tombstone["reason"]) == "manual_delete"
        assert int(tombstone["deletion_version"]) == 1
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_versions WHERE client_id = ?",
            (client_id,),
        ) == 0


def test_never_seen_client_can_still_be_created_by_first_narrative_ingest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _admin_headers(client)
        client_id = "client_never_seen_narrative_ingest"

        response = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload("op_never_seen_001"),
        )

        assert response.status_code == 200, response.text
        db = client.app.state.app_state.db
        assert db.scalar("SELECT COUNT(*) FROM clients WHERE id = ?", (client_id,)) == 1
        assert db.scalar(
            "SELECT COUNT(*) FROM client_deletion_tombstones WHERE client_id = ?",
            (client_id,),
        ) == 0


def test_delayed_client_sync_cannot_resurrect_tombstoned_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _admin_headers(client)
        client_id = "client_deleted_delayed_sync"
        assert client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload("op_delayed_sync_owner_001"),
        ).status_code == 200
        assert client.delete(
            f"/api/v1/clients/{client_id}", headers=headers
        ).status_code == 200

        delayed_sync = client.post(
            "/api/v1/clients",
            headers=headers,
            json={
                "id": client_id,
                "name": "延迟到达的旧客户端副本",
                "alias": "旧副本",
            },
        )

        assert delayed_sync.status_code == 410, delayed_sync.text
        assert delayed_sync.json()["detail"] == "Client has been deleted"
        db = client.app.state.app_state.db
        assert db.scalar("SELECT COUNT(*) FROM clients WHERE id = ?", (client_id,)) == 0
        assert db.scalar(
            "SELECT COUNT(*) FROM client_deletion_tombstones WHERE client_id = ?",
            (client_id,),
        ) == 1


def test_foreign_organization_cannot_learn_that_client_id_was_deleted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        owner_headers = _admin_headers(client)
        client_id = "client_deleted_in_another_org"
        assert client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=owner_headers,
            json=_payload("op_foreign_tombstone_owner_001"),
        ).status_code == 200
        assert client.delete(
            f"/api/v1/clients/{client_id}", headers=owner_headers
        ).status_code == 200

        registered = client.post(
            "/api/v1/auth/register",
            json={
                "email": "tombstone-foreign@example.com",
                "fullName": "墓碑外组织用户",
                "phone": "13800138199",
                "password": "Password123!",
                "organizationName": "墓碑外组织",
            },
        )
        assert registered.status_code == 200, registered.text
        foreign_headers = {
            "Authorization": f"Bearer {registered.json()['accessToken']}"
        }

        response = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=foreign_headers,
            json=_payload("op_foreign_tombstone_probe_001"),
        )

        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "Client not found"
        db = client.app.state.app_state.db
        tombstone = db.fetchone(
            "SELECT organization_id FROM client_deletion_tombstones WHERE client_id = ?",
            (client_id,),
        )
        assert tombstone is not None
        assert str(tombstone["organization_id"]) == DEFAULT_ORG_ID
        assert db.scalar("SELECT COUNT(*) FROM clients WHERE id = ?", (client_id,)) == 0


def test_foreign_organization_client_create_cannot_occupy_tombstoned_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        owner_headers = _admin_headers(client)
        client_id = "client_deleted_foreign_create"
        assert client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=owner_headers,
            json=_payload("op_foreign_create_owner_001"),
        ).status_code == 200
        assert client.delete(
            f"/api/v1/clients/{client_id}", headers=owner_headers
        ).status_code == 200

        registered = client.post(
            "/api/v1/auth/register",
            json={
                "email": "tombstone-foreign-create@example.com",
                "fullName": "墓碑外组织创建者",
                "phone": "13800138200",
                "password": "Password123!",
                "organizationName": "墓碑外组织创建测试",
            },
        )
        assert registered.status_code == 200, registered.text
        foreign_headers = {
            "Authorization": f"Bearer {registered.json()['accessToken']}"
        }

        response = client.post(
            "/api/v1/clients",
            headers=foreign_headers,
            json={"id": client_id, "name": "不得占用的客户编号"},
        )

        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "Client not found"
        db = client.app.state.app_state.db
        assert db.scalar("SELECT COUNT(*) FROM clients WHERE id = ?", (client_id,)) == 0
        tombstone = db.fetchone(
            "SELECT organization_id FROM client_deletion_tombstones WHERE client_id = ?",
            (client_id,),
        )
        assert tombstone is not None
        assert str(tombstone["organization_id"]) == DEFAULT_ORG_ID


def test_delete_absent_fails_closed_before_delayed_first_create(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _admin_headers(client)
        client_id = "client_never_seen_delete_command"

        deletion = client.delete(f"/api/v1/clients/{client_id}", headers=headers)
        delayed_create = client.post(
            "/api/v1/clients",
            headers=headers,
            json={"id": client_id, "name": "云端此前无法验证归属的客户"},
        )

        # 当前 API 没有沙箱绑定或已签名删除命令，必须明确拒绝，不能谎报 200。
        assert deletion.status_code == 404, deletion.text
        assert delayed_create.status_code == 200, delayed_create.text
        db = client.app.state.app_state.db
        assert db.scalar(
            "SELECT COUNT(*) FROM client_deletion_tombstones WHERE client_id = ?",
            (client_id,),
        ) == 0


def test_delete_wins_deterministic_create_and_update_schedule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _admin_headers(client)
        client_id = "client_delete_wins_formal_schedule"
        created = client.post(
            "/api/v1/clients",
            headers=headers,
            json={"id": client_id, "name": "并发删除前客户"},
        )
        assert created.status_code == 200, created.text
        admin_id = str(created.json()["creatorId"])
        db = client.app.state.app_state.db
        original_run_in_transaction = db.run_in_transaction
        delete_has_lock = Event()
        release_delete = Event()
        create_request_started = Event()
        update_request_started = Event()

        def controlled_run_in_transaction(callback, mode: str = "IMMEDIATE"):
            callback_name = getattr(callback, "__name__", "")
            if callback_name == "_delete_with_tombstone":
                def paused_delete(conn):
                    delete_has_lock.set()
                    assert release_delete.wait(timeout=5)
                    return callback(conn)
                return original_run_in_transaction(paused_delete, mode=mode)
            return original_run_in_transaction(callback, mode=mode)

        monkeypatch.setattr(db, "run_in_transaction", controlled_run_in_transaction)
        responses: dict[str, object] = {}

        def run_create() -> None:
            create_request_started.set()
            responses["create"] = client.post(
                "/api/v1/clients",
                headers=headers,
                json={"id": client_id, "name": "延迟创建副本"},
            )

        def run_update() -> None:
            update_request_started.set()
            responses["update"] = client.put(
                f"/api/v1/clients/{client_id}",
                headers=headers,
                json={"name": "不得提交的并发修改", "relatedUserIds": [admin_id]},
            )

        delete_thread = Thread(
            target=lambda: responses.setdefault(
                "delete", client.delete(f"/api/v1/clients/{client_id}", headers=headers)
            ),
            name="delete-winner",
        )
        create_thread = Thread(
            target=run_create,
            name="delayed-create",
        )
        update_thread = Thread(
            target=run_update,
            name="delayed-update",
        )

        delete_thread.start()
        assert delete_has_lock.wait(timeout=5)
        create_thread.start()
        update_thread.start()
        assert create_request_started.wait(timeout=5)
        assert update_request_started.wait(timeout=5)
        release_delete.set()
        for thread in (delete_thread, create_thread, update_thread):
            thread.join(timeout=5)
            assert not thread.is_alive()

        assert responses["delete"].status_code == 200  # type: ignore[attr-defined]
        assert responses["create"].status_code == 410  # type: ignore[attr-defined]
        assert responses["update"].status_code == 410  # type: ignore[attr-defined]
        assert db.scalar("SELECT COUNT(*) FROM clients WHERE id = ?", (client_id,)) == 0
        assert db.scalar(
            "SELECT COUNT(*) FROM client_deletion_tombstones WHERE client_id = ?",
            (client_id,),
        ) == 1
        assert db.scalar(
            "SELECT COUNT(*) FROM client_related_users WHERE client_id = ?",
            (client_id,),
        ) == 0


def test_restore_api_remains_blocked_until_lifecycle_epoch_contract_exists() -> None:
    # TODO(P0 restore): 只有 commandId + expectedDeletionVersion + lifecycleEpoch
    # + 审计回执全部落地后，才能以显式恢复命令替换这道门。
    assert not hasattr(client_lifecycle, "restore_tombstoned_client")
