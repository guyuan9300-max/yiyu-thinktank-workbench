"""任务标签领域命令的正向链、重启与故障回滚证据。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from tests.verified_workspace import bind_verified_organization_identity


def _client(data_dir: Path) -> TestClient:
    return TestClient(create_app(data_dir), raise_server_exceptions=False)


def _workspace(
    client: TestClient,
    name: str,
    *,
    user_id: str,
    role: str,
) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": name,
            "cloudApiUrl": f"https://{name}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org_{name}",
        user_id=user_id,
        primary_role=role,
        online=False,
    )
    return sandbox_id


def _create_tag(client: TestClient, *, name: str, scope: str = "org") -> str:
    response = client.post(
        "/api/v1/task-tags",
        json={"name": name, "scope": scope, "color": "#5B7BFE"},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_task(client: TestClient, *, title: str, tag_ids: list[str]):
    return client.post(
        "/api/v1/tasks",
        json={
            "title": title,
            "desc": "标签领域命令验证",
            "priority": "normal",
            "listId": "",
            "sourceType": "manual",
            "tagIds": tag_ids,
        },
    )


def test_task_tag_full_chain_keeps_task_projection_consistent(tmp_path: Path) -> None:
    with _client(tmp_path / "full-chain") as client:
        _workspace(client, "tag-full-chain", user_id="admin_a", role="admin")
        tag_id = _create_tag(client, name="旧名称")
        task = _create_task(client, title="带标签任务", tag_ids=[tag_id])
        assert task.status_code == 200, task.text
        task_id = str(task.json()["id"])

        renamed = client.patch(
            f"/api/v1/task-tags/{tag_id}",
            json={"name": "新名称", "scope": "org", "color": "#22C55E"},
        )
        assert renamed.status_code == 200, renamed.text
        row = client.app.state.app_state.db.fetchone(
            "SELECT tag_ids_json, tags_json FROM tasks WHERE id=?", (task_id,)
        )
        assert row is not None
        assert json.loads(str(row["tag_ids_json"])) == [tag_id]
        assert json.loads(str(row["tags_json"])) == ["新名称"]

        deleted = client.delete(f"/api/v1/task-tags/{tag_id}")
        assert deleted.status_code == 200, deleted.text
        row = client.app.state.app_state.db.fetchone(
            "SELECT tag_ids_json, tags_json FROM tasks WHERE id=?", (task_id,)
        )
        assert row is not None
        assert json.loads(str(row["tag_ids_json"])) == []
        assert json.loads(str(row["tags_json"])) == []


def test_personal_tag_owner_survives_restart_and_identity_switch(tmp_path: Path) -> None:
    data_dir = tmp_path / "restart-owner"
    with _client(data_dir) as first:
        sandbox_id = _workspace(
            first,
            "tag-restart-owner",
            user_id="employee_a",
            role="employee",
        )
        tag_id = _create_tag(first, name="甲的长期标签", scope="self")

    with _client(data_dir) as restarted:
        visible = restarted.get("/api/v1/task-tags")
        assert visible.status_code == 200, visible.text
        assert tag_id in {str(item["id"]) for item in visible.json()["tags"]}

        bind_verified_organization_identity(
            restarted,
            sandbox_id,
            organization_id="org_tag-restart-owner",
            user_id="employee_b",
            primary_role="employee",
            online=False,
        )
        hidden = restarted.get("/api/v1/task-tags")
        assert hidden.status_code == 200, hidden.text
        assert tag_id not in {str(item["id"]) for item in hidden.json()["tags"]}
        denied = restarted.patch(
            f"/api/v1/task-tags/{tag_id}",
            json={"name": "乙不应改名", "scope": "self", "color": "#000000"},
        )
        assert denied.status_code == 404


def test_delete_rolls_back_task_reference_when_command_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with _client(tmp_path / "delete-rollback") as client:
        _workspace(client, "tag-delete-rollback", user_id="admin_a", role="admin")
        tag_id = _create_tag(client, name="不能半删")
        task = _create_task(client, title="回滚任务", tag_ids=[tag_id])
        assert task.status_code == 200, task.text
        task_id = str(task.json()["id"])

        from app.services import task_tag_commands

        original = task_tag_commands._converge_task_references

        def _fail_after_task_update(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("injected failure after task projection update")

        monkeypatch.setattr(
            task_tag_commands,
            "_converge_task_references",
            _fail_after_task_update,
        )
        failed = client.delete(f"/api/v1/task-tags/{tag_id}")
        assert failed.status_code >= 500
        db = client.app.state.app_state.db
        assert db.scalar("SELECT COUNT(*) FROM task_tags WHERE id=?", (tag_id,)) == 1
        row = db.fetchone("SELECT tag_ids_json FROM tasks WHERE id=?", (task_id,))
        assert row is not None
        assert json.loads(str(row["tag_ids_json"])) == [tag_id]


def test_unreachable_selected_tag_rejects_whole_task_create(tmp_path: Path) -> None:
    with _client(tmp_path / "unreachable") as client:
        sandbox_a = _workspace(client, "tag-source-a", user_id="admin_a", role="admin")
        foreign_tag_id = _create_tag(client, name="甲空间标签")
        sandbox_b = _workspace(client, "tag-target-b", user_id="admin_b", role="admin")
        assert sandbox_b != sandbox_a
        db = client.app.state.app_state.db
        before = int(db.scalar("SELECT COUNT(*) FROM tasks") or 0)

        rejected = _create_task(
            client,
            title="不能静默丢标签的任务",
            tag_ids=[foreign_tag_id],
        )
        assert rejected.status_code == 422, rejected.text
        assert int(db.scalar("SELECT COUNT(*) FROM tasks") or 0) == before
