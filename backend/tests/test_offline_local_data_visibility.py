from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.sandbox_registry import (  # noqa: E402
    activate_sandbox,
    create_sandbox,
    get_active_sandbox_setting,
    set_sandbox_setting,
    update_sandbox,
)


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    return client


def organization_user(organization_id: str = "org_yiyu") -> dict[str, str]:
    return {
        "id": "user_local_owner",
        "organizationId": organization_id,
        "organizationName": "益语智库",
        "email": "owner@example.test",
        "fullName": "本机用户",
        "primaryRole": "admin",
        "accountStatus": "approved",
        "membershipStatus": "approved",
    }


def offline_access_marker(
    sandbox_id: str,
    *,
    organization_id: str = "org_yiyu",
    cloud_instance_id: str = "cloud-yiyu",
    user_id: str = "user_local_owner",
) -> str:
    return json.dumps(
        {
            "version": 1,
            "sandboxId": sandbox_id,
            "organizationId": organization_id,
            "cloudInstanceId": cloud_instance_id,
            "cloudApiUrl": "https://cloud.example.test",
            "userId": user_id,
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def prepare_organization_workspace(
    client: TestClient,
    *,
    organization_id: str = "org_yiyu",
    session_organization_id: str | None = None,
    access_token: str = "expired-access",
    refresh_token: str = "expired-refresh",
) -> tuple[object, str]:
    db = client.app.state.app_state.db
    workspace = create_sandbox(
        db,
        kind="organization",
        name="益语智库",
        cloud_api_url="https://cloud.example.test",
    )
    db.execute(
        """
        UPDATE sandboxes
           SET organization_id = ?, organization_name = ?,
               cloud_instance_id = ?, identity_state = 'verified'
         WHERE id = ?
        """,
        (organization_id, "益语智库", "cloud-yiyu", workspace.id),
    )
    activate_sandbox(db, workspace.id)
    created = client.post(
        "/api/v1/clients",
        json={
            "name": "本地保留客户",
            "alias": "",
            "domain": "本地恢复测试",
            "type": "公益组织",
            "intro": "云端离线时仍应可见",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert created.status_code == 200, created.text
    user = organization_user(session_organization_id or organization_id)
    serialized_user = json.dumps(user, ensure_ascii=False)
    set_sandbox_setting(db, workspace.id, "cloud_access_token", access_token)
    set_sandbox_setting(db, workspace.id, "cloud_refresh_token", refresh_token)
    set_sandbox_setting(db, workspace.id, "cloud_session_user", serialized_user)
    set_sandbox_setting(db, workspace.id, "cloud_session_user_snapshot", serialized_user)
    activated = client.post(f"/api/v1/workspaces/{workspace.id}/activate")
    assert activated.status_code == 200, activated.text
    return workspace, str(created.json()["id"])


def test_expired_cloud_session_keeps_same_org_local_data_available(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    workspace, local_client_id = prepare_organization_workspace(client)
    db = client.app.state.app_state.db

    def expired_cloud(method: str, url: str, **kwargs):
        del kwargs
        if method == "GET" and url.endswith("/api/v1/auth/me"):
            return httpx.Response(401, json={"detail": "登录状态已过期，请重新登录"})
        if method == "POST" and url.endswith("/api/v1/auth/refresh"):
            return httpx.Response(401, json={"detail": "刷新凭据已失效"})
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr(app_main.httpx, "request", expired_cloud)

    first_auth = client.get("/api/v1/auth/me")
    assert first_auth.status_code == 200, first_auth.text
    assert first_auth.json()["authenticated"] is True
    assert first_auth.json()["degraded"] is True
    assert first_auth.json()["user"]["organizationId"] == "org_yiyu"

    # The rejected credentials stay cleared. Only the same-organization,
    # last-known-good identity snapshot is retained for local-only access.
    assert get_active_sandbox_setting(db, "cloud_access_token", "") == ""
    assert get_active_sandbox_setting(db, "cloud_refresh_token", "") == ""
    assert get_active_sandbox_setting(db, "cloud_session_user", "") == ""
    marker = json.loads(get_active_sandbox_setting(db, "cloud_offline_local_access", ""))
    assert marker["sandboxId"] == workspace.id
    assert marker["organizationId"] == "org_yiyu"
    assert marker["cloudInstanceId"] == "cloud-yiyu"
    assert marker["userId"] == "user_local_owner"
    assert json.loads(get_active_sandbox_setting(db, "cloud_session_user_snapshot", ""))[
        "organizationId"
    ] == "org_yiyu"

    current_workspace = client.get("/api/v1/workspaces/current")
    assert current_workspace.status_code == 200, current_workspace.text
    assert current_workspace.json()["id"] == workspace.id
    assert current_workspace.json()["runtimeStatus"] == "sync_degraded"
    assert current_workspace.json()["requiresLogin"] is True

    second_auth = client.get("/api/v1/auth/me")
    assert second_auth.status_code == 200, second_auth.text
    assert second_auth.json()["authenticated"] is True
    assert second_auth.json()["degraded"] is True

    local_clients = client.get("/api/v1/clients")
    assert local_clients.status_code == 200, local_clients.text
    assert local_client_id in {item["id"] for item in local_clients.json()}
    client.__exit__(None, None, None)


def test_membership_401_is_best_effort_for_local_client_listing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    _workspace, local_client_id = prepare_organization_workspace(
        client,
        refresh_token="",
    )

    def expired_membership(method: str, url: str, **kwargs):
        del kwargs
        assert method == "GET"
        assert url.endswith("/api/v1/me/org-membership")
        return httpx.Response(401, json={"detail": "登录状态已过期，请重新登录"})

    monkeypatch.setattr(app_main.httpx, "request", expired_membership)

    response = client.get("/api/v1/clients")
    assert response.status_code == 200, response.text
    assert local_client_id in {item["id"] for item in response.json()}
    client.__exit__(None, None, None)


def test_offline_snapshot_must_match_active_organization(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(
        client,
        session_organization_id="org_other",
        access_token="",
        refresh_token="",
    )

    auth = client.get("/api/v1/auth/me")
    assert auth.status_code == 200, auth.text
    assert auth.json()["authenticated"] is False

    current_workspace = client.get("/api/v1/workspaces/current")
    assert current_workspace.status_code == 200, current_workspace.text
    assert current_workspace.json()["id"] == workspace.id
    assert current_workspace.json()["runtimeStatus"] != "sync_degraded"
    client.__exit__(None, None, None)


def test_snapshot_without_offline_access_marker_does_not_authenticate(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(
        client,
        access_token="",
        refresh_token="",
    )

    auth = client.get("/api/v1/auth/me")
    assert auth.status_code == 200, auth.text
    assert auth.json()["authenticated"] is False
    current_workspace = client.get("/api/v1/workspaces/current")
    assert current_workspace.status_code == 200, current_workspace.text
    assert current_workspace.json()["id"] == workspace.id
    assert current_workspace.json()["runtimeStatus"] == "needs_login"
    client.__exit__(None, None, None)


def test_matching_offline_access_marker_restores_local_only_session(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    workspace, local_client_id = prepare_organization_workspace(
        client,
        access_token="",
        refresh_token="",
    )
    db = client.app.state.app_state.db
    set_sandbox_setting(
        db,
        workspace.id,
        "cloud_offline_local_access",
        offline_access_marker(workspace.id),
    )

    auth = client.get("/api/v1/auth/me")
    assert auth.status_code == 200, auth.text
    assert auth.json()["authenticated"] is True
    assert auth.json()["degraded"] is True
    assert client.get("/api/v1/workspaces/current").json()["runtimeStatus"] == "sync_degraded"
    clients = client.get("/api/v1/clients")
    assert clients.status_code == 200, clients.text
    assert local_client_id in {item["id"] for item in clients.json()}
    client.__exit__(None, None, None)


def test_offline_access_marker_is_bound_to_cloud_instance(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(
        client,
        access_token="",
        refresh_token="",
    )
    db = client.app.state.app_state.db
    set_sandbox_setting(
        db,
        workspace.id,
        "cloud_offline_local_access",
        offline_access_marker(workspace.id, cloud_instance_id="another-cloud"),
    )

    auth = client.get("/api/v1/auth/me")
    assert auth.status_code == 200, auth.text
    assert auth.json()["authenticated"] is False
    assert client.get("/api/v1/workspaces/current").json()["runtimeStatus"] == "needs_login"
    client.__exit__(None, None, None)


def test_explicit_logout_revokes_offline_snapshot_access(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(client)
    db = client.app.state.app_state.db
    set_sandbox_setting(
        db,
        workspace.id,
        "cloud_offline_local_access",
        offline_access_marker(workspace.id),
    )

    monkeypatch.setattr(
        app_main.httpx,
        "request",
        lambda method, url, **kwargs: httpx.Response(200, json={}),
    )
    logout = client.post("/api/v1/auth/logout")
    assert logout.status_code == 200, logout.text
    assert get_active_sandbox_setting(db, "cloud_offline_local_access", "") == ""

    auth = client.get("/api/v1/auth/me")
    assert auth.status_code == 200, auth.text
    assert auth.json()["authenticated"] is False
    assert client.get("/api/v1/workspaces/current").json()["runtimeStatus"] == "needs_login"
    client.__exit__(None, None, None)


def test_explicit_logout_also_revokes_an_already_offline_session(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(
        client,
        access_token="",
        refresh_token="",
    )
    db = client.app.state.app_state.db
    set_sandbox_setting(
        db,
        workspace.id,
        "cloud_offline_local_access",
        offline_access_marker(workspace.id),
    )
    assert client.get("/api/v1/auth/me").json()["authenticated"] is True

    logout = client.post("/api/v1/auth/logout")
    assert logout.status_code == 200, logout.text
    assert get_active_sandbox_setting(db, "cloud_offline_local_access", "") == ""
    assert client.get("/api/v1/auth/me").json()["authenticated"] is False
    client.__exit__(None, None, None)


def test_explicit_logout_blocks_destructive_admin_api_and_preserves_record(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    prepare_organization_workspace(client)
    db = client.app.state.app_state.db
    created = client.post(
        "/api/v1/event-lines",
        json={"name": "退出后不可删除的事件线"},
    )
    assert created.status_code == 200, created.text
    event_line_id = str(created.json()["id"])

    monkeypatch.setattr(
        app_main.httpx,
        "request",
        lambda method, url, **kwargs: httpx.Response(200, json={}),
    )
    logout = client.post("/api/v1/auth/logout")
    assert logout.status_code == 200, logout.text

    original_fetchone = db.fetchone
    event_line_lookup_attempted = False

    def observe_event_line_lookup(sql: str, params=()):
        nonlocal event_line_lookup_attempted
        if "FROM event_lines" in sql:
            event_line_lookup_attempted = True
        return original_fetchone(sql, params)

    monkeypatch.setattr(db, "fetchone", observe_event_line_lookup)
    deleted = client.delete(f"/api/v1/event-lines/{event_line_id}")
    assert deleted.status_code == 403, deleted.text
    assert event_line_lookup_attempted is False
    assert original_fetchone("SELECT id FROM event_lines WHERE id = ?", (event_line_id,)) is not None
    client.__exit__(None, None, None)


def test_refresh_forbidden_persistently_revokes_offline_snapshot_access(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(client)
    db = client.app.state.app_state.db
    set_sandbox_setting(
        db,
        workspace.id,
        "cloud_offline_local_access",
        offline_access_marker(workspace.id),
    )

    def forbidden_cloud(method: str, url: str, **kwargs):
        del kwargs
        if method == "GET" and url.endswith("/api/v1/auth/me"):
            return httpx.Response(401, json={"detail": "access expired"})
        if method == "POST" and url.endswith("/api/v1/auth/refresh"):
            return httpx.Response(403, json={"detail": "membership revoked"})
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr(app_main.httpx, "request", forbidden_cloud)

    first_auth = client.get("/api/v1/auth/me")
    assert first_auth.status_code == 200, first_auth.text
    assert first_auth.json()["authenticated"] is False
    assert get_active_sandbox_setting(db, "cloud_offline_local_access", "") == ""
    second_auth = client.get("/api/v1/auth/me")
    assert second_auth.status_code == 200, second_auth.text
    assert second_auth.json()["authenticated"] is False
    client.__exit__(None, None, None)


def test_membership_forbidden_still_blocks_local_client_listing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(client, refresh_token="")
    db = client.app.state.app_state.db
    set_sandbox_setting(
        db,
        workspace.id,
        "cloud_offline_local_access",
        offline_access_marker(workspace.id),
    )

    def forbidden_membership(method: str, url: str, **kwargs):
        del kwargs
        assert method == "GET"
        assert url.endswith("/api/v1/me/org-membership")
        return httpx.Response(403, json={"detail": "组织成员资格已撤销"})

    monkeypatch.setattr(app_main.httpx, "request", forbidden_membership)

    response = client.get("/api/v1/clients")
    assert response.status_code == 403, response.text
    assert get_active_sandbox_setting(db, "cloud_offline_local_access", "") == ""
    assert client.get("/api/v1/auth/me").json()["authenticated"] is False
    client.__exit__(None, None, None)


@pytest.mark.parametrize("terminal_status", [403, 409])
def test_terminal_membership_failure_revokes_destructive_admin_access(
    tmp_path: Path,
    monkeypatch,
    terminal_status: int,
) -> None:
    client = make_client(tmp_path)
    prepare_organization_workspace(client)
    db = client.app.state.app_state.db
    created = client.post(
        "/api/v1/event-lines",
        json={"name": f"成员状态 {terminal_status} 后不可删除"},
    )
    assert created.status_code == 200, created.text
    event_line_id = str(created.json()["id"])

    def terminal_membership(method: str, url: str, **kwargs):
        del kwargs
        assert method == "GET"
        assert url.endswith("/api/v1/me/org-membership")
        if terminal_status == 403:
            return httpx.Response(403, json={"detail": "组织成员资格已撤销"})
        return httpx.Response(
            200,
            json={
                "organizationId": "org_other",
                "organizationName": "其他组织",
                "membershipStatus": "approved",
                "accountStatus": "approved",
                "hasOrganization": True,
            },
        )

    monkeypatch.setattr(app_main.httpx, "request", terminal_membership)
    membership_check = client.get("/api/v1/clients")
    assert membership_check.status_code == terminal_status, membership_check.text
    assert get_active_sandbox_setting(db, "cloud_access_token", "") == ""
    assert get_active_sandbox_setting(db, "cloud_refresh_token", "") == ""
    assert get_active_sandbox_setting(db, "cloud_offline_local_access", "") == ""

    original_fetchone = db.fetchone
    event_line_lookup_attempted = False

    def observe_event_line_lookup(sql: str, params=()):
        nonlocal event_line_lookup_attempted
        if "FROM event_lines" in sql:
            event_line_lookup_attempted = True
        return original_fetchone(sql, params)

    monkeypatch.setattr(db, "fetchone", observe_event_line_lookup)
    deleted = client.delete(f"/api/v1/event-lines/{event_line_id}")
    assert deleted.status_code == 403, deleted.text
    assert event_line_lookup_attempted is False
    assert original_fetchone("SELECT id FROM event_lines WHERE id = ?", (event_line_id,)) is not None
    client.__exit__(None, None, None)


def test_live_auth_organization_mismatch_cannot_fall_back_to_old_snapshot(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(client, refresh_token="")
    db = client.app.state.app_state.db
    set_sandbox_setting(
        db,
        workspace.id,
        "cloud_offline_local_access",
        offline_access_marker(workspace.id),
    )
    monkeypatch.setattr(
        app_main.httpx,
        "request",
        lambda method, url, **kwargs: httpx.Response(200, json=organization_user("org_other")),
    )

    first_auth = client.get("/api/v1/auth/me")
    assert first_auth.status_code == 409, first_auth.text
    assert get_active_sandbox_setting(db, "cloud_offline_local_access", "") == ""
    second_auth = client.get("/api/v1/auth/me")
    assert second_auth.status_code == 200, second_auth.text
    assert second_auth.json()["authenticated"] is False
    client.__exit__(None, None, None)


def test_workspace_switch_during_snapshot_read_does_not_return_previous_identity(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    workspace_a, _client_a = prepare_organization_workspace(
        client,
        organization_id="org_a",
        access_token="",
        refresh_token="",
    )
    db = client.app.state.app_state.db
    db.execute(
        "UPDATE sandboxes SET cloud_instance_id = ? WHERE id = ?",
        ("cloud-a", workspace_a.id),
    )
    set_sandbox_setting(
        db,
        workspace_a.id,
        "cloud_session_user_snapshot",
        json.dumps(organization_user("org_a"), ensure_ascii=False),
    )
    set_sandbox_setting(
        db,
        workspace_a.id,
        "cloud_offline_local_access",
        offline_access_marker(
            workspace_a.id,
            organization_id="org_a",
            cloud_instance_id="cloud-a",
        ),
    )

    workspace_b = create_sandbox(
        db,
        kind="organization",
        name="另一个工作空间",
        cloud_api_url="https://cloud-b.example.test",
    )
    db.execute(
        """
        UPDATE sandboxes
           SET organization_id = 'org_b', organization_name = '另一个组织',
               cloud_instance_id = 'cloud-b', identity_state = 'verified'
         WHERE id = ?
        """,
        (workspace_b.id,),
    )
    activate_sandbox(db, workspace_a.id)

    real_get_sandbox_setting = app_main.get_sandbox_setting
    switched = False

    def switch_after_snapshot_read(db_arg, sandbox_id, key, default=""):
        nonlocal switched
        value = real_get_sandbox_setting(db_arg, sandbox_id, key, default)
        if sandbox_id == workspace_a.id and key == "cloud_session_user_snapshot" and not switched:
            switched = True
            activate_sandbox(db_arg, workspace_b.id)
        return value

    monkeypatch.setattr(app_main, "get_sandbox_setting", switch_after_snapshot_read)
    auth = client.get("/api/v1/auth/me")
    assert switched is True
    assert auth.status_code == 200, auth.text
    assert auth.json()["authenticated"] is False
    assert auth.json().get("user") is None
    client.__exit__(None, None, None)


def test_cloud_url_change_during_auth_does_not_restore_or_disclose_old_token(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(client)
    db = client.app.state.app_state.db
    old_cloud_url = "https://cloud.example.test"
    new_cloud_url = "https://new-cloud.example.test"
    old_access_token = get_active_sandbox_setting(db, "cloud_access_token", "")
    calls: list[tuple[str, str, str]] = []

    def cloud_changes_while_auth_is_in_flight(method: str, url: str, **kwargs):
        authorization = str((kwargs.get("headers") or {}).get("Authorization") or "")
        calls.append((method, url, authorization))
        if method == "GET" and url == f"{old_cloud_url}/api/v1/auth/me":
            # The old cloud response arrives after this same sandbox has been
            # rebound to another cloud. The late response must not write its
            # credentials back into the newly configured workspace.
            update_sandbox(db, workspace.id, cloud_api_url=new_cloud_url)
            return httpx.Response(200, json=organization_user())
        if url.startswith(new_cloud_url):
            return httpx.Response(502, json={"detail": "new cloud unavailable"})
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr(app_main.httpx, "request", cloud_changes_while_auth_is_in_flight)

    response = client.get("/api/v1/auth/me")
    assert response.status_code in {200, 409}, response.text
    assert get_active_sandbox_setting(db, "cloud_access_token", "") == ""
    assert get_active_sandbox_setting(db, "cloud_refresh_token", "") == ""
    assert all(
        not (url.startswith(new_cloud_url) and authorization)
        for _method, url, authorization in calls
    ), calls
    if response.status_code == 200:
        assert response.json()["authenticated"] is False
    assert old_access_token
    client.__exit__(None, None, None)


def test_stale_old_cloud_request_does_not_adopt_or_clear_new_cloud_session(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(client)
    db = client.app.state.app_state.db
    old_cloud_url = "https://cloud.example.test"
    new_cloud_url = "https://new-cloud.example.test"
    new_access_token = "new-cloud-access"
    new_refresh_token = "new-cloud-refresh"
    calls: list[tuple[str, str, str]] = []
    switched = False

    def old_request_finishes_after_new_cloud_login(method: str, url: str, **kwargs):
        nonlocal switched
        authorization = str((kwargs.get("headers") or {}).get("Authorization") or "")
        calls.append((method, url, authorization))
        if method == "GET" and url == f"{old_cloud_url}/api/v1/auth/me" and not switched:
            switched = True
            # While cloud A's request is in flight, the same sandbox is rebound
            # and successfully logged in to cloud B with a new identity tuple.
            update_sandbox(db, workspace.id, cloud_api_url=new_cloud_url)
            db.execute(
                """
                UPDATE sandboxes
                   SET cloud_instance_id = 'cloud-b', identity_state = 'verified'
                 WHERE id = ?
                """,
                (workspace.id,),
            )
            serialized_user = json.dumps(organization_user(), ensure_ascii=False)
            set_sandbox_setting(db, workspace.id, "cloud_access_token", new_access_token)
            set_sandbox_setting(db, workspace.id, "cloud_refresh_token", new_refresh_token)
            set_sandbox_setting(db, workspace.id, "cloud_session_user", serialized_user)
            set_sandbox_setting(db, workspace.id, "cloud_session_user_snapshot", serialized_user)
            return httpx.Response(401, json={"detail": "old cloud token expired"})
        if url.startswith(old_cloud_url):
            return httpx.Response(401, json={"detail": "old cloud rejects request"})
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr(app_main.httpx, "request", old_request_finishes_after_new_cloud_login)

    response = client.get("/api/v1/auth/me")
    assert response.status_code in {200, 409}, response.text
    assert switched is True
    leaked_new_token_to_old_cloud = any(
        url.startswith(old_cloud_url) and authorization == f"Bearer {new_access_token}"
        for _method, url, authorization in calls
    )
    persisted_tokens = (
        get_active_sandbox_setting(db, "cloud_access_token", ""),
        get_active_sandbox_setting(db, "cloud_refresh_token", ""),
    )
    assert (
        leaked_new_token_to_old_cloud is False
        and persisted_tokens == (new_access_token, new_refresh_token)
    ), {"calls": calls, "persisted_tokens": persisted_tokens}
    client.__exit__(None, None, None)


def test_settings_cloud_url_change_resets_cloud_identity_tuple(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    workspace, _local_client_id = prepare_organization_workspace(client)
    db = client.app.state.app_state.db

    response = client.post(
        "/api/v1/settings",
        json={"cloudApiUrl": "https://new-cloud.example.test"},
    )
    assert response.status_code == 200, response.text
    row = db.fetchone(
        "SELECT cloud_instance_id, identity_state FROM sandboxes WHERE id = ?",
        (workspace.id,),
    )
    assert row is not None
    assert str(row["cloud_instance_id"] or "") == ""
    assert str(row["identity_state"] or "") == "unverified"
    assert get_active_sandbox_setting(db, "cloud_access_token", "") == ""
    assert get_active_sandbox_setting(db, "cloud_refresh_token", "") == ""
    assert get_active_sandbox_setting(db, "cloud_offline_local_access", "") == ""
    client.__exit__(None, None, None)


@pytest.mark.parametrize("status_code", [401, 502, 503, 504])
def test_membership_auth_expiry_or_temporary_outage_keeps_local_clients_visible(
    tmp_path: Path,
    monkeypatch,
    status_code: int,
) -> None:
    client = make_client(tmp_path)
    _workspace, local_client_id = prepare_organization_workspace(
        client,
        refresh_token="",
    )

    monkeypatch.setattr(
        app_main.httpx,
        "request",
        lambda method, url, **kwargs: httpx.Response(status_code, json={"detail": "unavailable"}),
    )
    response = client.get("/api/v1/clients")
    assert response.status_code == 200, response.text
    assert local_client_id in {item["id"] for item in response.json()}
    client.__exit__(None, None, None)


@pytest.mark.parametrize("status_code", [404, 500])
def test_unexpected_membership_error_does_not_get_hidden(
    tmp_path: Path,
    monkeypatch,
    status_code: int,
) -> None:
    client = make_client(tmp_path)
    prepare_organization_workspace(client, refresh_token="")
    monkeypatch.setattr(
        app_main.httpx,
        "request",
        lambda method, url, **kwargs: httpx.Response(status_code, json={"detail": "unexpected"}),
    )

    response = client.get("/api/v1/clients")
    assert response.status_code == status_code, response.text
    client.__exit__(None, None, None)


@pytest.mark.parametrize(
    "membership_payload",
    [
        {"organizationId": "org_yiyu", "membershipStatus": "pending"},
        {"organizationId": "org_yiyu", "accountStatus": "disabled"},
        {"organizationId": "org_yiyu", "hasOrganization": False},
    ],
)
def test_explicitly_unapproved_membership_payload_blocks_local_clients(
    tmp_path: Path,
    monkeypatch,
    membership_payload: dict[str, object],
) -> None:
    client = make_client(tmp_path)
    prepare_organization_workspace(client, refresh_token="")
    monkeypatch.setattr(
        app_main.httpx,
        "request",
        lambda method, url, **kwargs: httpx.Response(200, json=membership_payload),
    )

    response = client.get("/api/v1/clients")
    assert response.status_code == 403, response.text
    client.__exit__(None, None, None)
