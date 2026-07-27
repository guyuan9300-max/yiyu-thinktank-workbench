from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import DEFAULT_ORG_ID, create_app, now_iso
from app.security import hash_password


PASSWORD = "Password123!"
LEAD_ID = "user_department_plan_lead"
LEAD_EMAIL = "department-plan-lead@example.com"
MEMBER_ID = "user_department_plan_member"
MEMBER_EMAIL = "department-plan-member@example.com"
OWN_DEPARTMENT_ID = "dept_department_plan_own"
OTHER_DEPARTMENT_ID = "dept_department_plan_other"
PLAN_ID = "plan_department_lead_scoped"
ITEM_ID = "plan_item_department_lead_scoped"
OTHER_PLAN_ID = "plan_department_other_preserved"


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("YIYU_CLOUD_DATA_DIR", str(tmp_path / "cloud-data"))
    monkeypatch.setenv("YIYU_CLOUD_BOOTSTRAP_ADMIN_PASSWORD", "Admin123!")
    with TestClient(create_app()) as test_client:
        _seed_department_plan_roles(test_client)
        yield test_client


def _seed_department_plan_roles(client: TestClient) -> None:
    db = client.app.state.app_state.db
    timestamp = now_iso()
    password_hash = hash_password(PASSWORD)
    for user_id, email, full_name, department_id, is_lead in [
        (LEAD_ID, LEAD_EMAIL, "部门计划负责人", OWN_DEPARTMENT_ID, 1),
        (MEMBER_ID, MEMBER_EMAIL, "部门计划普通成员", OTHER_DEPARTMENT_ID, 0),
    ]:
        db.execute(
            """
            INSERT INTO employee_accounts(
                id, organization_id, email, full_name, password_hash, primary_role,
                account_status, membership_status, approved_at, recent_mentions_json,
                department_id, department_name, is_department_lead, visibility_scope,
                created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, 'employee', 'approved', 'approved', ?, '[]',
                     ?, ?, ?, 'department', ?, ?)
            """,
            (
                user_id,
                DEFAULT_ORG_ID,
                email,
                full_name,
                password_hash,
                timestamp,
                department_id,
                "本部门" if department_id == OWN_DEPARTMENT_ID else "其他部门",
                is_lead,
                timestamp,
                timestamp,
            ),
        )
    for department_id, name, leader_user_id, leader_name in [
        (OWN_DEPARTMENT_ID, "本部门", LEAD_ID, "部门计划负责人"),
        (OTHER_DEPARTMENT_ID, "其他部门", None, ""),
    ]:
        db.execute(
            """
            INSERT INTO org_departments(
                id, organization_id, name, color, leader_user_id, leader_name,
                active, updated_at
            ) VALUES(?, ?, ?, '#5B7BFE', ?, ?, 1, ?)
            """,
            (
                department_id,
                DEFAULT_ORG_ID,
                name,
                leader_user_id,
                leader_name,
                timestamp,
            ),
        )
    for user_id, department_id, is_manager in [
        (LEAD_ID, OWN_DEPARTMENT_ID, 1),
        (MEMBER_ID, OTHER_DEPARTMENT_ID, 0),
    ]:
        db.execute(
            """
            INSERT INTO org_employee_role_bindings(
                user_id, organization_id, department_id, primary_role_id,
                manager_user_id, is_manager, project_role_labels_json,
                current_focus, task_edit_scope, can_approve_tasks,
                can_reassign_tasks, can_change_deadline, updated_at, visibility_scope
            ) VALUES(?, ?, ?, NULL, NULL, ?, '[]', '', 'self', 0, 0, 0, ?, 'department')
            """,
            (user_id, DEFAULT_ORG_ID, department_id, is_manager, timestamp),
        )
    db.execute(
        """
        INSERT INTO org_department_plans(
            id, organization_id, department_id, week_label, owner_user_id,
            summary, major_risks_json, dependencies_json, status, updated_at
        ) VALUES(?, ?, ?, '2026-07', ?, '其他部门必须保留', '[]', '[]', 'active', ?)
        """,
        (OTHER_PLAN_ID, DEFAULT_ORG_ID, OTHER_DEPARTMENT_ID, MEMBER_ID, timestamp),
    )


def _login(client: TestClient, email: str) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['accessToken']}"}


def _plan_payload(
    *,
    department_id: str | None = OWN_DEPARTMENT_ID,
    summary: str = "负责人本部门计划 v1",
    updated_at: str = "",
) -> dict:
    return {
        "id": PLAN_ID,
        "departmentId": department_id,
        "weekLabel": "2026-07",
        "ownerUserId": LEAD_ID,
        "summary": summary,
        "majorRisks": ["范围漂移"],
        "dependencies": ["同部门协作"],
        "status": "active",
        "items": [
            {
                "id": ITEM_ID,
                "focusItemId": None,
                "title": "负责人维护的计划项",
                "statement": "只能写本部门",
                "ownerUserId": LEAD_ID,
                "status": "active",
                "expectedOutput": "可审计回执",
                "sortOrder": 0,
                "updatedAt": updated_at,
            }
        ],
        "updatedAt": updated_at,
    }


def test_department_lead_can_upsert_only_own_department_without_rewriting_org_profile(
    client: TestClient,
) -> None:
    headers = _login(client, LEAD_EMAIL)
    response = client.put(
        f"/api/v1/settings/org-model/department-plans/{PLAN_ID}",
        headers=headers,
        json=_plan_payload(),
    )

    assert response.status_code == 200, response.text
    assert response.json()["departmentId"] == OWN_DEPARTMENT_ID
    assert response.json()["items"][0]["title"] == "负责人维护的计划项"
    preserved = client.app.state.app_state.db.fetchone(
        "SELECT summary FROM org_department_plans WHERE id = ?",
        (OTHER_PLAN_ID,),
    )
    assert preserved is not None
    assert preserved["summary"] == "其他部门必须保留"


def test_ordinary_member_and_cross_department_lead_writes_are_rejected(
    client: TestClient,
) -> None:
    member_headers = _login(client, MEMBER_EMAIL)
    member_write = client.put(
        f"/api/v1/settings/org-model/department-plans/{PLAN_ID}",
        headers=member_headers,
        json=_plan_payload(department_id=OTHER_DEPARTMENT_ID),
    )
    assert member_write.status_code == 403, member_write.text

    lead_headers = _login(client, LEAD_EMAIL)
    cross_department = client.put(
        f"/api/v1/settings/org-model/department-plans/{PLAN_ID}",
        headers=lead_headers,
        json=_plan_payload(department_id=OTHER_DEPARTMENT_ID),
    )
    organization_level = client.put(
        f"/api/v1/settings/org-model/department-plans/{PLAN_ID}",
        headers=lead_headers,
        json=_plan_payload(department_id=None),
    )
    assert cross_department.status_code == 403, cross_department.text
    assert organization_level.status_code == 403, organization_level.text


def test_department_plan_optimistic_conflict_and_idempotent_retry(
    client: TestClient,
) -> None:
    headers = _login(client, LEAD_EMAIL)
    created = client.put(
        f"/api/v1/settings/org-model/department-plans/{PLAN_ID}",
        headers=headers,
        json=_plan_payload(),
    )
    assert created.status_code == 200, created.text
    base_updated_at = created.json()["updatedAt"]

    first_payload = _plan_payload(summary="负责人本部门计划 v2", updated_at=base_updated_at)
    first = client.put(
        f"/api/v1/settings/org-model/department-plans/{PLAN_ID}",
        headers=headers,
        params={"expectedUpdatedAt": base_updated_at},
        json=first_payload,
    )
    assert first.status_code == 200, first.text
    assert first.json()["summary"] == "负责人本部门计划 v2"

    retry = client.put(
        f"/api/v1/settings/org-model/department-plans/{PLAN_ID}",
        headers=headers,
        params={"expectedUpdatedAt": base_updated_at},
        json=first_payload,
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["updatedAt"] == first.json()["updatedAt"]

    stale_conflict = client.put(
        f"/api/v1/settings/org-model/department-plans/{PLAN_ID}",
        headers=headers,
        params={"expectedUpdatedAt": base_updated_at},
        json=_plan_payload(summary="另一位成员的冲突版本", updated_at=base_updated_at),
    )
    assert stale_conflict.status_code == 409, stale_conflict.text
    assert stale_conflict.json()["detail"] == "计划已被其他成员更新，请刷新后再保存"
