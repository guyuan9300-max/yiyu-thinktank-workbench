from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.sandbox_registry import (
    activate_sandbox,
    create_sandbox,
    set_sandbox_setting,
)
from tests.verified_workspace import bind_verified_organization_identity


def _wait_for_import(client: TestClient, client_id: str) -> None:
    deadline = time.time() + 20
    while time.time() < deadline:
        status = client.get(f"/api/v1/clients/{client_id}/knowledge/status")
        assert status.status_code == 200, status.text
        payload = status.json()
        if payload.get("pendingJobs") == 0 and payload.get("runningJobs") == 0:
            return
        time.sleep(0.05)
    raise AssertionError("knowledge import did not finish")


def test_workspace_files_and_preview_share_member_document_access_contract(
    tmp_path: Path,
) -> None:
    client = TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)
    client.__enter__()
    state = client.app.state.app_state
    workspace = create_sandbox(
        state.db,
        kind="organization",
        name="成员文件可见性组织",
        cloud_api_url="https://cloud.example.test",
    )
    activate_sandbox(state.db, workspace.id)
    user = bind_verified_organization_identity(
        client,
        workspace.id,
        organization_id="org-member-files",
        user_id="user-visible",
        full_name="可见成员",
        primary_role="employee",
    )
    user.update(
        {
            "departmentId": "dept-visible",
            "departmentName": "可见部门",
            "isDepartmentLead": False,
            "visibilityScope": "self",
        }
    )
    serialized_user = json.dumps(user, ensure_ascii=False)
    set_sandbox_setting(state.db, workspace.id, "cloud_session_user", serialized_user)
    set_sandbox_setting(state.db, workspace.id, "cloud_session_user_snapshot", serialized_user)

    created = client.post(
        "/api/v1/clients",
        json={
            "name": "成员文件客户",
            "alias": "成员文件客户",
            "domain": "公益",
            "type": "内部陪伴",
            "intro": "成员文件权限测试",
            "stage": "推进中",
        },
    )
    assert created.status_code == 200, created.text
    client_id = created.json()["id"]

    paths: list[str] = []
    for name in ("本人允许", "本部门允许", "其他部门拒绝", "其他组织拒绝"):
        source = tmp_path / f"{name}.md"
        source.write_text(f"# {name}\n\n唯一事实 {name}", encoding="utf-8")
        paths.append(str(source))
    imported = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": paths},
    )
    assert imported.status_code == 200, imported.text
    _wait_for_import(client, client_id)
    ids = {
        item["documents"][0]["title"]: item["documents"][0]["documentId"]
        for item in imported.json()
    }

    scopes = {
        "本人允许.md": ("org-member-files", "dept-other", "user-visible"),
        "本部门允许.md": ("org-member-files", "dept-visible", "user-other"),
        "其他部门拒绝.md": ("org-member-files", "dept-other", "user-other"),
        "其他组织拒绝.md": ("org-other", "dept-visible", "user-visible"),
    }
    for title, (organization_id, department_id, owner_user_id) in scopes.items():
        document_id = ids[title]
        for table, key in (("documents", "id"), ("v2_documents", "document_id")):
            state.db.execute(
                f"""
                UPDATE {table}
                   SET organization_id=?, department_id=?, department_ids_json=?,
                       owner_user_id=?, visibility_scope='project_public', content_domain='work'
                 WHERE {key}=?
                """,
                (
                    organization_id,
                    department_id,
                    json.dumps([department_id]),
                    owner_user_id,
                    document_id,
                ),
            )

    workspace_response = client.get(f"/api/v1/clients/{client_id}/workspace")
    assert workspace_response.status_code == 200, workspace_response.text
    visible_titles = {item["title"] for item in workspace_response.json()["documents"]}
    assert visible_titles == {"本人允许.md", "本部门允许.md"}

    for allowed_title in ("本人允许.md", "本部门允许.md"):
        preview = client.get(
            f"/api/v1/clients/{client_id}/documents/{ids[allowed_title]}/reading-preview"
        )
        assert preview.status_code == 200, preview.text
    for denied_title in ("其他部门拒绝.md", "其他组织拒绝.md"):
        preview = client.get(
            f"/api/v1/clients/{client_id}/documents/{ids[denied_title]}/reading-preview"
        )
        assert preview.status_code == 404, preview.text
