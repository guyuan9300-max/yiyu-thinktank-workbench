from __future__ import annotations

from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from test_auth_tasks import (
    DEFAULT_ORG_ID,
    auth_headers,
    create_app,
    now_iso,
    seed_registration_departments,
    setup_function as reset_test_data,
    teardown_function as cleanup_test_data,
)


def setup_function() -> None:
    reset_test_data()


def teardown_function() -> None:
    cleanup_test_data()


def _seed_member_and_tasks(app) -> tuple[str, str]:
    db = app.state.app_state.db
    timestamp = now_iso()
    member_id = "user_strategy_member"
    other_department_member_id = "user_other_department_member"
    password_hash = db.fetchone(
        "SELECT password_hash FROM employee_accounts WHERE id = 'user_qinghua'"
    )["password_hash"]
    for user_id, email, full_name, department_id, department_name in [
        (
            member_id,
            "strategy-member@yiyu-system.com",
            "策略成员",
            "dept_consult_strategy",
            "咨询策略部",
        ),
        (
            other_department_member_id,
            "other-member@yiyu-system.com",
            "其他部门成员",
            "dept_info_data",
            "信息数据部",
        ),
    ]:
        db.execute(
            """
            INSERT INTO employee_accounts(
                id, organization_id, email, full_name, password_hash, primary_role,
                account_status, membership_status, department_id, department_name,
                is_department_lead, recent_mentions_json, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, 'employee', 'approved', 'approved', ?, ?, 0, '[]', ?, ?)
            """,
            (
                user_id,
                DEFAULT_ORG_ID,
                email,
                full_name,
                password_hash,
                department_id,
                department_name,
                timestamp,
                timestamp,
            ),
        )

    db.execute(
        "UPDATE org_departments SET leader_user_id='user_qinghua', leader_name='庆华' "
        "WHERE id='dept_consult_strategy' AND organization_id=?",
        (DEFAULT_ORG_ID,),
    )

    today = datetime.now().date()
    monday = today - timedelta(days=today.weekday())
    # Sunday remains in the current week even when the suite runs on a weekend,
    # so due-this-week fixtures do not accidentally become overdue fixtures.
    due_this_week = (monday + timedelta(days=6)).isoformat()
    overdue = (monday - timedelta(days=2)).isoformat()
    stalled_at = (datetime.now() - timedelta(days=10)).replace(microsecond=0).isoformat()

    def add_task(
        task_id: str,
        *,
        owner_id: str,
        creator_id: str = "user_guyuan",
        priority: str = "normal",
        due_date: str | None = None,
        updated_at: str | None = None,
    ) -> None:
        changed_at = updated_at or timestamp
        db.execute(
            """
            INSERT INTO tasks(
                id, organization_id, title, description, creator_id, owner_id,
                due_date, deadline_at, priority, list_id, progress_status,
                source_type, tags_json, tag_ids_json, created_at, updated_at
            ) VALUES(?, ?, ?, '', ?, ?, ?, ?, ?, 'list-0', 'doing',
                     'manual', '[]', '[]', ?, ?)
            """,
            (
                task_id,
                DEFAULT_ORG_ID,
                task_id,
                creator_id,
                owner_id,
                due_date,
                due_date,
                priority,
                changed_at,
                changed_at,
            ),
        )

    add_task(
        "task_member_due_high",
        owner_id=member_id,
        priority="high",
        due_date=due_this_week,
    )
    add_task(
        "task_member_overdue_stalled",
        owner_id=member_id,
        due_date=overdue,
        updated_at=stalled_at,
    )
    add_task(
        "task_cross_department",
        owner_id=member_id,
        due_date=due_this_week,
    )
    db.execute(
        """
        INSERT INTO task_collaborators(
            task_id, user_id, order_index, is_owner, inbox_status,
            created_at, updated_at
        ) VALUES('task_cross_department', ?, 0, 0, 'accepted', ?, ?)
        """,
        (other_department_member_id, timestamp, timestamp),
    )
    # 发起人不是负责人或已接受协作者：只属于派发记录，不属于其“我的事件复盘”。
    add_task(
        "task_creator_only",
        owner_id=other_department_member_id,
        creator_id=member_id,
        due_date=due_this_week,
    )
    return member_id, other_department_member_id


def test_event_review_mine_excludes_creator_only_tasks() -> None:
    app = create_app()
    seed_registration_departments(app)
    member_id, _ = _seed_member_and_tasks(app)
    client = TestClient(app)
    headers = auth_headers(
        client,
        "strategy-member@yiyu-system.com",
        "Simulate123!",
    )
    iso = datetime.now().isocalendar()
    response = client.get(
        "/api/v1/reviews/dashboard",
        params={"weekLabel": f"{iso.year}-W{iso.week:02d}", "perspective": "mine"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    task_ids = {item["taskId"] for item in response.json()["workItems"]}
    assert "task_member_due_high" in task_ids
    assert "task_creator_only" not in task_ids
    assert member_id


def test_resource_signals_are_role_scoped_and_task_traceable() -> None:
    app = create_app()
    seed_registration_departments(app)
    member_id, other_member_id = _seed_member_and_tasks(app)
    client = TestClient(app)

    admin = auth_headers(client)
    organization = client.get(
        "/api/v1/reviews/department-signals",
        params={"perspective": "organization"},
        headers=admin,
    )
    assert organization.status_code == 200, organization.text
    workloads = organization.json()["memberWorkloads"]
    member = next(item for item in workloads if item["userId"] == member_id)
    assert member["ongoingTaskCount"] == 3
    assert member["dueThisWeekTaskCount"] == 2
    assert member["highPriorityTaskCount"] == 1
    assert member["overdueTaskCount"] == 1
    assert member["crossDepartmentTaskCount"] == 1
    assert member["stalledTaskCount"] == 1
    assert member["loadStatus"] in {"overloaded", "balanced", "underloaded"}
    assert {
        task["id"] for task in member["metricTasks"]["overdue"]
    } == {"task_member_overdue_stalled"}
    assert {
        task["id"] for task in member["metricTasks"]["crossDepartment"]
    } == {"task_cross_department"}

    lead = auth_headers(client, "qinghua@yiyu-system.com", "Simulate123!")
    department = client.get(
        "/api/v1/reviews/department-signals",
        params={
            "perspective": "department",
            "departmentId": "dept_consult_strategy",
        },
        headers=lead,
    )
    assert department.status_code == 200, department.text
    visible_ids = {item["userId"] for item in department.json()["memberWorkloads"]}
    assert member_id in visible_ids
    assert other_member_id not in visible_ids
    department_overview = client.get(
        "/api/v1/reviews/dashboard",
        params={
            "perspective": "department",
            "departmentId": "dept_consult_strategy",
        },
        headers=lead,
    )
    assert department_overview.status_code == 200, department_overview.text
    department_task_ids = {
        item["taskId"] for item in department_overview.json()["workItems"]
    }
    assert "task_member_due_high" in department_task_ids
    assert "task_creator_only" not in department_task_ids
    assert client.get(
        "/api/v1/reviews/dashboard",
        params={"perspective": "organization"},
        headers=lead,
    ).status_code == 403

    member_headers = auth_headers(
        client,
        "strategy-member@yiyu-system.com",
        "Simulate123!",
    )
    forbidden = client.get(
        "/api/v1/reviews/department-signals",
        params={"perspective": "organization"},
        headers=member_headers,
    )
    assert forbidden.status_code == 403
    forbidden_department = client.get(
        "/api/v1/reviews/dashboard",
        params={
            "perspective": "department",
            "departmentId": "dept_consult_strategy",
        },
        headers=member_headers,
    )
    assert forbidden_department.status_code == 403
    mine = client.get(
        "/api/v1/reviews/department-signals",
        params={"perspective": "mine"},
        headers=member_headers,
    )
    assert mine.status_code == 200, mine.text
    assert [row["userId"] for row in mine.json()["memberWorkloads"]] == [member_id]
