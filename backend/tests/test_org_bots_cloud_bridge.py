from __future__ import annotations

import sys
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.bot_members import verify_bot_token  # noqa: E402
from app.services.sandbox_registry import activate_sandbox, create_sandbox  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


BASE_URL = "https://cloud.example.test"


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    state = client.app.state.app_state
    sandbox = create_sandbox(
        state.db,
        kind="organization",
        name="机器人桥接测试组织",
        cloud_api_url=BASE_URL,
    )
    activate_sandbox(state.db, sandbox.id)
    state.cloud_api_url = BASE_URL
    bind_verified_organization_identity(
        client,
        sandbox.id,
        organization_id="org_bot_bridge",
        organization_name="机器人桥接测试组织",
        cloud_instance_id="cli_bot_bridge",
        user_id="user_admin",
        full_name="机器人管理员",
        access_token="token_bot_bridge",
        primary_role="admin",
    )
    return client


def response(method: str, url: str, payload: object, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code,
        json=payload,
        request=httpx.Request(method, url),
    )


def test_cloud_session_bot_lifecycle_uses_cloud_authority_and_local_execution_mirror(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    state = client.app.state.app_state
    cloud_record = {
        "id": "orgbot_cloud_1",
        "displayName": "云端研究机器人",
        "handle": "yun-duan-yan-jiu-ji-qi-ren",
        "actorId": "bot_cloud_1",
        "actorType": "internal_ai_agent",
        "departmentId": "dept_strategy",
        "departmentName": "策略部",
        "description": "组织云权威机器人",
        "status": "active",
        "createdByUserId": "user_admin",
        "tokenPrefix": "oldtoken",
        "tokenRotatedAt": "2026-07-24T00:00:00",
        "hasToken": True,
        "reporting": {
            "reportToCreator": True,
            "reportToDepartmentLead": False,
            "reportToCeo": False,
            "departmentLeaderUserIds": [],
            "ceoUserIds": [],
            "approvalMode": "any_one",
        },
        "capabilities": [
            {
                "capabilityKey": "external_material_draft.create",
                "enabled": True,
                "approvalRequired": True,
                "approvalPolicy": "supervisor_required",
            },
        ],
        "createdAt": "2026-07-24T00:00:00",
        "updatedAt": "2026-07-24T00:00:00",
        "tokenPlain": "a" * 32,
    }
    calls: list[tuple[str, str, object]] = []

    def fake_request(method: str, url: str, json=None, headers=None, timeout=None):
        assert headers == {"Authorization": "Bearer token_bot_bridge"}
        calls.append((method, url, json))
        if method == "POST" and url.endswith("/api/v1/org/bots"):
            assert json["displayName"] == "云端研究机器人"
            assert json["departmentId"] == "dept_strategy"
            assert json["reporting"]["reportToCreator"] is True
            enabled = {
                item["capabilityKey"]
                for item in json["capabilities"]
                if item["enabled"]
            }
            assert enabled == {"external_material_draft.create"}
            return response(method, url, cloud_record)
        if method == "GET" and url.endswith("/api/v1/org/bots"):
            listed = dict(cloud_record, tokenPlain=None)
            return response(method, url, [listed])
        if method == "PATCH" and url.endswith("/api/v1/org/bots/orgbot_cloud_1"):
            if json.get("rotateToken"):
                cloud_record.update(
                    tokenPrefix="newtoken",
                    tokenRotatedAt="2026-07-24T01:00:00",
                    updatedAt="2026-07-24T01:00:00",
                    tokenPlain="b" * 32,
                )
            else:
                cloud_record.update(
                    displayName=json["displayName"],
                    description=json["description"],
                    status=json["status"],
                    updatedAt="2026-07-24T00:30:00",
                    tokenPlain=None,
                )
            return response(method, url, cloud_record)
        raise AssertionError(f"unexpected request: {method} {url}")

    monkeypatch.setattr(app_main.httpx, "request", fake_request)

    created = client.post(
        "/api/v1/org/bots",
        json={
            "display_name": "云端研究机器人",
            "department_id": "dept_strategy",
            "department_name": "策略部",
            "description": "组织云权威机器人",
            "created_by_user_id": "user_admin",
            "report_to_creator": True,
            "report_to_department_lead": False,
            "report_to_ceo": False,
            "enabled_capabilities": ["external_material_draft.create"],
        },
    )
    assert created.status_code == 200, created.text
    created_payload = created.json()
    assert created_payload["id"] == "orgbot_cloud_1"
    assert created_payload["token_plain"] == "a" * 32
    assert created_payload["created_by_user_id"] == "user_admin"
    assert created_payload["resolved_approvers"]["all_approver_user_ids"] == ["user_admin"]
    assert verify_bot_token(state.db, "bot_cloud_1", "a" * 32) is not None
    local_row = state.db.fetchone(
        "SELECT origin, organization_id, token_hash FROM bot_members WHERE id = ?",
        ("orgbot_cloud_1",),
    )
    assert local_row is not None
    assert local_row["origin"] == "cloud"
    assert local_row["organization_id"] == "org_bot_bridge"
    assert local_row["token_hash"]
    assert state.db.fetchone(
        "SELECT created_by_user_id FROM bot_members WHERE id = ?",
        ("orgbot_cloud_1",),
    )["created_by_user_id"] == "user_admin"

    listed = client.get("/api/v1/org/bots")
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == "orgbot_cloud_1"
    assert "token_plain" not in listed.text

    updated = client.patch(
        "/api/v1/org/bots/orgbot_cloud_1",
        json={
            "display_name": "云端研究机器人 v2",
            "description": "更新后仍由组织云权威保存",
            "status": "disabled",
            "report_to_creator": True,
            "report_to_department_lead": False,
            "report_to_ceo": False,
            "enabled_capabilities": ["external_material_draft.create"],
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["display_name"] == "云端研究机器人 v2"
    assert updated.json()["status"] == "disabled"
    assert state.db.fetchone(
        "SELECT display_name, status FROM bot_members WHERE id = ?",
        ("orgbot_cloud_1",),
    )["status"] == "disabled"

    cloud_record["status"] = "active"
    rotated = client.post("/api/v1/org/bots/orgbot_cloud_1/rotate-token", json={})
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["token_plain"] == "b" * 32
    assert verify_bot_token(state.db, "bot_cloud_1", "a" * 32) is None
    assert verify_bot_token(state.db, "bot_cloud_1", "b" * 32) is not None
    assert [method for method, _, _ in calls] == ["POST", "GET", "PATCH", "PATCH"]


def test_cloud_bot_create_failure_does_not_create_local_only_split_brain(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    state = client.app.state.app_state

    def fake_request(method: str, url: str, json=None, headers=None, timeout=None):
        return response(method, url, {"detail": "cloud unavailable"}, status_code=503)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    rejected = client.post(
        "/api/v1/org/bots",
        json={
            "display_name": "不得本地偷建",
            "department_id": "dept_strategy",
            "department_name": "策略部",
            "report_to_creator": True,
            "enabled_capabilities": [],
        },
    )
    assert rejected.status_code == 503, rejected.text
    assert state.db.fetchone(
        "SELECT id FROM bot_members WHERE display_name = ?",
        ("不得本地偷建",),
    ) is None
