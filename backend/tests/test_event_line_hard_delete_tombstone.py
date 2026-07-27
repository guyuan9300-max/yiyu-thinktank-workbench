from __future__ import annotations

import hashlib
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


def test_hard_delete_writes_scoped_tombstone_and_stale_pull_cannot_resurrect(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    sandbox_id, organization_id, cloud_instance_id, cloud_url = seed_verified_workspace(state)
    cloud_calls: list[tuple[str, str]] = []

    def fake_http_request(method: str, url: str, **kwargs: Any) -> PayloadResponse:
        assert kwargs["headers"]["Authorization"] == "Bearer delete-token"
        path = url.removeprefix(cloud_url)
        cloud_calls.append((method, path))
        if method == "DELETE" and path == "/api/v1/event-lines/cloud-delete-line":
            return PayloadResponse(
                {
                    "id": "cloud-delete-line",
                    "organizationId": organization_id,
                    "name": "必须永久删除的事件线",
                    "kind": "custom",
                    "status": "archived",
                    "primaryClientId": "delete-client",
                    "primaryClientName": "删除合同客户",
                    "ownerId": "user-delete-admin",
                    "visibilityScope": "project_public",
                    "participantIds": [],
                    "createdAt": "2026-07-20T00:00:00Z",
                    "updatedAt": "2026-07-20T01:00:00Z",
                }
            )
        if method == "GET" and path == "/api/v1/clients":
            return PayloadResponse([])
        if method == "GET" and path == "/api/v1/event-lines":
            # A lagging cloud replica still serves the pre-delete row.
            return PayloadResponse(
                [
                    {
                        "id": "cloud-delete-line",
                        "organizationId": organization_id,
                        "name": "过期副本不应复活",
                        "kind": "custom",
                        "status": "active",
                        "primaryClientId": "delete-client",
                        "primaryClientName": "删除合同客户",
                        "ownerId": "user-delete-admin",
                        "visibilityScope": "project_public",
                        "participantIds": [],
                        "createdAt": "2026-07-20T00:00:00Z",
                        "updatedAt": "2026-07-20T00:30:00Z",
                    }
                ]
            )
        raise AssertionError(f"unexpected cloud request: {method} {path}")

    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)
    export_receipt_id = "elx_deleteartifact"
    export_directory = (
        state.data_dir
        / "exports"
        / "event-line-word"
        / hashlib.sha256("local-delete-line".encode()).hexdigest()[:32]
        / export_receipt_id
    )
    export_directory.mkdir(parents=True)
    export_path = export_directory / "删除前导出.docx"
    export_path.write_bytes(b"export-before-purge")
    state.db.execute(
        """
        INSERT INTO event_line_activities(
            id, event_line_id, source_type, source_id, happened_at,
            actor_name, title, summary, metadata_json, is_key, created_at
        ) VALUES(?, 'local-delete-line', 'export', ?, ?, '删除管理员',
                 '导出 Word', '固定快照', ?, 0, ?)
        """,
        (
            export_receipt_id,
            export_receipt_id,
            "2026-07-20T00:30:00Z",
            json.dumps(
                {
                    "contract": "yiyu.event-line-export-receipt.v1",
                    "exportReceiptId": export_receipt_id,
                    "artifactPath": str(export_path.relative_to(state.data_dir)),
                },
                ensure_ascii=False,
            ),
            "2026-07-20T00:30:00Z",
        ),
    )
    report_directory = state.data_dir / "reports" / "report-delete-001"
    report_directory.mkdir(parents=True)
    report_path = report_directory / "正式报告.docx"
    report_path.write_bytes(b"report-before-purge")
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
            str(report_path),
            "2026-07-20T00:20:00Z",
            "2026-07-20T00:20:00Z",
        ),
    )
    with TestClient(app) as client:
        deleted = client.delete("/api/v1/event-lines/local-delete-line")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["status"] == "deleted"
        assert deleted.json()["exportArtifactsPurged"] == 1
        assert deleted.json()["artifactCleanupPending"] == 0

        tombstone = state.db.fetchone(
            """
            SELECT * FROM event_line_delete_tombstones
            WHERE sandbox_id = ? AND organization_id = ? AND cloud_instance_id = ?
              AND cloud_id = 'cloud-delete-line'
            """,
            (sandbox_id, organization_id, cloud_instance_id),
        )
        assert tombstone is not None
        assert tombstone["local_id"] == "local-delete-line"
        assert tombstone["last_sync_error"] == ""
        assert state.db.fetchone(
            "SELECT id FROM event_lines WHERE id = 'local-delete-line'"
        ) is None
        assert state.db.fetchone(
            "SELECT id FROM report_runs WHERE id = 'report-delete-001'"
        ) is None
        assert not export_directory.exists()
        assert not report_directory.exists()

        refreshed = client.get("/api/v1/event-lines")
        assert refreshed.status_code == 200, refreshed.text
        assert all(item["id"] != "cloud-delete-line" for item in refreshed.json())
        assert state.db.fetchone(
            "SELECT id FROM event_lines WHERE cloud_id = 'cloud-delete-line' AND sandbox_id = ?",
            (sandbox_id,),
        ) is None

    assert ("DELETE", "/api/v1/event-lines/cloud-delete-line") in cloud_calls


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
