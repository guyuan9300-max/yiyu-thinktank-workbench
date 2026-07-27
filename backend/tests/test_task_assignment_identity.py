from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402
from app.services.task_participation_policy import resolve_task_assignment  # noqa: E402
from app.services.workspace_context import WorkspaceContext  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    return client


def current_operator(client: TestClient) -> tuple[str, str]:
    row = client.app.state.app_state.db.fetchone(
        "SELECT id, name FROM operators ORDER BY created_at ASC LIMIT 1"
    )
    assert row is not None
    return str(row["id"]), str(row["name"] or "")


def test_local_assignment_normalizes_legacy_draft_placeholder() -> None:
    result = resolve_task_assignment(
        WorkspaceContext(sandbox_id="sbx_local_default", kind="local"),
        actor_ids={"op_qh"},
        requested_owner_id="local-draft-user",
        requested_collaborator_ids=["local-draft-user"],
        scope_mode="COLLAB_SHARED",
    )

    assert result.error == ""
    assert result.owner_id == "op_qh"
    assert result.collaborator_ids == ("op_qh",)
    assert result.normalized_legacy_placeholder is True


def test_local_assignment_rejects_unverified_cross_person_delegation() -> None:
    result = resolve_task_assignment(
        WorkspaceContext(sandbox_id="sbx_local_default", kind="local"),
        actor_ids={"op_qh"},
        requested_owner_id="someone-else",
        requested_collaborator_ids=["another-person"],
        scope_mode="COLLAB_SHARED",
    )

    assert result.owner_id == ""
    assert "只能创建由当前本人执行" in result.error


def test_api_never_persists_local_draft_placeholder_as_person(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    actor_id, actor_name = current_operator(client)

    response = client.post(
        "/api/v1/tasks",
        json={
            "title": "完成实验仓库数据库架构复核",
            "desc": "AI 快速建任务身份主干回归",
            "priority": "high",
            "listId": "list-0",
            "scopeMode": "COLLAB_SHARED",
            "ownerId": "local-draft-user",
            "ownerName": "本机草稿",
            "collaboratorIds": ["local-draft-user"],
        },
    )

    assert response.status_code == 200, response.text
    task = response.json()
    assert task["scopeMode"] == "COLLAB_SHARED"
    assert task["creatorId"] == actor_id
    assert task["ownerId"] == actor_id
    assert task["ownerName"] == actor_name
    assert [(item["userId"], item["inboxStatus"]) for item in task["collaborators"]] == [
        (actor_id, "accepted")
    ]
    assert task["viewerSurfaces"]["taskList"] is True
    assert task["viewerSurfaces"]["calendar"] is True

    db = client.app.state.app_state.db
    assert db.fetchone(
        "SELECT 1 FROM tasks WHERE owner_id = 'local-draft-user'"
    ) is None
    assert db.fetchone(
        "SELECT 1 FROM task_collaborators WHERE user_id = 'local-draft-user'"
    ) is None
    client.close()


def test_api_rejects_cross_person_assignment_in_local_draft(tmp_path: Path) -> None:
    client = make_client(tmp_path)

    response = client.post(
        "/api/v1/tasks",
        json={
            "title": "伪造跨人指派",
            "desc": "未连接组织时不能创建",
            "priority": "normal",
            "listId": "list-0",
            "scopeMode": "COLLAB_SHARED",
            "ownerId": "foreign-user",
            "collaboratorIds": ["foreign-user"],
        },
    )

    assert response.status_code == 422, response.text
    assert "只能创建由当前本人执行" in response.json()["detail"]
    assert client.app.state.app_state.db.fetchone(
        "SELECT 1 FROM tasks WHERE title = '伪造跨人指派'"
    ) is None
    client.close()


def test_organization_assignment_uses_current_org_member_identity_immediately(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    workspace = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": "任务成员身份回归组织",
            "cloudApiUrl": "https://task-member-identity.example.test",
        },
    )
    assert workspace.status_code == 200, workspace.text
    sandbox_id = str(workspace.json()["activeSandboxId"])
    organization_id = "org_task_member_identity"
    actor_id = "user_task_member_admin"
    member_id = "user_task_member_collaborator"
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=organization_id,
        user_id=actor_id,
        full_name="任务管理员",
        primary_role="admin",
        online=False,
    )
    db = client.app.state.app_state.db
    db.execute(
        """
        INSERT INTO mirror_users(
            id, organization_id, full_name, email, primary_role,
            account_status, membership_status, cloud_updated_at, synced_from_cloud_at
        ) VALUES(?, ?, ?, ?, 'employee', 'approved', 'approved', ?, ?)
        """,
        (
            member_id,
            organization_id,
            "组织协作者乙",
            "member@example.test",
            "2026-07-25T00:00:00",
            "2026-07-25T00:00:00",
        ),
    )
    db.execute(
        """
        INSERT INTO mirror_users(
            id, organization_id, full_name, email, primary_role,
            account_status, membership_status, cloud_updated_at, synced_from_cloud_at
        ) VALUES('foreign-member', 'foreign-org', '外组织成员', 'foreign@example.test',
                 'employee', 'approved', 'approved', ?, ?)
        """,
        ("2026-07-25T00:00:00", "2026-07-25T00:00:00"),
    )

    created = client.post(
        "/api/v1/tasks",
        json={
            "title": "组织成员即时姓名回归",
            "priority": "normal",
            "listId": "list-0",
            "scopeMode": "COLLAB_SHARED",
            "ownerId": actor_id,
            "collaboratorIds": [actor_id, member_id],
        },
    )

    assert created.status_code == 200, created.text
    collaborators = {
        item["userId"]: item for item in created.json()["collaborators"]
    }
    assert collaborators[member_id]["fullName"] == "组织协作者乙"
    assert collaborators[member_id]["email"] == "member@example.test"
    assert "未命名成员" not in created.text

    updated = client.patch(
        f"/api/v1/tasks/{created.json()['id']}",
        json={"collaboratorIds": [actor_id, member_id]},
    )
    assert updated.status_code == 200, updated.text
    updated_member = next(
        item for item in updated.json()["collaborators"] if item["userId"] == member_id
    )
    assert updated_member["fullName"] == "组织协作者乙"
    assert updated_member["email"] == "member@example.test"

    foreign = client.patch(
        f"/api/v1/tasks/{created.json()['id']}",
        json={"collaboratorIds": [actor_id, "foreign-member"]},
    )
    assert foreign.status_code == 422, foreign.text
    assert "当前组织" in foreign.json()["detail"]
    client.close()
