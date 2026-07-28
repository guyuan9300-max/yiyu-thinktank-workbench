from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


def _create_client(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "任务归属验收",
            "type": "项目",
            "intro": "",
            "stage": "active",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_event_line(client: TestClient, client_id: str, name: str) -> str:
    response = client.post(
        "/api/v1/event-lines",
        json={
            "name": name,
            "kind": "project_line",
            "primaryClientId": client_id,
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _task_payload(
    title: str,
    *,
    client_id: str | None,
    event_line_id: str | None,
) -> dict[str, object]:
    return {
        "title": title,
        "desc": "",
        "priority": "normal",
        "listId": "list-0",
        "clientId": client_id,
        "eventLineId": event_line_id,
    }


def test_local_task_project_and_event_line_contract(tmp_path: Path) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        project_a = _create_client(client, "本地项目 A")
        project_b = _create_client(client, "本地项目 B")
        line_a = _create_event_line(client, project_a, "项目 A 事件线")
        line_b = _create_event_line(client, project_b, "项目 B 事件线")

        project_only = client.post(
            "/api/v1/tasks",
            json=_task_payload(
                "仅归属项目",
                client_id=project_a,
                event_line_id=None,
            ),
        )
        assert project_only.status_code == 200, project_only.text
        assert project_only.json()["clientId"] == project_a
        assert project_only.json()["eventLineId"] in ("", None)

        linked = client.post(
            "/api/v1/tasks",
            json=_task_payload(
                "同项目事件线任务",
                client_id=project_a,
                event_line_id=line_a,
            ),
        )
        assert linked.status_code == 200, linked.text
        assert linked.json()["clientId"] == project_a
        assert linked.json()["eventLineId"] == line_a

        cross_create = client.post(
            "/api/v1/tasks",
            json=_task_payload(
                "跨项目创建应失败",
                client_id=project_a,
                event_line_id=line_b,
            ),
        )
        assert cross_create.status_code == 409, cross_create.text
        assert cross_create.json()["detail"] == "所选事件线不属于当前项目，请重新选择"

        missing_project = client.post(
            "/api/v1/tasks",
            json=_task_payload(
                "未选项目不应挂事件线",
                client_id=None,
                event_line_id=line_b,
            ),
        )
        assert missing_project.status_code == 422, missing_project.text
        assert missing_project.json()["detail"] == "请先选择项目，再关联事件线"

        project_only_id = str(project_only.json()["id"])
        cross_update = client.patch(
            f"/api/v1/tasks/{project_only_id}",
            json={"eventLineId": line_b},
        )
        assert cross_update.status_code == 409, cross_update.text
        assert cross_update.json()["detail"] == "所选事件线不属于当前项目，请重新选择"

        row = client.app.state.app_state.db.fetchone(
            "SELECT client_id, event_line_id FROM tasks WHERE id = ?",
            (project_only_id,),
        )
        assert row is not None
        assert str(row["client_id"]) == project_a
        assert row["event_line_id"] is None


def test_local_task_project_change_cannot_keep_previous_event_line(
    tmp_path: Path,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        project_a = _create_client(client, "切换项目 A")
        project_b = _create_client(client, "切换项目 B")
        line_a = _create_event_line(client, project_a, "切换项目 A 事件线")
        created = client.post(
            "/api/v1/tasks",
            json=_task_payload(
                "切换项目任务",
                client_id=project_a,
                event_line_id=line_a,
            ),
        )
        assert created.status_code == 200, created.text
        task_id = str(created.json()["id"])

        response = client.patch(
            f"/api/v1/tasks/{task_id}",
            json={"clientId": project_b},
        )
        assert response.status_code == 409, response.text

        row = client.app.state.app_state.db.fetchone(
            "SELECT client_id, event_line_id FROM tasks WHERE id = ?",
            (task_id,),
        )
        assert row is not None
        assert str(row["client_id"]) == project_a
        assert str(row["event_line_id"]) == line_a
