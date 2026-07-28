from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import DEFAULT_ORG_ID, create_app, now_iso


def _make_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    monkeypatch.setenv("YIYU_CLOUD_DATA_DIR", str(tmp_path / "cloud-data"))
    monkeypatch.setenv("YIYU_CLOUD_BOOTSTRAP_ADMIN_PASSWORD", "Admin123!")
    return TestClient(create_app(), raise_server_exceptions=False)


def _auth_headers(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@yiyu-system.com", "password": "Admin123!"},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['accessToken']}"}


def _seed_client(client: TestClient, client_id: str, name: str) -> None:
    timestamp = now_iso()
    client.app.state.app_state.db.execute(
        """
        INSERT INTO clients(id, organization_id, name, alias, created_at, updated_at)
        VALUES(?, ?, ?, ?, ?, ?)
        """,
        (client_id, DEFAULT_ORG_ID, name, name, timestamp, timestamp),
    )


def _create_event_line(
    client: TestClient,
    headers: dict[str, str],
    client_id: str,
    name: str,
) -> str:
    response = client.post(
        "/api/v1/event-lines",
        headers=headers,
        json={
            "name": name,
            "kind": "project_line",
            "primaryClientId": client_id,
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _default_list_id(client: TestClient) -> str:
    row = client.app.state.app_state.db.fetchone(
        """
        SELECT id FROM task_lists
        WHERE organization_id = ? AND archived_at IS NULL AND is_default = 1
        ORDER BY sort_order ASC, id ASC LIMIT 1
        """,
        (DEFAULT_ORG_ID,),
    )
    assert row is not None
    return str(row["id"])


def _payload(
    task_id: str,
    list_id: str,
    *,
    client_id: str | None,
    event_line_id: str | None,
) -> dict[str, object]:
    return {
        "id": task_id,
        "title": task_id,
        "listId": list_id,
        "clientId": client_id,
        "eventLineId": event_line_id,
        "collaboratorIds": [],
    }


def test_cloud_task_project_and_event_line_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _auth_headers(client)
        project_a = "client_task_line_contract_a"
        project_b = "client_task_line_contract_b"
        _seed_client(client, project_a, "云端项目 A")
        _seed_client(client, project_b, "云端项目 B")
        line_a = _create_event_line(client, headers, project_a, "云端项目 A 事件线")
        line_b = _create_event_line(client, headers, project_b, "云端项目 B 事件线")
        list_id = _default_list_id(client)

        project_only = client.post(
            "/api/v1/tasks",
            headers=headers,
            json=_payload(
                "task_cloud_project_only",
                list_id,
                client_id=project_a,
                event_line_id=None,
            ),
        )
        assert project_only.status_code == 200, project_only.text
        assert project_only.json()["clientId"] == project_a
        assert project_only.json()["eventLineId"] in ("", None)

        linked = client.post(
            "/api/v1/tasks",
            headers=headers,
            json=_payload(
                "task_cloud_same_project",
                list_id,
                client_id=project_a,
                event_line_id=line_a,
            ),
        )
        assert linked.status_code == 200, linked.text
        assert linked.json()["clientId"] == project_a
        assert linked.json()["eventLineId"] == line_a

        cross_create = client.post(
            "/api/v1/tasks",
            headers=headers,
            json=_payload(
                "task_cloud_cross_project",
                list_id,
                client_id=project_a,
                event_line_id=line_b,
            ),
        )
        assert cross_create.status_code == 409, cross_create.text
        assert cross_create.json()["detail"] == "所选事件线不属于当前项目，请重新选择"
        assert client.app.state.app_state.db.fetchone(
            "SELECT id FROM tasks WHERE id = 'task_cloud_cross_project'"
        ) is None

        missing_project = client.post(
            "/api/v1/tasks",
            headers=headers,
            json=_payload(
                "task_cloud_missing_project",
                list_id,
                client_id=None,
                event_line_id=line_b,
            ),
        )
        assert missing_project.status_code == 422, missing_project.text
        assert missing_project.json()["detail"] == "请先选择项目，再关联事件线"

        task_id = str(project_only.json()["id"])
        cross_update = client.patch(
            f"/api/v1/tasks/{task_id}",
            headers=headers,
            json={"eventLineId": line_b},
        )
        assert cross_update.status_code == 409, cross_update.text
        assert cross_update.json()["detail"] == "所选事件线不属于当前项目，请重新选择"

        row = client.app.state.app_state.db.fetchone(
            "SELECT client_id, event_line_id FROM tasks WHERE id = ?",
            (task_id,),
        )
        assert row is not None
        assert str(row["client_id"]) == project_a
        assert row["event_line_id"] is None
