from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as app_main
from app.main import create_app
from app.services.sandbox_registry import (
    activate_sandbox,
    create_sandbox,
    get_active_sandbox_id,
    set_sandbox_setting,
)


class FakeCloudResponse:
    def __init__(self, payload: object):
        self.status_code = 200
        self._payload = payload
        self.content = b"{}"
        self.text = "{}"

    def json(self) -> object:
        return self._payload


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    return client


def bind_verified_department_lead(
    client: TestClient,
    monkeypatch,
    *,
    organization_id: str = "org_1",
    department_id: str = "dept_consult_strategy",
    department_name: str = "咨询策略部",
    access_token: str | None = None,
) -> tuple[str, list[dict[str, object]]]:
    db = client.app.state.app_state.db
    workspace = create_sandbox(
        db,
        kind="organization",
        name=f"{organization_id}测试工作区",
        cloud_api_url="https://cloud.example.test",
    )
    db.execute(
        """
        UPDATE sandboxes
           SET organization_id = ?, organization_name = ?, cloud_instance_id = ?,
               identity_state = 'verified', status = 'active'
         WHERE id = ?
        """,
        (organization_id, f"{organization_id}测试组织", f"cloud-{organization_id}", workspace.id),
    )
    departments: list[dict[str, object]] = [
        {"id": department_id, "name": department_name, "color": "#5B7BFE", "active": True},
        {"id": "dept_info_data", "name": "信息数据部", "color": "#10B981", "active": True},
    ]
    session_user = {
        "id": "lead_1",
        "organizationId": organization_id,
        "organizationName": f"{organization_id}测试组织",
        "email": "lead@example.com",
        "fullName": "部门负责人",
        "primaryRole": "employee",
        "accountStatus": "approved",
        "membershipStatus": "approved",
        "departmentId": department_id,
        "departmentName": department_name,
        "isDepartmentLead": True,
        "visibilityScope": "department",
    }
    for key, value in (
        ("cloud_access_token", access_token or f"token-{organization_id}"),
        ("cloud_session_user", json.dumps(session_user, ensure_ascii=False)),
        ("cloud_session_user_snapshot", json.dumps(session_user, ensure_ascii=False)),
    ):
        set_sandbox_setting(db, workspace.id, key, value)
    set_sandbox_setting(
        db,
        workspace.id,
        "settings.review_governance",
        json.dumps(
            {
                "departments": [
                    {
                        **departments[0],
                        "monthlyDna": "本月重点是把战略判断做深。",
                        "leaders": [{"id": "lead_1", "fullName": "部门负责人"}],
                        "members": [],
                    },
                    {
                        **departments[1],
                        "monthlyDna": "本月重点是统一数据口径。",
                        "leaders": [{"id": "lead_2", "fullName": "别的负责人"}],
                        "members": [],
                    },
                ],
                "updatedAt": "2026-07-20T00:00:00Z",
            },
            ensure_ascii=False,
        ),
    )
    employees = [
        {
            "id": "lead_1", "email": "lead@example.com", "fullName": "部门负责人",
            "primaryRole": "employee", "accountStatus": "approved", "membershipStatus": "approved",
            "departmentId": department_id, "departmentName": department_name,
            "isDepartmentLead": True, "visibilityScope": "department", "createdAt": "2026-07-20T00:00:00Z",
        },
        {
            "id": "member_1", "email": "member1@example.com", "fullName": "同事甲",
            "primaryRole": "employee", "accountStatus": "approved", "membershipStatus": "approved",
            "departmentId": department_id, "departmentName": department_name,
            "visibilityScope": "self", "createdAt": "2026-07-20T00:00:00Z",
        },
        {
            "id": "member_2", "email": "member2@example.com", "fullName": "同事乙",
            "primaryRole": "employee", "accountStatus": "approved", "membershipStatus": "approved",
            "departmentId": "dept_info_data", "departmentName": "信息数据部",
            "visibilityScope": "self", "createdAt": "2026-07-20T00:00:00Z",
        },
    ]

    def fake_cloud_request(method: str, url: str, **_kwargs) -> FakeCloudResponse:
        assert method == "GET"
        if url.endswith("/api/v1/settings/org-model/profile"):
            return FakeCloudResponse({"departments": departments})
        if url.endswith("/api/v1/employees/directory"):
            return FakeCloudResponse(employees)
        if "/api/v1/reviews/dashboard" in url:
            return FakeCloudResponse({"notAReviewResponse": True})
        raise AssertionError(f"unexpected cloud request: {url}")

    monkeypatch.setattr(app_main.httpx, "request", fake_cloud_request)
    activate_sandbox(db, workspace.id)
    db.execute(
        """
        INSERT INTO task_lists(
            id, sandbox_id, organization_id, name, color, sort_order, is_default
        ) VALUES(?, ?, ?, '部门复盘任务', '#5B7BFE', 0, 1)
        """,
        (f"list-review-{organization_id}", workspace.id, organization_id),
    )
    return workspace.id, departments


def test_review_governance_and_cache_are_isolated_across_organization_workspaces(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    shared_token = "deliberately-reused-token"
    first_workspace_id, _ = bind_verified_department_lead(
        client,
        monkeypatch,
        organization_id="org_alpha",
        access_token=shared_token,
    )
    first = client.get("/api/v1/reviews?weekLabel=2026-W11&skipAi=true")
    assert first.status_code == 200, first.text
    assert first.json()["activeDepartmentId"] == "dept_consult_strategy"

    second_workspace_id, _ = bind_verified_department_lead(
        client,
        monkeypatch,
        organization_id="org_beta",
        department_id="dept_finance",
        department_name="财务部",
        access_token=shared_token,
    )
    second = client.get("/api/v1/reviews?weekLabel=2026-W11&skipAi=true")
    assert second.status_code == 200, second.text
    second_payload = second.json()
    assert second_payload["activeDepartmentId"] == "dept_finance"
    assert [item["departmentName"] for item in second_payload["availablePerspectives"] if item["key"] == "department"] == ["财务部"]

    db = client.app.state.app_state.db
    alpha_governance = db.fetchone(
        "SELECT value FROM sandbox_settings WHERE sandbox_id = ? AND key = 'settings.review_governance'",
        (first_workspace_id,),
    )
    beta_governance = db.fetchone(
        "SELECT value FROM sandbox_settings WHERE sandbox_id = ? AND key = 'settings.review_governance'",
        (second_workspace_id,),
    )
    assert alpha_governance is not None and "咨询策略部" in str(alpha_governance["value"])
    assert beta_governance is not None and "财务部" in str(beta_governance["value"])


def test_review_cache_does_not_fall_back_to_previous_organization_on_cloud_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    shared_token = "deliberately-reused-token"
    bind_verified_department_lead(
        client,
        monkeypatch,
        organization_id="org_alpha",
        access_token=shared_token,
    )
    primed = client.get("/api/v1/reviews?weekLabel=2026-W11&skipAi=true")
    assert primed.status_code == 200, primed.text
    assert primed.json()["activeDepartmentId"] == "dept_consult_strategy"

    bind_verified_department_lead(
        client,
        monkeypatch,
        organization_id="org_beta",
        department_id="dept_finance",
        department_name="财务部",
        access_token=shared_token,
    )

    def unavailable_directory(_method: str, _url: str, **_kwargs) -> FakeCloudResponse:
        # An invalid payload makes the employee-directory sync fail after the
        # organization switch.  The safe fallback is org_beta's own local
        # snapshot, never org_alpha's process cache.
        return FakeCloudResponse({"temporarilyUnavailable": True})

    monkeypatch.setattr(app_main.httpx, "request", unavailable_directory)
    degraded = client.get("/api/v1/reviews?weekLabel=2026-W11&skipAi=true")
    assert degraded.status_code == 200, degraded.text
    payload = degraded.json()
    assert payload["activeDepartmentId"] == "dept_finance"
    assert [
        item["departmentName"]
        for item in payload["availablePerspectives"]
        if item["key"] == "department"
    ] == ["财务部"]
    assert "咨询策略部" not in json.dumps(payload, ensure_ascii=False)


def test_verified_department_lead_keeps_own_review_view_when_governance_projection_is_empty(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    workspace_id, _ = bind_verified_department_lead(client, monkeypatch)
    db = client.app.state.app_state.db
    set_sandbox_setting(
        db,
        workspace_id,
        "settings.review_governance",
        json.dumps({"departments": [], "updatedAt": "2026-07-24T00:00:00Z"}),
    )

    def empty_governance_projection(method: str, url: str, **_kwargs) -> FakeCloudResponse:
        assert method == "GET"
        if url.endswith("/api/v1/settings/org-model/profile"):
            return FakeCloudResponse({"departments": []})
        if url.endswith("/api/v1/employees/directory"):
            return FakeCloudResponse([])
        raise AssertionError(f"unexpected cloud request: {url}")

    monkeypatch.setattr(app_main.httpx, "request", empty_governance_projection)

    own_department = client.get(
        "/api/v1/reviews"
        "?weekLabel=2026-W11&skipAi=true"
        "&perspective=department&departmentId=dept_consult_strategy"
    )
    assert own_department.status_code == 200, own_department.text
    payload = own_department.json()
    assert payload["activePerspective"] == "department"
    assert payload["activeDepartmentId"] == "dept_consult_strategy"
    assert {item["key"] for item in payload["availablePerspectives"]} == {
        "department",
        "mine",
    }

    wider_scope = client.get(
        "/api/v1/reviews?weekLabel=2026-W11&skipAi=true&perspective=organization"
    )
    assert wider_scope.status_code == 403


def test_department_cloud_receipt_keeps_accepted_collaborator_task_when_owner_is_outside_department(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    _, departments = bind_verified_department_lead(client, monkeypatch)
    task_id = "task_cross_owned_cloud_receipt"
    seed_task_and_review_entry(
        client,
        task_id=task_id,
        owner_id="admin_outside_department",
        owner_name="组织管理员",
        entry_id="entry_cross_owned_cloud_receipt",
    )
    timestamp = "2026-03-12T10:00:00Z"
    cloud_review = {
        "weekLabel": "2026-W11",
        "workItems": [
            {
                "id": f"draft_{task_id}_2026-W11",
                "taskId": task_id,
                "weekLabel": "2026-W11",
                "contentDomain": "work",
                "note": "",
                "taskSnapshot": {
                    "title": task_id,
                    "status": "done",
                    "dueDate": "2026-03-15",
                    "createdAt": timestamp,
                    "ownerId": "admin_outside_department",
                    "ownerName": "组织管理员",
                    "tags": [],
                    "listName": "部门复盘任务",
                    "listColor": "#5B7BFE",
                },
            }
        ],
        "personalItems": [],
    }
    employees = [
        {
            "id": "lead_1",
            "email": "lead@example.com",
            "fullName": "部门负责人",
            "primaryRole": "employee",
            "accountStatus": "approved",
            "membershipStatus": "approved",
            "departmentId": "dept_consult_strategy",
            "departmentName": "咨询策略部",
            "isDepartmentLead": True,
            "visibilityScope": "department",
            "createdAt": timestamp,
        }
    ]

    def canonical_cloud_response(method: str, url: str, **_kwargs) -> FakeCloudResponse:
        assert method == "GET"
        if url.endswith("/api/v1/settings/org-model/profile"):
            return FakeCloudResponse({"departments": departments})
        if url.endswith("/api/v1/employees/directory"):
            return FakeCloudResponse(employees)
        if "/api/v1/reviews/dashboard" in url:
            assert "perspective=department" in url
            assert "departmentId=dept_consult_strategy" in url
            return FakeCloudResponse(cloud_review)
        raise AssertionError(f"unexpected cloud request: {url}")

    monkeypatch.setattr(app_main.httpx, "request", canonical_cloud_response)
    response = client.get(
        "/api/v1/reviews",
        params={
            "weekLabel": "2026-W11",
            "skipAi": "true",
            "perspective": "department",
            "departmentId": "dept_consult_strategy",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["activePerspective"] == "department"
    assert payload["activeDepartmentId"] == "dept_consult_strategy"
    assert [item["taskId"] for item in payload["workItems"]] == [task_id]
    assert payload["personalItems"] == []


def test_cloud_weekly_review_receipt_reuses_canonical_id_in_local_mirror(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    _, departments = bind_verified_department_lead(client, monkeypatch)
    timestamp = "2026-03-12T10:00:00Z"
    canonical_review_id = "review_cloud_stable_identity"
    employees = [
        {
            "id": "lead_1",
            "email": "lead@example.com",
            "fullName": "部门负责人",
            "primaryRole": "employee",
            "accountStatus": "approved",
            "membershipStatus": "approved",
            "departmentId": "dept_consult_strategy",
            "departmentName": "咨询策略部",
            "isDepartmentLead": True,
            "visibilityScope": "department",
            "createdAt": timestamp,
        }
    ]
    cloud_review = {
        "weekLabel": "2026-W11",
        "currentReview": {
            "id": canonical_review_id,
            "userId": "lead_1",
            "userName": "部门负责人",
            "weekLabel": "2026-W11",
            "submittedAt": timestamp,
            "createdAt": timestamp,
            "updatedAt": timestamp,
        },
        "workItems": [],
        "personalItems": [],
    }

    def canonical_cloud_response(method: str, url: str, **_kwargs) -> FakeCloudResponse:
        if method == "POST" and url.endswith("/api/v1/reviews/weekly"):
            return FakeCloudResponse(cloud_review)
        assert method == "GET"
        if url.endswith("/api/v1/settings/org-model/profile"):
            return FakeCloudResponse(
                {
                    "organization": {
                        "organizationId": "org_1",
                        "name": "org_1测试组织",
                        "updatedAt": timestamp,
                    },
                    "departments": [],
                    "updatedAt": timestamp,
                }
            )
        if url.endswith("/api/v1/employees/directory"):
            return FakeCloudResponse(employees)
        raise AssertionError(f"unexpected cloud request: {method} {url}")

    monkeypatch.setattr(app_main.httpx, "request", canonical_cloud_response)
    original_ingest_review_growth = app_main.ingest_review_growth
    growth_ingest_calls = 0

    def count_ingest_review_growth(*args, **kwargs):
        nonlocal growth_ingest_calls
        growth_ingest_calls += 1
        return original_ingest_review_growth(*args, **kwargs)

    monkeypatch.setattr(app_main, "ingest_review_growth", count_ingest_review_growth)
    payload = {
        "weekLabel": "2026-W11",
        "taskEntries": [],
        "workFreeNote": "稳定身份回归记录",
        "personalGrowthNote": "",
        "personalPrivateNote": "",
    }

    first = client.post("/api/v1/reviews/weekly", json=payload)
    second = client.post("/api/v1/reviews/weekly", json=payload)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert growth_ingest_calls == 2

    db = client.app.state.app_state.db
    rows = db.fetchall(
        """
        SELECT id, cloud_id, sync_status
        FROM weekly_reviews
        WHERE user_id = 'lead_1' AND week_label = '2026-W11'
        """
    )
    assert [str(row["id"]) for row in rows] == [canonical_review_id]
    assert str(rows[0]["cloud_id"]) == canonical_review_id
    assert str(rows[0]["sync_status"]) == "synced"
    summary_row = db.fetchone(
        "SELECT summary FROM weekly_reviews WHERE id = ?",
        (canonical_review_id,),
    )
    assert summary_row is not None
    assert str(summary_row["summary"] or "") == ""
    assert int(
        db.scalar(
            "SELECT COUNT(*) FROM weekly_review_versions WHERE review_id = ?",
            (canonical_review_id,),
        )
        or 0
    ) == 1


def test_empty_weekly_review_is_rejected_before_cloud_or_local_write(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    bind_verified_department_lead(client, monkeypatch)
    cloud_called = False

    def unexpected_cloud_request(*_args, **_kwargs) -> FakeCloudResponse:
        nonlocal cloud_called
        cloud_called = True
        raise AssertionError("empty weekly review must fail before any cloud request")

    monkeypatch.setattr(app_main.httpx, "request", unexpected_cloud_request)
    response = client.post(
        "/api/v1/reviews/weekly",
        json={
            "weekLabel": "2026-W11",
            "taskEntries": [],
            "workFreeNote": "",
            "personalGrowthNote": "",
            "personalPrivateNote": "",
        },
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "weekly_review_material_required"
    assert cloud_called is False
    db = client.app.state.app_state.db
    assert int(
        db.scalar(
            "SELECT COUNT(*) FROM weekly_reviews WHERE user_id = 'lead_1' AND week_label = '2026-W11'"
        )
        or 0
    ) == 0
    assert int(
        db.scalar(
            "SELECT COUNT(*) FROM growth_signal_events WHERE review_id != ''"
        )
        or 0
    ) == 0


def seed_task_and_review_entry(
    client: TestClient,
    *,
    task_id: str,
    owner_id: str,
    owner_name: str,
    entry_id: str,
) -> None:
    db = client.app.state.app_state.db
    sandbox_id = get_active_sandbox_id(db)
    workspace_row = db.fetchone("SELECT organization_id FROM sandboxes WHERE id = ?", (sandbox_id,))
    assert workspace_row is not None
    organization_id = str(workspace_row["organization_id"] or "")
    list_id = f"list-review-{organization_id}"
    timestamp = "2026-03-12T10:00:00Z"
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority, list_id,
            creator_id, owner_id, owner_name, ddl, due_date, source_type, tags_json,
            created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, 'done', 'normal', ?,
            'seed_admin', ?, ?, '2026-03-15', '2026-03-15', 'manual', '[]', ?, ?)
        """,
        (task_id, sandbox_id, organization_id, task_id, f"{task_id}说明", list_id, owner_id, owner_name, timestamp, timestamp),
    )
    db.execute(
        """
        INSERT INTO task_collaborators(
            task_id, user_id, full_name, email, order_index, is_owner,
            inbox_status, created_at, updated_at
        ) VALUES(?, ?, ?, '', 0, 1, 'accepted', ?, ?)
        """,
        (task_id, owner_id, owner_name, timestamp, timestamp),
    )
    if owner_id != "lead_1":
        db.execute(
            """
            INSERT INTO task_collaborators(
                task_id, user_id, full_name, email, order_index, is_owner,
                inbox_status, created_at, updated_at
            ) VALUES(?, 'lead_1', '部门负责人', 'lead@example.com', 1, 0,
                'accepted', ?, ?)
            """,
            (task_id, timestamp, timestamp),
        )
    db.execute(
        """
        INSERT OR IGNORE INTO weekly_reviews(
            id, sandbox_id, organization_id, user_id, week_label, operator_id,
            summary, work_free_note, personal_growth_note, personal_private_note,
            created_at, updated_at
        ) VALUES('review_visibility', ?, ?, 'lead_1', '2026-W11', 'lead_1',
            '', '', '', '', ?, ?)
        """,
        (sandbox_id, organization_id, timestamp, timestamp),
    )
    db.execute(
        """
        INSERT INTO weekly_review_task_entries(
            id, organization_id, review_id, task_id, user_id, week_label, content_domain, note,
            structured_note_json, reviewed_at, task_snapshot_json, created_at, updated_at
        ) VALUES(?, ?, 'review_visibility', ?, 'lead_1', '2026-W11', 'work',
            '本周复盘记录', '{}', ?, '{}', ?, ?)
        """,
        (entry_id, organization_id, task_id, timestamp, timestamp, timestamp),
    )


def test_department_lead_only_receives_own_department_summary(tmp_path: Path, monkeypatch):
    client = make_client(tmp_path)
    db = client.app.state.app_state.db

    bind_verified_department_lead(client, monkeypatch)

    # The old Settings-page mutation route was retired when department
    # governance moved to the organization model.  Seed the compatibility
    # snapshot directly so this test continues to exercise the real contract:
    # what a department lead can see from the current review endpoint.
    set_sandbox_setting(
        db,
        get_active_sandbox_id(db),
        "settings.review_governance",
        json.dumps({
            "departments": [
                {
                    "id": "dept_consult_strategy",
                    "name": "咨询策略部",
                    "color": "#5B7BFE",
                    "monthlyDna": "本月重点是把战略判断和客户方案打磨做深。",
                    "leaders": [{"id": "lead_1", "fullName": "部门负责人"}],
                    "members": [
                        {"id": "lead_1", "fullName": "部门负责人"},
                        {"id": "member_1", "fullName": "同事甲"},
                    ],
                },
                {
                    "id": "dept_info_data",
                    "name": "信息数据部",
                    "color": "#10B981",
                    "monthlyDna": "本月重点是把信息处理和数据口径校准下来。",
                    "leaders": [{"id": "lead_2", "fullName": "别的负责人"}],
                    "members": [{"id": "member_2", "fullName": "同事乙"}],
                },
            ],
            "updatedAt": "2026-07-20T00:00:00Z",
        }, ensure_ascii=False),
    )

    task_one_id = "task_strategy"
    task_two_id = "task_data"
    seed_task_and_review_entry(client, task_id=task_one_id, owner_id="member_1", owner_name="同事甲", entry_id="entry_strategy")
    seed_task_and_review_entry(client, task_id=task_two_id, owner_id="member_2", owner_name="同事乙", entry_id="entry_data")

    dashboard = client.get("/api/v1/reviews?weekLabel=2026-W11&skipAi=true")
    assert dashboard.status_code == 200
    payload = dashboard.json()

    assert payload["executiveOrgReport"] is None
    assert payload["simulationBundle"] is None
    assert payload["agentDepartmentDigests"] == []
    assert payload["agentDepartmentPlans"] == []
    assert payload["activePerspective"] == "department"
    assert [item["key"] for item in payload["availablePerspectives"]] == ["department", "mine"]
    assert payload["activeDepartmentId"] == "dept_consult_strategy"
    assert [item["taskId"] for item in payload["workItems"]] == [task_one_id]
    assert payload["departmentReports"] == []


def test_department_lead_can_view_own_agent_execution_tasks_only(tmp_path: Path, monkeypatch):
    client = make_client(tmp_path)
    db = client.app.state.app_state.db

    bind_verified_department_lead(client, monkeypatch)

    # See the first test: verify the current read/authorization contract, not
    # the removed Settings-page write route.
    set_sandbox_setting(
        db,
        get_active_sandbox_id(db),
        "settings.review_governance",
        json.dumps({
            "departments": [
                {
                    "id": "dept_consult_strategy",
                    "name": "咨询策略部",
                    "color": "#5B7BFE",
                    "monthlyDna": "本月重点是把战略判断做深。",
                    "leaders": [{"id": "lead_1", "fullName": "部门负责人"}],
                    "members": [{"id": "lead_1", "fullName": "部门负责人"}],
                },
                {
                    "id": "dept_tech",
                    "name": "科技发展部",
                    "color": "#F59E0B",
                    "monthlyDna": "本月重点是推进系统迭代。",
                    "leaders": [{"id": "lead_2", "fullName": "别的负责人"}],
                    "members": [{"id": "lead_2", "fullName": "别的负责人"}],
                },
            ],
            "updatedAt": "2026-07-20T00:00:00Z",
        }, ensure_ascii=False),
    )

    seed_task_and_review_entry(
        client,
        task_id="task_1",
        owner_id="lead_1",
        owner_name="部门负责人",
        entry_id="entry_agent_source",
    )
    db.execute(
        """
        INSERT INTO activity_logs(id, actor_name, action, entity_type, entity_id, detail_json, created_at)
        VALUES(?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "log_qinghua_1",
            "庆华",
            "task.update",
            "task",
            "task_1",
            json.dumps({"title": "推进战略判断闭环"}, ensure_ascii=False),
            "2026-03-12T10:00:00",
        ),
    )

    response = client.get("/api/v1/tasks/agent-execution?week=2026-W11")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload) >= 1
    assert all(any(tag["name"] == "咨询策略部" for tag in item["tags"]) for item in payload)

    forbidden = client.get("/api/v1/tasks/agent-execution?week=2026-W11&department=科技发展部")
    assert forbidden.status_code == 403
