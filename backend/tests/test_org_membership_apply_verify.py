from __future__ import annotations

import sys
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.sandbox_registry import (  # noqa: E402
    ensure_organization_sandbox_for_session,
    get_active_sandbox_id,
    get_sandbox_setting,
)
from verified_workspace import bind_verified_organization_identity  # noqa: E402


BASE_URL = "http://127.0.0.1:47830"


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    return client


def seed_verified_source_workspace(client: TestClient) -> str:
    state = client.app.state.app_state
    workspace = ensure_organization_sandbox_for_session(
        state.db,
        organization_id="org_old",
        organization_name="原组织",
        cloud_api_url=BASE_URL,
        cloud_instance_id="cloud_membership",
        defer_local_draft_migration=True,
    )
    bind_verified_organization_identity(
        client,
        workspace.id,
        organization_id="org_old",
        organization_name="原组织",
        cloud_instance_id="cloud_membership",
        user_id="user_membership",
        access_token="token_demo",
    )
    state.cloud_api_url = BASE_URL
    return workspace.id


def approved_target_user() -> dict[str, object]:
    return {
        "id": "user_membership",
        "organizationId": "org_new",
        "organizationName": "新组织",
        "email": "user_membership@example.test",
        "fullName": "测试成员",
        "primaryRole": "employee",
        "accountStatus": "approved",
        "membershipStatus": "approved",
        "departmentId": "dep_1",
        "departmentName": "产品",
    }


def test_apply_org_membership_switches_scope_before_creating_workspace_client(tmp_path: Path, monkeypatch):
    client = make_client(tmp_path)
    state = client.app.state.app_state
    source_sandbox_id = seed_verified_source_workspace(client)

    def fake_request(method: str, url: str, json=None, headers=None, timeout=None):
        assert (headers or {}).get("Authorization") == "Bearer token_demo"
        if url.endswith("/api/v1/me/org-membership/apply"):
            assert method == "POST"
            assert json == {"inviteCode": "INVITE_1"}
            return httpx.Response(200, json={"hasOrganization": False, "membershipStatus": "none"})
        if url.endswith("/api/v1/me/org-membership"):
            assert method == "GET"
            return httpx.Response(
                200,
                json={
                    "hasOrganization": True,
                    "organizationId": "org_new",
                    "organizationName": "新组织",
                    "departmentId": "dep_1",
                    "departmentName": "产品",
                    "membershipStatus": "approved",
                },
            )
        if url.endswith("/api/v1/auth/me"):
            assert method == "GET"
            return httpx.Response(200, json=approved_target_user())
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr(app_main.httpx, "request", fake_request)

    resp = client.post("/api/v1/me/org-membership/apply", json={"inviteCode": "INVITE_1"})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["organizationId"] == "org_new"
    assert payload["membershipStatus"] == "approved"
    assert payload["organizationWorkspaceClientId"]

    target_sandbox_id = get_active_sandbox_id(state.db)
    assert target_sandbox_id != source_sandbox_id
    target = state.db.fetchone(
        "SELECT organization_id, cloud_instance_id, identity_state FROM sandboxes WHERE id = ?",
        (target_sandbox_id,),
    )
    assert dict(target) == {
        "organization_id": "org_new",
        "cloud_instance_id": "cloud_membership",
        "identity_state": "verified",
    }
    assert get_sandbox_setting(state.db, source_sandbox_id, "cloud_access_token", "") == ""
    assert get_sandbox_setting(state.db, source_sandbox_id, "cloud_session_user", "") == ""
    assert get_sandbox_setting(state.db, target_sandbox_id, "cloud_access_token", "") == "token_demo"
    assert '"organizationId":"org_new"' in get_sandbox_setting(
        state.db, target_sandbox_id, "cloud_session_user", ""
    ).replace(" ", "")

    workspace_clients = state.db.fetchall(
        "SELECT id, sandbox_id FROM clients WHERE type = 'organization_workspace' ORDER BY id"
    )
    assert [(str(row["id"]), str(row["sandbox_id"])) for row in workspace_clients] == [
        (payload["organizationWorkspaceClientId"], target_sandbox_id)
    ]


def test_apply_org_membership_unconfirmed_does_not_change_local_scope(tmp_path: Path, monkeypatch):
    client = make_client(tmp_path)
    state = client.app.state.app_state
    source_sandbox_id = seed_verified_source_workspace(client)
    sandbox_count_before = int(state.db.fetchone("SELECT COUNT(*) AS count FROM sandboxes")["count"])

    def fake_request(method: str, url: str, json=None, headers=None, timeout=None):
        assert (headers or {}).get("Authorization") == "Bearer token_demo"
        if url.endswith("/api/v1/me/org-membership/apply"):
            return httpx.Response(200, json={"hasOrganization": False, "membershipStatus": "none"})
        if url.endswith("/api/v1/me/org-membership"):
            return httpx.Response(200, json={"hasOrganization": False, "membershipStatus": "none"})
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr(app_main.httpx, "request", fake_request)

    resp = client.post("/api/v1/me/org-membership/apply", json={"inviteCode": "INVITE_2"})
    assert resp.status_code == 502, resp.text
    assert "云端尚未确认入组状态" in resp.text
    assert get_active_sandbox_id(state.db) == source_sandbox_id
    assert int(state.db.fetchone("SELECT COUNT(*) AS count FROM sandboxes")["count"]) == sandbox_count_before
    assert get_sandbox_setting(state.db, source_sandbox_id, "cloud_access_token", "") == "token_demo"
    assert state.db.fetchone("SELECT COUNT(*) AS count FROM clients WHERE type = 'organization_workspace'")["count"] == 0


def test_apply_org_membership_rejects_auth_user_from_another_org_without_local_writes(tmp_path: Path, monkeypatch):
    client = make_client(tmp_path)
    state = client.app.state.app_state
    source_sandbox_id = seed_verified_source_workspace(client)
    sandbox_count_before = int(state.db.fetchone("SELECT COUNT(*) AS count FROM sandboxes")["count"])

    def fake_request(method: str, url: str, json=None, headers=None, timeout=None):
        if url.endswith("/api/v1/me/org-membership/apply"):
            return httpx.Response(
                200,
                json={
                    "hasOrganization": True,
                    "organizationId": "org_new",
                    "organizationName": "新组织",
                    "membershipStatus": "approved",
                },
            )
        if url.endswith("/api/v1/auth/me"):
            stale_user = approved_target_user()
            stale_user["organizationId"] = "org_wrong"
            return httpx.Response(200, json=stale_user)
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr(app_main.httpx, "request", fake_request)

    resp = client.post("/api/v1/me/org-membership/apply", json={"inviteCode": "INVITE_3"})
    assert resp.status_code == 409, resp.text
    assert "云端用户与入组组织不一致" in resp.text
    assert get_active_sandbox_id(state.db) == source_sandbox_id
    assert int(state.db.fetchone("SELECT COUNT(*) AS count FROM sandboxes")["count"]) == sandbox_count_before
    assert get_sandbox_setting(state.db, source_sandbox_id, "cloud_access_token", "") == "token_demo"
    assert state.db.fetchone("SELECT COUNT(*) AS count FROM clients WHERE type = 'organization_workspace'")["count"] == 0
