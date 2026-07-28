from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app, should_preserve_pending_event_line_archive


def _make_client(tmp_path: Path) -> TestClient:
    client = TestClient(create_app(tmp_path / "data"))
    client.__enter__()
    return client


def _seed_local_event_line(client: TestClient, *, status: str = "active") -> str:
    project_response = client.post(
        "/api/v1/clients",
        json={
            "name": "离线归档保护项目",
            "alias": "",
            "domain": "",
            "type": "project",
            "intro": "",
            "stage": "active",
        },
        headers={"Idempotency-Key": f"project-{status}"},
    )
    assert project_response.status_code == 200, project_response.text
    response = client.post(
        "/api/v1/event-lines",
        json={
            "name": "离线归档保护测试",
            "primaryClientId": project_response.json()["id"],
        },
        headers={"Idempotency-Key": f"event-line-{status}"},
    )
    assert response.status_code == 200, response.text
    event_line_id = str(response.json()["id"])
    state = client.app.state.app_state
    state.db.execute(
        """
        UPDATE event_lines
        SET status = ?,
            sync_status = 'local',
            pending_sync_action = ''
        WHERE id = ?
        """,
        (status, event_line_id),
    )
    return event_line_id


def test_local_draft_close_archives_without_cloud_pending_action(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    try:
        event_line_id = _seed_local_event_line(client)

        response = client.post(f"/api/v1/event-lines/{event_line_id}/close")

        assert response.status_code == 200, response.text
        row = client.app.state.app_state.db.fetchone(
            "SELECT status, sync_status, pending_sync_action FROM event_lines WHERE id = ?",
            (event_line_id,),
        )
        assert row is not None
        assert row["status"] == "archived"
        assert row["sync_status"] == "local"
        assert row["pending_sync_action"] == ""
    finally:
        client.__exit__(None, None, None)


def test_local_draft_reopen_restores_active_without_cloud_pending_action(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    try:
        event_line_id = _seed_local_event_line(client, status="archived")

        response = client.post(f"/api/v1/event-lines/{event_line_id}/reopen")

        assert response.status_code == 200, response.text
        row = client.app.state.app_state.db.fetchone(
            "SELECT status, sync_status, pending_sync_action FROM event_lines WHERE id = ?",
            (event_line_id,),
        )
        assert row is not None
        assert row["status"] == "active"
        assert row["sync_status"] == "local"
        assert row["pending_sync_action"] == ""
    finally:
        client.__exit__(None, None, None)


def test_cloud_pull_cannot_overwrite_pending_local_archive() -> None:
    assert should_preserve_pending_event_line_archive(
        local_status="archived",
        local_sync_status="pending",
        local_pending_action="archive",
        incoming_status="active",
    )
    assert not should_preserve_pending_event_line_archive(
        local_status="archived",
        local_sync_status="pending",
        local_pending_action="archive",
        incoming_status="archived",
    )
    assert not should_preserve_pending_event_line_archive(
        local_status="active",
        local_sync_status="pending",
        local_pending_action="archive",
        incoming_status="active",
    )
