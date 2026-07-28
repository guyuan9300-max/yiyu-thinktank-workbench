from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as app_main
from app.services.sandbox_registry import (
    activate_sandbox,
    ensure_organization_sandbox_for_session,
    set_sandbox_setting,
)


class PayloadResponse:
    headers: dict[str, str] = {}

    def __init__(self, payload: object, status_code: int = 200) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)
        self.content = self.text.encode("utf-8")

    def json(self) -> object:
        return self._payload


def seed_verified_workspace(state: Any) -> tuple[str, str, str, str]:
    organization_id = "org-delete-contract"
    cloud_instance_id = "cloud-delete-contract"
    cloud_url = "https://event-delete.example.test"
    user_id = "user-delete-admin"
    workspace = ensure_organization_sandbox_for_session(
        state.db,
        organization_id=organization_id,
        organization_name="删除合同组织",
        cloud_api_url=cloud_url,
        cloud_instance_id=cloud_instance_id,
    )
    sandbox_id = workspace.id
    session = json.dumps(
        {
            "id": user_id,
            "organizationId": organization_id,
            "organizationName": "删除合同组织",
            "email": "admin@example.test",
            "fullName": "删除管理员",
            "primaryRole": "admin",
            "accountStatus": "approved",
            "membershipStatus": "approved",
        },
        ensure_ascii=False,
    )
    set_sandbox_setting(state.db, sandbox_id, "cloud_access_token", "delete-token")
    set_sandbox_setting(state.db, sandbox_id, "cloud_refresh_token", "delete-refresh")
    set_sandbox_setting(state.db, sandbox_id, "cloud_session_user", session)
    set_sandbox_setting(state.db, sandbox_id, "cloud_session_user_snapshot", session)
    activate_sandbox(state.db, sandbox_id)
    state.db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, color,
            created_at, updated_at
        ) VALUES(
            'delete-client', ?, '删除合同客户', '', '', 'project', '', 'active',
            '#5B7BFE', '2026-07-20T00:00:00Z', '2026-07-20T00:00:00Z'
        )
        """,
        (sandbox_id,),
    )
    state.db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, cloud_id, name, kind, status,
            primary_client_id, primary_client_name, owner_id, visibility_scope,
            participant_ids_json, sync_status, created_at, updated_at
        ) VALUES(
            'local-delete-line', ?, ?, 'cloud-delete-line', '必须永久删除的事件线',
            'custom', 'active', 'delete-client', '删除合同客户', ?, 'project_public',
            '[]', 'synced', '2026-07-20T00:00:00Z', '2026-07-20T00:00:00Z'
        )
        """,
        (sandbox_id, organization_id, user_id),
    )
    return sandbox_id, organization_id, cloud_instance_id, cloud_url


def test_delete_endpoint_refuses_physical_delete_and_preserves_all_history(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    sandbox_id, organization_id, _cloud_instance_id, _cloud_url = seed_verified_workspace(state)
    cloud_calls: list[tuple[str, str]] = []

    def fake_http_request(method: str, url: str, **_kwargs: Any) -> PayloadResponse:
        cloud_calls.append((method, url))
        raise AssertionError("physical delete must stop before any cloud request")

    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)
    preserved_directory = state.data_dir / "reports" / "report-delete-001"
    preserved_directory.mkdir(parents=True)
    preserved_path = preserved_directory / "正式报告.docx"
    preserved_path.write_bytes(b"report-history-must-survive")
    state.db.execute(
        """
        INSERT INTO event_line_activities(
            id, event_line_id, source_type, source_id, happened_at,
            actor_name, title, summary, metadata_json, is_key, created_at
        ) VALUES('activity-preserve', 'local-delete-line', 'manual_note',
                 'note-preserve', '2026-07-20T00:30:00Z', '删除管理员',
                 '历史记录', '不可被删除接口清除', '{}', 0,
                 '2026-07-20T00:30:00Z')
        """,
    )
    state.db.execute(
        """
        INSERT INTO report_runs(
            id, client_id, event_line_id, sandbox_id, organization_id,
            created_by, output_scope, status, docx_path, created_at, updated_at
        ) VALUES(
            'report-delete-001', 'delete-client', 'local-delete-line', ?, ?,
            'user-delete-admin', 'shared', 'rendered', ?, ?, ?
        )
        """,
        (
            sandbox_id,
            organization_id,
            str(preserved_path),
            "2026-07-20T00:20:00Z",
            "2026-07-20T00:20:00Z",
        ),
    )
    with TestClient(app) as client:
        deleted = client.delete("/api/v1/event-lines/local-delete-line")
        assert deleted.status_code == 410, deleted.text
        assert "归档" in deleted.text
        assert state.db.fetchone(
            "SELECT id FROM event_lines WHERE id = 'local-delete-line'"
        ) is not None
        assert state.db.fetchone(
            "SELECT id FROM event_line_activities WHERE id = 'activity-preserve'"
        ) is not None
        assert state.db.fetchone(
            "SELECT id FROM report_runs WHERE id = 'report-delete-001'"
        ) is not None
        assert preserved_path.read_bytes() == b"report-history-must-survive"
    assert all(method != "DELETE" for method, _url in cloud_calls)


def test_cloud_shadow_without_org_inherits_verified_sandbox_org(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    sandbox_id, organization_id, _cloud_instance_id, cloud_url = (
        seed_verified_workspace(state)
    )

    def fake_http_request(method: str, url: str, **_kwargs: Any) -> PayloadResponse:
        path = url.removeprefix(cloud_url)
        if method == "GET" and path == "/api/v1/clients":
            return PayloadResponse([])
        if method == "GET" and path == "/api/v1/event-lines":
            return PayloadResponse(
                [
                    {
                        "id": "cloud-shadow-no-org",
                        "name": "缺组织字段的旧云事件线",
                        "kind": "custom",
                        "status": "active",
                        "primaryClientId": "delete-client",
                        "primaryClientName": "删除合同客户",
                        "ownerId": "user-delete-admin",
                        "visibilityScope": "project_public",
                        "participantIds": [],
                        "createdAt": "2026-07-20T00:00:00Z",
                        "updatedAt": "2026-07-20T01:00:00Z",
                    }
                ]
            )
        raise AssertionError(f"unexpected cloud request: {method} {path}")

    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/v1/event-lines")

    assert response.status_code == 200, response.text
    row = state.db.fetchone(
        "SELECT sandbox_id, organization_id FROM event_lines "
        "WHERE id = 'cloud-shadow-no-org'",
    )
    assert row is not None
    assert row["sandbox_id"] == sandbox_id
    assert row["organization_id"] == organization_id
