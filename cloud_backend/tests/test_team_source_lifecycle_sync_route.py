from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import DEFAULT_ORG_ID, create_app


def test_authenticated_batch_route_applies_close_and_rejects_old_revival(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_CLOUD_DATA_DIR", str(tmp_path / "cloud-data"))
    monkeypatch.setenv("YIYU_CLOUD_BOOTSTRAP_ADMIN_PASSWORD", "Admin123!")
    with TestClient(create_app()) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@yiyu-system.com", "password": "Admin123!"},
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        cloud_id = client.get("/api/v1/cloud-instance").json()["cloudInstanceId"]
        client.app.state.app_state.db.execute(
            "INSERT INTO clients(id, organization_id, name, created_at, updated_at) "
            "VALUES('client-route', ?, '路由测试客户', '2026-07-20T00:00:00Z', "
            "'2026-07-20T00:00:00Z')",
            (DEFAULT_ORG_ID,),
        )
        client.app.state.app_state.db.execute(
            """
            CREATE TABLE IF NOT EXISTS team_sync_scope_bindings (
                organization_id TEXT NOT NULL,
                sandbox_id TEXT NOT NULL,
                cloud_instance_id TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY(organization_id, sandbox_id, cloud_instance_id)
            )
            """
        )
        client.app.state.app_state.db.execute(
            "INSERT INTO team_sync_scope_bindings(organization_id, sandbox_id, "
            "cloud_instance_id, status) VALUES(?, 'sandbox-route', ?, 'active')",
            (DEFAULT_ORG_ID, cloud_id),
        )
        scope = {
            "organizationId": DEFAULT_ORG_ID,
            "sandboxId": "sandbox-route",
            "cloudInstanceId": cloud_id,
        }

        active = _item(status="active", lifecycle_version=1, action="upsert", body="正文")
        closed = _item(status="revoked", lifecycle_version=2, action="close", body=None)
        stale = _item(status="active", lifecycle_version=1, action="upsert", body="旧正文")

        unauthenticated = client.post(
            "/api/v1/data-center/items/batch",
            json={"scope": scope, "items": [active]},
        )
        wrong_org_scope = dict(scope)
        wrong_org_scope["organizationId"] = "org-not-authorized"
        wrong_org = client.post(
            "/api/v1/data-center/items/batch",
            headers=headers,
            json={"scope": wrong_org_scope, "items": [active]},
        )
        forged_sandbox_scope = dict(scope)
        forged_sandbox_scope["sandboxId"] = "sandbox-forged"
        forged_sandbox = client.post(
            "/api/v1/data-center/items/batch",
            headers=headers,
            json={"scope": forged_sandbox_scope, "items": [active]},
        )

        first = client.post(
            "/api/v1/data-center/items/batch",
            headers=headers,
            json={"scope": scope, "items": [active]},
        )
        active_read = client.get(
            "/api/v1/data-center/documents/v2-doc-route",
            headers=headers,
            params=scope,
        )
        active_search = client.get(
            "/api/v1/data-center/search",
            headers=headers,
            params={**scope, "query": "正文"},
        )
        second = client.post(
            "/api/v1/data-center/items/batch",
            headers=headers,
            json={"scope": scope, "items": [closed]},
        )
        closed_read = client.get(
            "/api/v1/data-center/documents/v2-doc-route",
            headers=headers,
            params=scope,
        )
        closed_search = client.get(
            "/api/v1/data-center/search",
            headers=headers,
            params={**scope, "query": "正文"},
        )
        replay = client.post(
            "/api/v1/data-center/items/batch",
            headers=headers,
            json={"scope": scope, "items": [stale]},
        )

        assert unauthenticated.status_code == 401
        assert wrong_org.status_code == 403
        assert forged_sandbox.status_code == 403
        assert first.status_code == 200, first.text
        assert active_read.status_code == 200, active_read.text
        assert active_read.json()["v2Document"]["markdownContent"] == "正文"
        assert active_search.status_code == 200, active_search.text
        assert [item["documentKey"] for item in active_search.json()["items"]] == [
            "v2-doc-route"
        ]
        assert second.status_code == 200, second.text
        assert closed_read.status_code == 410, closed_read.text
        assert closed_search.status_code == 200, closed_search.text
        assert closed_search.json()["items"] == []
        assert replay.status_code == 200, replay.text
        assert replay.json()["accepted"] == []
        assert replay.json()["duplicates"] == [
            {"sourceId": "source-route", "teamDocId": "v2-doc-route"}
        ]
        projection = client.app.state.app_state.db.fetchone(
            "SELECT projection_status, document_payload_json "
            "FROM team_document_projection_mirror WHERE document_key='v2-doc-route'"
        )
        assert projection is not None
        assert projection["projection_status"] == "closed"
        assert projection["document_payload_json"] is None


def test_queue_generation_close_can_republish_same_active_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_CLOUD_DATA_DIR", str(tmp_path / "cloud-data"))
    monkeypatch.setenv("YIYU_CLOUD_BOOTSTRAP_ADMIN_PASSWORD", "Admin123!")
    with TestClient(create_app()) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@yiyu-system.com", "password": "Admin123!"},
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        cloud_id = client.get("/api/v1/cloud-instance").json()["cloudInstanceId"]
        client.app.state.app_state.db.execute(
            "INSERT INTO clients(id, organization_id, name, created_at, updated_at) "
            "VALUES('client-route', ?, '路由测试客户', '2026-07-20T00:00:00Z', "
            "'2026-07-20T00:00:00Z')",
            (DEFAULT_ORG_ID,),
        )
        client.app.state.app_state.db.execute(
            """
            CREATE TABLE IF NOT EXISTS team_sync_scope_bindings (
                organization_id TEXT NOT NULL,
                sandbox_id TEXT NOT NULL,
                cloud_instance_id TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY(organization_id, sandbox_id, cloud_instance_id)
            )
            """
        )
        client.app.state.app_state.db.execute(
            """
            INSERT INTO team_sync_scope_bindings(
                organization_id, sandbox_id, cloud_instance_id, status
            ) VALUES(?, 'sandbox-route', ?, 'active')
            """,
            (DEFAULT_ORG_ID, cloud_id),
        )
        scope = {
            "organizationId": DEFAULT_ORG_ID,
            "sandboxId": "sandbox-route",
            "cloudInstanceId": cloud_id,
        }
        stale_close = _item(
            status="active",
            lifecycle_version=2,
            action="close",
            body=None,
        )
        stale_close["closureReason"] = "lifecycle_version_changed_after_enqueue"
        current = _item(
            status="active",
            lifecycle_version=2,
            action="upsert",
            body="恢复后的当前正文",
        )

        first = client.post(
            "/api/v1/data-center/items/batch",
            headers=headers,
            json={"scope": scope, "items": [stale_close]},
        )
        second = client.post(
            "/api/v1/data-center/items/batch",
            headers=headers,
            json={"scope": scope, "items": [current]},
        )
        third = client.post(
            "/api/v1/data-center/items/batch",
            headers=headers,
            json={"scope": scope, "items": [current]},
        )
        read = client.get(
            "/api/v1/data-center/documents/v2-doc-route",
            headers=headers,
            params=scope,
        )

        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert second.json()["accepted"] == [
            {"sourceId": "source-route", "teamDocId": "v2-doc-route"}
        ]
        assert third.status_code == 200, third.text
        assert third.json()["duplicates"] == [
            {"sourceId": "source-route", "teamDocId": "v2-doc-route"}
        ]
        assert read.status_code == 200, read.text
        assert read.json()["v2Document"]["markdownContent"] == "恢复后的当前正文"


def _item(
    *,
    status: str,
    lifecycle_version: int,
    action: str,
    body: str | None,
) -> dict[str, object]:
    member_ids = ["source-route"]
    return {
        "sourceId": "source-route",
        "clientId": "client-route",
        "orgId": DEFAULT_ORG_ID,
        "documentKey": "v2-doc-route",
        "status": status,
        "lifecycleVersion": lifecycle_version,
        "projectionAction": action,
        "closureReason": "route_test_close" if action == "close" else None,
        "sourceStates": [
            {
                "sourceId": "source-route",
                "status": status,
                "lifecycleVersion": lifecycle_version,
            }
        ],
        "membershipRevision": 1,
        "membershipCount": 1,
        "membershipHash": hashlib.sha256(
            json.dumps(member_ids, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest(),
        "v2Document": (
            {"id": "v2-doc-route", "markdownContent": body}
            if body is not None
            else None
        ),
    }
