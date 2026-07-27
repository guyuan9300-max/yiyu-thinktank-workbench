from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.sandbox_registry import (
    activate_sandbox,
    create_sandbox,
    set_sandbox_setting,
)


def _employee_organization_client(tmp_path: Path) -> TestClient:
    client = TestClient(create_app(tmp_path / "data"))
    client.__enter__()
    db = client.app.state.app_state.db
    workspace = create_sandbox(
        db,
        kind="organization",
        name="模型权限测试组织",
        cloud_api_url="https://models.example.test",
    )
    db.execute(
        """
        UPDATE sandboxes
        SET organization_id = ?, cloud_instance_id = ?, identity_state = 'verified'
        WHERE id = ?
        """,
        ("org-model-permission", "cloud-model-permission", workspace.id),
    )
    user = {
        "id": "employee-model-permission",
        "organizationId": "org-model-permission",
        "organizationName": "模型权限测试组织",
        "email": "employee@example.test",
        "fullName": "普通成员",
        "primaryRole": "employee",
        "accountStatus": "approved",
        "membershipStatus": "approved",
    }
    for key, value in (
        ("cloud_access_token", "permission-test-token"),
        ("cloud_session_user", json.dumps(user, ensure_ascii=False)),
        ("cloud_session_user_snapshot", json.dumps(user, ensure_ascii=False)),
        (
            "settings.system_admin",
            json.dumps(
                {
                    "allowBusinessSettingsForEmployees": False,
                    "allowOrgDnaForEmployees": True,
                    "protectEmployeeAdmin": True,
                    "protectAiAndCloud": True,
                    "protectCloudSecurity": True,
                    "updatedAt": "2026-07-23T00:00:00Z",
                },
                ensure_ascii=False,
            ),
        ),
    ):
        set_sandbox_setting(db, workspace.id, key, value)
    activate_sandbox(db, workspace.id)
    return client


def test_employee_cannot_start_or_cancel_device_model_mutations(tmp_path: Path) -> None:
    client = _employee_organization_client(tmp_path)
    try:
        requests = [
            ("/api/v1/local-asr/model/download", {"preferMirror": True}),
            ("/api/v1/local-asr/model/cancel", None),
            ("/api/v1/local-asr/diarization/download", {"preferMirror": True}),
            ("/api/v1/ollama/pull", {"modelName": "qwen-test"}),
            ("/api/v1/ollama/pull/cancel", None),
        ]
        for route, payload in requests:
            response = client.post(route, json=payload) if payload is not None else client.post(route)
            assert response.status_code == 403, (route, response.text)
            assert "不能编辑业务设置" in response.text
    finally:
        client.__exit__(None, None, None)
