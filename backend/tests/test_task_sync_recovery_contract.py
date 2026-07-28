from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.main import create_app, now_iso  # noqa: E402
from app.services.sandbox_registry import (  # noqa: E402
    ensure_organization_sandbox_for_session,
    set_active_sandbox_setting,
)


BASE_URL = "https://task-sync.example.test"
ORG_ID = "org-task-sync-recovery"
OPERATOR_ID = "user-task-sync-recovery"


def _make_client(data_dir: Path) -> TestClient:
    previous = os.environ.get("YIYU_DISABLE_STARTUP_WORKERS")
    os.environ["YIYU_DISABLE_STARTUP_WORKERS"] = "1"
    client = TestClient(create_app(data_dir))
    try:
        client.__enter__()
    finally:
        if previous is None:
            os.environ.pop("YIYU_DISABLE_STARTUP_WORKERS", None)
        else:
            os.environ["YIYU_DISABLE_STARTUP_WORKERS"] = previous
    return client


def _seed_workspace(client: TestClient) -> tuple[object, str]:
    state = client.app.state.app_state
    workspace = ensure_organization_sandbox_for_session(
        state.db,
        organization_id=ORG_ID,
        organization_name="任务同步恢复组织",
        cloud_api_url=BASE_URL,
        cloud_instance_id="cloud-task-sync-recovery",
    )
    session = {
        "id": OPERATOR_ID,
        "organizationId": ORG_ID,
        "organizationName": "任务同步恢复组织",
        "email": "sync@example.test",
        "fullName": "同步测试员",
        "primaryRole": "admin",
        "accountStatus": "approved",
        "membershipStatus": "approved",
    }
    set_active_sandbox_setting(state.db, "cloud_access_token", "access-token")
    set_active_sandbox_setting(state.db, "cloud_refresh_token", "refresh-token")
    set_active_sandbox_setting(state.db, "cloud_session_user", json.dumps(session, ensure_ascii=False))
    set_active_sandbox_setting(state.db, "cloud_session_user_snapshot", json.dumps(session, ensure_ascii=False))
    state.db.execute(
        """
        INSERT INTO task_lists(id, sandbox_id, organization_id, name, color, is_default, scope)
        VALUES('list-sync', ?, ?, '收集箱', '#5B7BFE', 1, 'org')
        """,
        (workspace.id, ORG_ID),
    )
    return state, workspace.id


def _seed_pending_task(
    state: object,
    sandbox_id: str,
    *,
    task_id: str,
    action: str,
    payload: object,
    cloud_id: str | None = None,
    organization_id: str = ORG_ID,
    mutation_seq: int = 1,
) -> None:
    timestamp = now_iso()
    raw_payload = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    state.db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority,
            list_id, owner_id, owner_name, progress_status, ddl, duration_minutes,
            source_type, tags_json, tag_ids_json, created_at, updated_at, sync_status,
            cloud_id, cloud_payload_json, pending_sync_action, local_mutation_seq
        ) VALUES(
            ?, ?, ?, '同步恢复任务', '', 'todo', 'normal', 'list-sync', ?, '同步测试员',
            'todo', '待确认', 60, 'manual', '[]', '[]', ?, ?, 'pending', ?, ?, ?, ?
        )
        """,
        (
            task_id,
            sandbox_id,
            organization_id,
            OPERATOR_ID,
            timestamp,
            timestamp,
            cloud_id,
            raw_payload,
            action,
            mutation_seq,
        ),
    )


def _seed_local_client(
    state: object,
    sandbox_id: str,
    *,
    client_id: str,
) -> None:
    timestamp = now_iso()
    state.db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, color,
            created_at, updated_at, sync_status, cloud_id, pending_sync_action
        ) VALUES(
            ?, ?, '本地项目', '', '项目', '项目', '', '待导入资料', '#5B7BFE',
            ?, ?, 'pending', NULL, 'create'
        )
        """,
        (client_id, sandbox_id, timestamp, timestamp),
    )


def _directory_response() -> httpx.Response:
    return httpx.Response(
        200,
        json=[
            {
                "id": OPERATOR_ID,
                "accountStatus": "approved",
                "membershipStatus": "approved",
                "active": True,
                "disabled": False,
                "revoked": False,
            }
        ],
    )


def _task_response(task_id: str, *, progress: str = "todo") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": task_id,
            "organizationId": ORG_ID,
            "title": "同步恢复任务",
            "progressStatus": progress,
            "createdAt": "2026-07-22T00:00:00",
            "updatedAt": "2026-07-22T00:00:01",
        },
    )


def test_pending_task_syncs_local_client_before_cloud_task(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    task_id = "task-with-local-client"
    client_id = "client-local-first"
    _seed_local_client(state, sandbox_id, client_id=client_id)
    _seed_pending_task(
        state,
        sandbox_id,
        task_id=task_id,
        action="create",
        payload={
            "id": task_id,
            "title": "同步恢复任务",
            "listId": "list-sync",
            "ownerId": OPERATOR_ID,
            "clientId": client_id,
        },
    )
    writes: list[tuple[str, str, dict[str, object]]] = []

    def fake_request(method: str, url: str, **kwargs):
        if url.endswith("/api/v1/employees/directory"):
            return _directory_response()
        body = kwargs.get("json") or {}
        writes.append((method, url, body))
        if url.endswith("/api/v1/clients"):
            return httpx.Response(200, json={"id": client_id})
        return _task_response(task_id)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 1
    assert [(method, url) for method, url, _body in writes] == [
        ("POST", f"{BASE_URL}/api/v1/clients"),
        ("POST", f"{BASE_URL}/api/v1/tasks"),
    ]
    assert writes[1][2]["clientId"] == client_id
    client_row = state.db.fetchone(
        "SELECT sync_status, cloud_id, pending_sync_action FROM clients WHERE id = ?",
        (client_id,),
    )
    task_row = state.db.fetchone(
        "SELECT sync_status, cloud_id, pending_sync_action FROM tasks WHERE id = ?",
        (task_id,),
    )
    assert dict(client_row) == {
        "sync_status": "synced",
        "cloud_id": client_id,
        "pending_sync_action": "",
    }
    assert dict(task_row) == {
        "sync_status": "synced",
        "cloud_id": task_id,
        "pending_sync_action": "",
    }
    client.__exit__(None, None, None)


def test_pending_task_waits_when_local_client_cloud_create_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    task_id = "task-waits-for-client"
    client_id = "client-cloud-unavailable"
    _seed_local_client(state, sandbox_id, client_id=client_id)
    _seed_pending_task(
        state,
        sandbox_id,
        task_id=task_id,
        action="create",
        payload={
            "id": task_id,
            "title": "同步恢复任务",
            "listId": "list-sync",
            "ownerId": OPERATOR_ID,
            "clientId": client_id,
        },
    )
    task_writes: list[str] = []

    def fake_request(method: str, url: str, **_kwargs):
        if url.endswith("/api/v1/employees/directory"):
            return _directory_response()
        if url.endswith("/api/v1/clients"):
            return httpx.Response(503, json={"detail": "client service unavailable"})
        task_writes.append(f"{method} {url}")
        return _task_response(task_id)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    task_row = state.db.fetchone(
        "SELECT sync_status, cloud_id, pending_sync_action, last_sync_error FROM tasks WHERE id = ?",
        (task_id,),
    )
    assert task_row["sync_status"] == "pending"
    assert task_row["cloud_id"] is None
    assert task_row["pending_sync_action"] == "create"
    assert str(task_row["last_sync_error"]).startswith("等待项目先同步到组织云")
    assert task_writes == []
    client.__exit__(None, None, None)


def test_recovery_includes_pending_update_without_opening_task_page(tmp_path: Path, monkeypatch) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    _seed_pending_task(
        state,
        sandbox_id,
        task_id="task-update-recovery",
        action="update",
        cloud_id="cloud-task-update-recovery",
        payload={"title": "同步恢复任务", "ownerId": OPERATOR_ID},
    )
    calls: list[tuple[str, str]] = []

    def fake_request(method: str, url: str, **_kwargs):
        calls.append((method, url))
        if url.endswith("/api/v1/employees/directory"):
            return _directory_response()
        return _task_response("cloud-task-update-recovery")

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 1
    row = state.db.fetchone("SELECT sync_status FROM tasks WHERE id='task-update-recovery'")
    assert row["sync_status"] == "synced"
    assert ("PATCH", f"{BASE_URL}/api/v1/tasks/cloud-task-update-recovery") in calls
    client.__exit__(None, None, None)


def test_invalid_payload_is_explicitly_blocked_and_never_sent(tmp_path: Path, monkeypatch) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    _seed_pending_task(
        state,
        sandbox_id,
        task_id="task-invalid-payload",
        action="create",
        payload="not-json",
    )

    def fake_request(method: str, url: str, **_kwargs):
        assert method == "GET" and url.endswith("/api/v1/employees/directory")
        return _directory_response()

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    row = state.db.fetchone(
        "SELECT sync_status, last_sync_error FROM tasks WHERE id='task-invalid-payload'"
    )
    assert row["sync_status"] == "error"
    assert str(row["last_sync_error"]).startswith("TASK_SYNC_PAYLOAD_BLOCKED:")
    client.__exit__(None, None, None)


def test_directory_unavailable_keeps_task_pending_and_sends_no_task_write(tmp_path: Path, monkeypatch) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    _seed_pending_task(
        state,
        sandbox_id,
        task_id="task-directory-unavailable",
        action="create",
        payload={
            "id": "task-directory-unavailable",
            "title": "同步恢复任务",
            "listId": "list-sync",
            "ownerId": OPERATOR_ID,
        },
    )
    calls: list[str] = []

    def fake_request(_method: str, url: str, **_kwargs):
        calls.append(url)
        raise httpx.ConnectError("directory offline")

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    row = state.db.fetchone(
        "SELECT sync_status, last_sync_error FROM tasks WHERE id='task-directory-unavailable'"
    )
    assert row["sync_status"] == "pending"
    assert str(row["last_sync_error"]).startswith("TASK_SYNC_PERSONNEL_DIRECTORY_UNAVAILABLE:")
    assert all(url.endswith("/api/v1/employees/directory") for url in calls)
    client.__exit__(None, None, None)


def test_non_list_directory_payload_fails_closed_and_sends_no_task_write(tmp_path: Path, monkeypatch) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    task_id = "task-directory-not-list"
    _seed_pending_task(
        state,
        sandbox_id,
        task_id=task_id,
        action="create",
        payload={"id": task_id, "title": "同步恢复任务", "listId": "list-sync", "ownerId": OPERATOR_ID},
    )
    writes: list[str] = []

    def fake_request(method: str, url: str, **_kwargs):
        if url.endswith("/api/v1/employees/directory"):
            return httpx.Response(200, json={"employees": [{"id": OPERATOR_ID}]})
        writes.append(method)
        return _task_response(task_id)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    row = state.db.fetchone("SELECT sync_status, last_sync_error FROM tasks WHERE id=?", (task_id,))
    assert row["sync_status"] == "pending"
    assert str(row["last_sync_error"]).startswith("TASK_SYNC_PERSONNEL_DIRECTORY_UNAVAILABLE:")
    assert writes == []
    client.__exit__(None, None, None)


@pytest.mark.parametrize(
    "member",
    [
        {"id": OPERATOR_ID, "accountStatus": "approved"},
        {"id": OPERATOR_ID, "accountStatus": "mystery", "membershipStatus": "approved"},
        {
            "id": OPERATOR_ID,
            "accountStatus": "approved",
            "membershipStatus": "approved",
            "disabled": True,
        },
        {
            "id": OPERATOR_ID,
            "accountStatus": "disabled",
            "membershipStatus": "approved",
            "active": True,
        },
    ],
    ids=("missing-membership", "unknown-status", "active-but-disabled", "disabled-but-active"),
)
def test_unknown_or_conflicting_directory_member_status_fails_closed(
    tmp_path: Path,
    monkeypatch,
    member: dict[str, object],
) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    task_id = "task-directory-invalid-member"
    _seed_pending_task(
        state,
        sandbox_id,
        task_id=task_id,
        action="create",
        payload={"id": task_id, "title": "同步恢复任务", "listId": "list-sync", "ownerId": OPERATOR_ID},
    )
    writes: list[str] = []

    def fake_request(method: str, url: str, **_kwargs):
        if url.endswith("/api/v1/employees/directory"):
            return httpx.Response(200, json=[member])
        writes.append(method)
        return _task_response(task_id)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    row = state.db.fetchone("SELECT sync_status, last_sync_error FROM tasks WHERE id=?", (task_id,))
    assert row["sync_status"] == "pending"
    assert str(row["last_sync_error"]).startswith("TASK_SYNC_PERSONNEL_DIRECTORY_UNAVAILABLE:")
    assert writes == []
    client.__exit__(None, None, None)


def test_duplicate_directory_stable_id_fails_closed_even_when_one_row_is_active(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    task_id = "task-directory-duplicate-id"
    _seed_pending_task(
        state,
        sandbox_id,
        task_id=task_id,
        action="create",
        payload={"id": task_id, "title": "同步恢复任务", "listId": "list-sync", "ownerId": OPERATOR_ID},
    )
    writes: list[str] = []

    def fake_request(method: str, url: str, **_kwargs):
        if url.endswith("/api/v1/employees/directory"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": OPERATOR_ID,
                        "accountStatus": "approved",
                        "membershipStatus": "approved",
                        "active": True,
                    },
                    {
                        "id": OPERATOR_ID,
                        "accountStatus": "disabled",
                        "membershipStatus": "revoked",
                        "revoked": True,
                    },
                ],
            )
        writes.append(method)
        return _task_response(task_id)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    row = state.db.fetchone("SELECT sync_status, last_sync_error FROM tasks WHERE id=?", (task_id,))
    assert row["sync_status"] == "pending"
    assert str(row["last_sync_error"]).startswith("TASK_SYNC_PERSONNEL_DIRECTORY_UNAVAILABLE:")
    assert "duplicate stable id" in str(row["last_sync_error"])
    assert writes == []
    client.__exit__(None, None, None)


def test_boolean_alias_with_equal_integer_value_fails_closed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    task_id = "task-directory-bool-int-alias"
    _seed_pending_task(
        state,
        sandbox_id,
        task_id=task_id,
        action="create",
        payload={"id": task_id, "title": "同步恢复任务", "listId": "list-sync", "ownerId": OPERATOR_ID},
    )
    writes: list[str] = []

    def fake_request(method: str, url: str, **_kwargs):
        if url.endswith("/api/v1/employees/directory"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": OPERATOR_ID,
                        "accountStatus": "approved",
                        "membershipStatus": "approved",
                        "active": True,
                        "isActive": 1,
                    }
                ],
            )
        writes.append(method)
        return _task_response(task_id)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    row = state.db.fetchone("SELECT sync_status, last_sync_error FROM tasks WHERE id=?", (task_id,))
    assert row["sync_status"] == "pending"
    assert str(row["last_sync_error"]).startswith("TASK_SYNC_PERSONNEL_DIRECTORY_UNAVAILABLE:")
    assert "conflicting active" in str(row["last_sync_error"])
    assert writes == []
    client.__exit__(None, None, None)


@pytest.mark.parametrize(
    "member",
    [
        {"id": OPERATOR_ID, "accountStatus": "disabled", "membershipStatus": "approved"},
        {"id": OPERATOR_ID, "accountStatus": "approved", "membershipStatus": "revoked"},
    ],
    ids=("account-disabled", "membership-revoked"),
)
def test_explicitly_inactive_directory_member_cannot_authorize_task_write(
    tmp_path: Path,
    monkeypatch,
    member: dict[str, object],
) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    task_id = "task-directory-inactive-member"
    _seed_pending_task(
        state,
        sandbox_id,
        task_id=task_id,
        action="create",
        payload={"id": task_id, "title": "同步恢复任务", "listId": "list-sync", "ownerId": OPERATOR_ID},
    )
    writes: list[str] = []

    def fake_request(method: str, url: str, **_kwargs):
        if url.endswith("/api/v1/employees/directory"):
            return httpx.Response(200, json=[member])
        writes.append(method)
        return _task_response(task_id)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    row = state.db.fetchone("SELECT sync_status, last_sync_error FROM tasks WHERE id=?", (task_id,))
    assert row["sync_status"] == "error"
    assert str(row["last_sync_error"]).startswith("TASK_SYNC_PERSONNEL_BLOCKED:")
    assert writes == []
    client.__exit__(None, None, None)


def test_create_progress_partial_failure_persists_only_compensation_step(tmp_path: Path, monkeypatch) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    task_id = "task-create-progress"
    _seed_pending_task(
        state,
        sandbox_id,
        task_id=task_id,
        action="create",
        payload={
            "id": task_id,
            "title": "同步恢复任务",
            "listId": "list-sync",
            "ownerId": OPERATOR_ID,
            "progressStatus": "done",
        },
    )

    def fake_request(method: str, url: str, **_kwargs):
        if url.endswith("/api/v1/employees/directory"):
            return _directory_response()
        if method == "POST":
            return _task_response(task_id)
        return httpx.Response(503, json={"detail": "progress unavailable"})

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    row = state.db.fetchone(
        """SELECT sync_status, cloud_id, pending_sync_action, cloud_payload_json, last_sync_error
             FROM tasks WHERE id=?""",
        (task_id,),
    )
    assert row["sync_status"] == "pending"
    assert row["cloud_id"] == task_id
    assert row["pending_sync_action"] == "update"
    assert json.loads(row["cloud_payload_json"]) == {"progressStatus": "done"}
    assert str(row["last_sync_error"]).startswith("TASK_SYNC_PROGRESS_PENDING:")
    client.__exit__(None, None, None)


def test_stale_create_ack_cannot_clear_newer_mutation(tmp_path: Path, monkeypatch) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    task_id = "task-stale-create"
    _seed_pending_task(
        state,
        sandbox_id,
        task_id=task_id,
        action="create",
        payload={"id": task_id, "title": "旧标题", "listId": "list-sync", "ownerId": OPERATOR_ID},
    )

    def fake_request(method: str, url: str, **_kwargs):
        if url.endswith("/api/v1/employees/directory"):
            return _directory_response()
        assert method == "POST"
        state.db.execute(
            """
            UPDATE tasks
               SET local_mutation_seq = 2,
                   cloud_payload_json = ?,
                   pending_sync_action = 'create',
                   sync_status = 'pending'
             WHERE id = ?
            """,
            (json.dumps({"id": task_id, "title": "新标题", "listId": "list-sync"}), task_id),
        )
        return _task_response(task_id)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    row = state.db.fetchone(
        "SELECT sync_status, local_mutation_seq, cloud_payload_json FROM tasks WHERE id=?",
        (task_id,),
    )
    assert row["sync_status"] == "pending"
    assert int(row["local_mutation_seq"]) == 2
    assert json.loads(row["cloud_payload_json"])["title"] == "新标题"
    client.__exit__(None, None, None)


def test_same_sandbox_wrong_organization_is_not_recovered(tmp_path: Path, monkeypatch) -> None:
    client = _make_client(tmp_path / "data")
    state, sandbox_id = _seed_workspace(client)
    task_id = "task-wrong-org"
    _seed_pending_task(
        state,
        sandbox_id,
        task_id=task_id,
        action="create",
        organization_id="org-other",
        payload={"id": task_id, "title": "错误组织", "listId": "list-sync"},
    )
    writes: list[str] = []

    def fake_request(method: str, url: str, **_kwargs):
        if url.endswith("/api/v1/employees/directory"):
            return _directory_response()
        writes.append(method)
        return _task_response(task_id)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    assert state.task_sync_recovery_once(force=True) == 0
    row = state.db.fetchone("SELECT sync_status FROM tasks WHERE id=?", (task_id,))
    assert row["sync_status"] == "pending"
    assert writes == []
    client.__exit__(None, None, None)
