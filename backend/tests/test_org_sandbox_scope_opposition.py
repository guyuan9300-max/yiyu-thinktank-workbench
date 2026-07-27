from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


def _client(tmp_path: Path) -> TestClient:
    client = TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)
    client.__enter__()
    return client


def _clone_row(db, table: str, source_id: str, **updates: object) -> str:
    row = db.fetchone(f"SELECT * FROM {table} WHERE id = ?", (source_id,))
    assert row is not None
    payload = dict(row)
    payload.update(updates)
    columns = list(payload.keys())
    db.execute(
        f"INSERT INTO {table}({', '.join(columns)}) VALUES({', '.join('?' for _ in columns)})",
        tuple(payload[column] for column in columns),
    )
    return str(payload["id"])


def test_unbound_local_workspace_does_not_project_org_bound_task(tmp_path: Path) -> None:
    client = _client(tmp_path)
    db = client.app.state.app_state.db
    created = client.post(
        "/api/v1/tasks",
        json={
            "title": "本地可见任务",
            "desc": "本地草稿",
            "priority": "normal",
            "listId": "list-0",
        },
    )
    assert created.status_code == 200, created.text
    local_task_id = created.json()["id"]
    foreign_task_id = _clone_row(
        db,
        "tasks",
        local_task_id,
        id="foreign-org-task",
        organization_id="org-foreign",
        title="不应进入本地列表的机构任务",
    )

    board = client.get("/api/v1/tasks")
    assert board.status_code == 200, board.text
    visible_ids = {item["id"] for item in board.json()["tasks"]}
    assert local_task_id in visible_ids
    assert foreign_task_id not in visible_ids

    detail = client.get(f"/api/v1/tasks/{foreign_task_id}/activity")
    assert detail.status_code == 404


def test_project_agent_state_rejects_foreign_sandbox_event_line_id(tmp_path: Path) -> None:
    client = _client(tmp_path)
    db = client.app.state.app_state.db
    created_client = client.post(
        "/api/v1/clients",
        json={
            "name": "范围反例客户",
            "alias": "范围反例",
            "domain": "公益",
            "type": "内部陪伴",
            "intro": "用于项目直读隔离反例",
            "stage": "推进中",
        },
    )
    assert created_client.status_code == 200, created_client.text
    event_line = client.post(
        "/api/v1/event-lines",
        json={
            "name": "范围反例事件线",
            "kind": "project_line",
            "primaryClientId": created_client.json()["id"],
        },
    )
    assert event_line.status_code == 200, event_line.text
    event_line_id = event_line.json()["id"]
    db.execute(
        "UPDATE event_lines SET sandbox_id = ?, organization_id = ? WHERE id = ?",
        ("foreign-sandbox", "foreign-org", event_line_id),
    )

    response = client.get(f"/api/v1/projects/{event_line_id}/agent-state")
    assert response.status_code == 404
