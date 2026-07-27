from __future__ import annotations

import sys
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.sandbox_registry import activate_sandbox, create_sandbox  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


BASE_URL = "https://cloud.example.test"
PLAN_ID = "plan_department_bridge"
EXPECTED_UPDATED_AT = "2026-07-25T06:00:00.123456"


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    state = client.app.state.app_state
    sandbox = create_sandbox(
        state.db,
        kind="organization",
        name="部门计划桥接组织",
        cloud_api_url=BASE_URL,
    )
    activate_sandbox(state.db, sandbox.id)
    state.cloud_api_url = BASE_URL
    bind_verified_organization_identity(
        client,
        sandbox.id,
        organization_id="org_department_bridge",
        organization_name="部门计划桥接组织",
        cloud_instance_id="cli_department_bridge",
        user_id="user_department_lead",
        full_name="部门负责人",
        access_token="token_department_bridge",
        primary_role="employee",
    )
    return client


def plan_payload(summary: str = "部门计划桥接") -> dict:
    return {
        "id": PLAN_ID,
        "departmentId": "dept_department_bridge",
        "weekLabel": "2026-07",
        "ownerUserId": "user_department_lead",
        "summary": summary,
        "majorRisks": [],
        "dependencies": [],
        "status": "active",
        "items": [
            {
                "id": "item_department_bridge",
                "focusItemId": None,
                "title": "桥接计划项",
                "statement": "",
                "ownerUserId": "user_department_lead",
                "status": "active",
                "expectedOutput": "桥接回执",
                "sortOrder": 0,
                "updatedAt": EXPECTED_UPDATED_AT,
            }
        ],
        "updatedAt": EXPECTED_UPDATED_AT,
    }


def response(method: str, url: str, payload: object, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code,
        json=payload,
        request=httpx.Request(method, url),
    )


def test_department_plan_put_preserves_expected_version_and_cloud_authority(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    calls: list[tuple[str, str, object]] = []

    def fake_request(method: str, url: str, json=None, headers=None, timeout=None):
        assert headers == {"Authorization": "Bearer token_department_bridge"}
        calls.append((method, url, json))
        saved = plan_payload()
        saved["updatedAt"] = "2026-07-25T06:00:01.000001"
        saved["items"][0]["updatedAt"] = saved["updatedAt"]
        return response(method, url, saved)

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    saved = client.put(
        f"/api/v1/settings/org-model/department-plans/{PLAN_ID}",
        params={"expectedUpdatedAt": EXPECTED_UPDATED_AT},
        json=plan_payload(),
    )

    assert saved.status_code == 200, saved.text
    assert saved.json()["updatedAt"] == "2026-07-25T06:00:01.000001"
    assert calls == [
        (
            "PUT",
            (
                f"{BASE_URL}/api/v1/settings/org-model/department-plans/{PLAN_ID}"
                "?expectedUpdatedAt=2026-07-25T06%3A00%3A00.123456"
            ),
            plan_payload(),
        )
    ]


def test_department_plan_conflict_remains_409_at_desktop_boundary(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)

    def fake_request(method: str, url: str, json=None, headers=None, timeout=None):
        return response(
            method,
            url,
            {"detail": "计划已被其他成员更新，请刷新后再保存"},
            status_code=409,
        )

    monkeypatch.setattr(app_main.httpx, "request", fake_request)
    conflict = client.put(
        f"/api/v1/settings/org-model/department-plans/{PLAN_ID}",
        params={"expectedUpdatedAt": EXPECTED_UPDATED_AT},
        json=plan_payload(summary="冲突版本"),
    )

    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"] == "云端部门计划保存失败：计划已被其他成员更新，请刷新后再保存"
