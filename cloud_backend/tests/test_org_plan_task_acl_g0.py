from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import DEFAULT_ORG_ID, create_app, now_iso
from app.security import hash_password


PASSWORD = "Password123!"
OWNER_ID = "user_plan_acl_owner"
OUTSIDER_ID = "user_plan_acl_outsider"
OWNER_EMAIL = "plan-acl-owner@example.com"
OUTSIDER_EMAIL = "plan-acl-outsider@example.com"
HIDDEN_MEMBER_ID = "user_plan_acl_hidden_member"
HIDDEN_MEMBER_EMAIL = "plan-acl-hidden-member@example.com"
TASK_ID = "task_plan_acl_private"
PLAN_ID = "plan_acl_same_org"
PLAN_ITEM_ID = "plan_item_acl_same_org"
VISIBLE_DEPARTMENT_ID = "dept_plan_acl_visible"
HIDDEN_DEPARTMENT_ID = "dept_plan_acl_hidden"
HIDDEN_REPORTING_LINE_ID = "reporting_plan_acl_hidden"
HIDDEN_PLAN_SUMMARY = "其他部门未发布的经营安排"
HIDDEN_PLAN_RISK = "其他部门机密风险：客户流失"
HIDDEN_PLAN_OUTPUT = "其他部门机密交付物"

FOREIGN_ORG_ID = "org_plan_acl_foreign"
FOREIGN_USER_ID = "user_plan_acl_foreign"
FOREIGN_LIST_ID = "list_plan_acl_foreign"
FOREIGN_TASK_ID = "task_plan_acl_foreign"
FOREIGN_PLAN_ID = "plan_acl_foreign"
FOREIGN_PLAN_ITEM_ID = "plan_item_acl_foreign"


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("YIYU_CLOUD_DATA_DIR", str(tmp_path / "cloud-data"))
    monkeypatch.setenv("YIYU_CLOUD_BOOTSTRAP_ADMIN_PASSWORD", "Admin123!")
    with TestClient(create_app()) as test_client:
        _seed_same_org_private_task(test_client)
        yield test_client


def _login(client: TestClient, email: str) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['accessToken']}"}


def _insert_account(
    client: TestClient,
    *,
    user_id: str,
    organization_id: str,
    email: str,
    full_name: str,
) -> None:
    timestamp = now_iso()
    client.app.state.app_state.db.execute(
        """
        INSERT INTO employee_accounts(
            id, organization_id, email, full_name, password_hash, primary_role,
            account_status, membership_status, approved_at, approved_by,
            recent_mentions_json, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, 'employee', 'approved', 'approved', ?, NULL, '[]', ?, ?)
        """,
        (
            user_id,
            organization_id,
            email,
            full_name,
            hash_password(PASSWORD),
            timestamp,
            timestamp,
            timestamp,
        ),
    )


def _insert_task(
    client: TestClient,
    *,
    task_id: str,
    organization_id: str,
    list_id: str,
    owner_id: str,
    title: str,
    description: str,
) -> None:
    timestamp = now_iso()
    client.app.state.app_state.db.execute(
        """
        INSERT INTO tasks(
            id, organization_id, title, description, creator_id, owner_id,
            priority, list_id, progress_status, source_type, tags_json,
            tag_ids_json, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, 'normal', ?, 'todo', 'manual', '[]', '[]', ?, ?)
        """,
        (
            task_id,
            organization_id,
            title,
            description,
            owner_id,
            owner_id,
            list_id,
            timestamp,
            timestamp,
        ),
    )


def _insert_plan_graph(
    client: TestClient,
    *,
    organization_id: str,
    owner_id: str,
    plan_id: str,
    item_id: str,
    task_id: str,
) -> None:
    timestamp = now_iso()
    db = client.app.state.app_state.db
    db.execute(
        """
        INSERT INTO org_department_plans(
            id, organization_id, department_id, week_label, owner_user_id,
            summary, major_risks_json, dependencies_json, status, updated_at
        ) VALUES(?, ?, NULL, '2026-W29', ?, '权限测试计划', '[]', '[]', 'active', ?)
        """,
        (plan_id, organization_id, owner_id, timestamp),
    )
    db.execute(
        """
        INSERT INTO org_department_plan_items(
            id, organization_id, plan_id, focus_item_id, title, statement,
            owner_user_id, status, expected_output, sort_order, updated_at
        ) VALUES(?, ?, ?, NULL, '仅成员可见的关键行动', '不得向旁观者泄漏',
                 ?, 'active', '私密交付物', 0, ?)
        """,
        (item_id, organization_id, plan_id, owner_id, timestamp),
    )
    # linked_by=manager keeps recompute deterministic: an authorized recompute would
    # preserve the link but still write an activity event.  That lets the test prove
    # an unauthorized request caused a side effect without depending on AI scoring.
    db.execute(
        """
        INSERT INTO task_plan_links(
            task_id, organization_id, department_plan_item_id, focus_item_id,
            linked_by, confidence, updated_at
        ) VALUES(?, ?, ?, NULL, 'manager', 1.0, ?)
        """,
        (task_id, organization_id, item_id, timestamp),
    )


def _seed_same_org_private_task(client: TestClient) -> None:
    _insert_account(
        client,
        user_id=OWNER_ID,
        organization_id=DEFAULT_ORG_ID,
        email=OWNER_EMAIL,
        full_name="计划任务负责人",
    )
    _insert_account(
        client,
        user_id=OUTSIDER_ID,
        organization_id=DEFAULT_ORG_ID,
        email=OUTSIDER_EMAIL,
        full_name="同组织非参与者",
    )
    _insert_account(
        client,
        user_id=HIDDEN_MEMBER_ID,
        organization_id=DEFAULT_ORG_ID,
        email=HIDDEN_MEMBER_EMAIL,
        full_name="其他部门普通成员",
    )
    db = client.app.state.app_state.db
    timestamp = now_iso()
    for department_id, name in [
        (VISIBLE_DEPARTMENT_ID, "旁观者所属部门"),
        (HIDDEN_DEPARTMENT_ID, "不可见的其他部门"),
    ]:
        db.execute(
            """
            INSERT INTO org_departments(
                id, organization_id, name, color, active, updated_at
            ) VALUES(?, ?, ?, '#5B7BFE', 1, ?)
            """,
            (department_id, DEFAULT_ORG_ID, name, timestamp),
        )
    for user_id, department_id, manager_user_id, is_manager, current_focus in [
        (OUTSIDER_ID, VISIBLE_DEPARTMENT_ID, None, 0, "本人部门公开工作"),
        (OWNER_ID, HIDDEN_DEPARTMENT_ID, None, 1, "其他部门负责人机密工作"),
        (HIDDEN_MEMBER_ID, HIDDEN_DEPARTMENT_ID, OWNER_ID, 0, "其他部门成员机密工作"),
    ]:
        db.execute(
            """
            INSERT INTO org_employee_role_bindings(
                user_id, organization_id, department_id, primary_role_id,
                manager_user_id, is_manager, project_role_labels_json,
                current_focus, task_edit_scope, can_approve_tasks,
                can_reassign_tasks, can_change_deadline, updated_at
            ) VALUES(?, ?, ?, NULL, ?, ?, '[]', ?, 'self', 0, 0, 0, ?)
            """,
            (
                user_id,
                DEFAULT_ORG_ID,
                department_id,
                manager_user_id,
                is_manager,
                current_focus,
                timestamp,
            ),
        )
    db.execute(
        """
        INSERT INTO org_reporting_lines(
            id, organization_id, manager_user_id, report_user_id, line_type,
            active, updated_at
        ) VALUES(?, ?, ?, ?, 'business', 1, ?)
        """,
        (
            HIDDEN_REPORTING_LINE_ID,
            DEFAULT_ORG_ID,
            OWNER_ID,
            HIDDEN_MEMBER_ID,
            timestamp,
        ),
    )
    list_row = db.fetchone(
        """
        SELECT id FROM task_lists
        WHERE organization_id = ? AND archived_at IS NULL
        ORDER BY is_default DESC, sort_order ASC
        LIMIT 1
        """,
        (DEFAULT_ORG_ID,),
    )
    assert list_row is not None
    _insert_task(
        client,
        task_id=TASK_ID,
        organization_id=DEFAULT_ORG_ID,
        list_id=str(list_row["id"]),
        owner_id=OWNER_ID,
        title="不可向同组织旁观者公开的任务",
        description="任务详情、附件和计划关系均受任务参与权限保护",
    )
    _insert_plan_graph(
        client,
        organization_id=DEFAULT_ORG_ID,
        owner_id=OWNER_ID,
        plan_id=PLAN_ID,
        item_id=PLAN_ITEM_ID,
        task_id=TASK_ID,
    )
    db.execute(
        """
        UPDATE org_department_plans
        SET department_id = ?, summary = ?, major_risks_json = ?,
            dependencies_json = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            HIDDEN_DEPARTMENT_ID,
            HIDDEN_PLAN_SUMMARY,
            f'["{HIDDEN_PLAN_RISK}"]',
            '["其他部门机密依赖"]',
            timestamp,
            PLAN_ID,
        ),
    )
    db.execute(
        """
        UPDATE org_department_plan_items
        SET expected_output = ?, updated_at = ?
        WHERE id = ?
        """,
        (HIDDEN_PLAN_OUTPUT, timestamp, PLAN_ITEM_ID),
    )


def _seed_foreign_plan_task(client: TestClient) -> None:
    timestamp = now_iso()
    db = client.app.state.app_state.db
    db.execute(
        """
        INSERT INTO organizations(id, name, slug, created_at, updated_at)
        VALUES(?, '外组织计划权限测试', 'org-plan-acl-foreign', ?, ?)
        """,
        (FOREIGN_ORG_ID, timestamp, timestamp),
    )
    _insert_account(
        client,
        user_id=FOREIGN_USER_ID,
        organization_id=FOREIGN_ORG_ID,
        email="plan-acl-foreign@example.com",
        full_name="外组织任务负责人",
    )
    db.execute(
        """
        INSERT INTO task_lists(
            id, organization_id, name, color, sort_order, is_default, scope, archived_at
        ) VALUES(?, ?, '外组织默认清单', '#999999', 0, 1, 'org', NULL)
        """,
        (FOREIGN_LIST_ID, FOREIGN_ORG_ID),
    )
    _insert_task(
        client,
        task_id=FOREIGN_TASK_ID,
        organization_id=FOREIGN_ORG_ID,
        list_id=FOREIGN_LIST_ID,
        owner_id=FOREIGN_USER_ID,
        title="外组织机密任务",
        description="跨组织用户不得确认该任务或计划项是否存在",
    )
    _insert_plan_graph(
        client,
        organization_id=FOREIGN_ORG_ID,
        owner_id=FOREIGN_USER_ID,
        plan_id=FOREIGN_PLAN_ID,
        item_id=FOREIGN_PLAN_ITEM_ID,
        task_id=FOREIGN_TASK_ID,
    )


def _task_write_snapshot(client: TestClient, task_id: str) -> dict[str, object]:
    db = client.app.state.app_state.db
    link = db.fetchone(
        """
        SELECT organization_id, department_plan_item_id, focus_item_id,
               linked_by, confidence, updated_at
        FROM task_plan_links WHERE task_id = ?
        """,
        (task_id,),
    )
    return {
        "link": tuple(link) if link is not None else None,
        "activity_count": int(
            db.scalar(
                "SELECT COUNT(*) FROM task_activity_events WHERE task_id = ?",
                (task_id,),
            )
            or 0
        ),
    }


def test_same_org_nonparticipant_cannot_see_task_through_plan_item(client: TestClient) -> None:
    """A visible plan item must not turn a hidden task into a readable TaskRecord."""
    headers = _login(client, OUTSIDER_EMAIL)

    response = client.get(
        f"/api/v1/org-model/plan-items/{PLAN_ITEM_ID}/tasks",
        headers=headers,
    )

    assert response.status_code == 200, response.text
    visible_task_ids = {str(item["id"]) for item in response.json()}
    assert TASK_ID not in visible_task_ids


def test_task_owner_positive_control_can_read_seeded_plan_graph(client: TestClient) -> None:
    """Guard against a false positive caused by an invalid plan/task fixture."""
    headers = _login(client, OWNER_EMAIL)

    tasks = client.get(
        f"/api/v1/org-model/plan-items/{PLAN_ITEM_ID}/tasks",
        headers=headers,
    )
    link = client.get(f"/api/v1/tasks/{TASK_ID}/plan-link", headers=headers)
    counts = client.get("/api/v1/org-model/plan-item-task-counts", headers=headers)

    assert tasks.status_code == 200, tasks.text
    assert {str(item["id"]) for item in tasks.json()} == {TASK_ID}
    assert link.status_code == 200, link.text
    assert link.json()["departmentPlanItemId"] == PLAN_ITEM_ID
    assert counts.status_code == 200, counts.text
    assert counts.json()[PLAN_ITEM_ID] == 1


def test_ordinary_member_profile_omits_other_department_management_details(client: TestClient) -> None:
    """Public plan context must not include another department's management projection."""
    headers = _login(client, OUTSIDER_EMAIL)

    response = client.get("/api/v1/settings/org-model/profile", headers=headers)

    assert response.status_code == 200, response.text
    payload = response.json()
    leaked = {
        "other_department_binding": any(
            item.get("userId") in {OWNER_ID, HIDDEN_MEMBER_ID}
            for item in payload.get("bindings", [])
        ),
        "other_department_reporting_line": any(
            item.get("id") == HIDDEN_REPORTING_LINE_ID
            for item in payload.get("reportingLines", [])
        ),
        "other_department_full_plan": any(
            secret in response.text
            for secret in (HIDDEN_PLAN_SUMMARY, HIDDEN_PLAN_RISK, HIDDEN_PLAN_OUTPUT)
        ),
    }
    assert leaked == {
        "other_department_binding": False,
        "other_department_reporting_line": False,
        "other_department_full_plan": False,
    }


def test_same_org_nonparticipant_cannot_get_hidden_task_plan_link(client: TestClient) -> None:
    headers = _login(client, OUTSIDER_EMAIL)

    response = client.get(f"/api/v1/tasks/{TASK_ID}/plan-link", headers=headers)

    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "Task not found"}


def test_same_org_nonparticipant_cannot_recompute_or_mutate_hidden_task_plan_link(client: TestClient) -> None:
    headers = _login(client, OUTSIDER_EMAIL)
    before = _task_write_snapshot(client, TASK_ID)

    response = client.post(
        f"/api/v1/tasks/{TASK_ID}/plan-link/recompute",
        headers=headers,
    )
    after = _task_write_snapshot(client, TASK_ID)

    assert after == before, (
        f"unauthorized recompute returned {response.status_code} and changed task state: "
        f"before={before}, after={after}"
    )
    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "Task not found"}


def test_plan_item_counts_exclude_tasks_hidden_from_same_org_nonparticipant(client: TestClient) -> None:
    headers = _login(client, OUTSIDER_EMAIL)

    response = client.get(
        "/api/v1/org-model/plan-item-task-counts",
        headers=headers,
    )

    assert response.status_code == 200, response.text
    assert PLAN_ITEM_ID not in response.json()


def test_cross_org_plan_item_route_is_not_addressable(client: TestClient) -> None:
    _seed_foreign_plan_task(client)
    headers = _login(client, OUTSIDER_EMAIL)

    response = client.get(
        f"/api/v1/org-model/plan-items/{FOREIGN_PLAN_ITEM_ID}/tasks",
        headers=headers,
    )

    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "Plan item not found"}


def test_cross_org_task_plan_link_get_and_recompute_do_not_mutate(client: TestClient) -> None:
    _seed_foreign_plan_task(client)
    headers = _login(client, OUTSIDER_EMAIL)
    before = _task_write_snapshot(client, FOREIGN_TASK_ID)

    plan_link = client.get(
        f"/api/v1/tasks/{FOREIGN_TASK_ID}/plan-link",
        headers=headers,
    )
    recompute = client.post(
        f"/api/v1/tasks/{FOREIGN_TASK_ID}/plan-link/recompute",
        headers=headers,
    )
    after = _task_write_snapshot(client, FOREIGN_TASK_ID)

    assert [plan_link.status_code, recompute.status_code] == [404, 404]
    assert plan_link.json() == {"detail": "Task not found"}
    assert recompute.json() == {"detail": "Task not found"}
    assert after == before


def test_plan_item_counts_exclude_cross_org_tasks(client: TestClient) -> None:
    _seed_foreign_plan_task(client)
    headers = _login(client, OUTSIDER_EMAIL)

    counts = client.get(
        "/api/v1/org-model/plan-item-task-counts",
        headers=headers,
    )

    assert counts.status_code == 200, counts.text
    assert FOREIGN_PLAN_ITEM_ID not in counts.json()


@pytest.mark.parametrize("membership_status", ["pending", "rejected"])
def test_unapproved_or_revoked_membership_cannot_use_plan_task_surfaces(
    client: TestClient,
    membership_status: str,
) -> None:
    # Obtain a token while approved, then change the live membership record.  The
    # request must re-check current membership instead of trusting token issuance time.
    headers = _login(client, OUTSIDER_EMAIL)
    db = client.app.state.app_state.db
    db.execute(
        """
        UPDATE employee_accounts
        SET membership_status = ?, updated_at = ?
        WHERE id = ?
        """,
        (membership_status, now_iso(), OUTSIDER_ID),
    )
    before = _task_write_snapshot(client, TASK_ID)

    responses = [
        client.get(
            f"/api/v1/org-model/plan-items/{PLAN_ITEM_ID}/tasks",
            headers=headers,
        ),
        client.get(
            "/api/v1/org-model/plan-item-task-counts",
            headers=headers,
        ),
        client.get(f"/api/v1/tasks/{TASK_ID}/plan-link", headers=headers),
        client.post(
            f"/api/v1/tasks/{TASK_ID}/plan-link/recompute",
            headers=headers,
        ),
    ]
    after = _task_write_snapshot(client, TASK_ID)

    assert [response.status_code for response in responses] == [403, 403, 403, 403]
    assert after == before
