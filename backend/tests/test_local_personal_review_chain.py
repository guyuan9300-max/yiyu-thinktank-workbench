from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app
from app.services.sandbox_registry import (
    activate_sandbox,
    build_cloud_offline_local_access_marker,
    create_sandbox,
    set_sandbox_setting,
)


def _create_task(
    client: TestClient,
    *,
    list_id: str,
    title: str,
    scope_mode: str,
    owner_id: str = "",
    owner_name: str = "",
) -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": title,
            "desc": f"{title}详情",
            "priority": "normal",
            "listId": list_id,
            "dueDate": "2026-07-17",
            "ddl": "2026-07-17",
            "scopeMode": scope_mode,
            "ownerId": owner_id,
            "ownerName": owner_name,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _save_mixed_draft(client: TestClient, work_task_id: str, personal_task_id: str) -> None:
    response = client.post(
        "/api/v1/reviews/weekly/draft",
        json={
            "weekLabel": "2026-W29",
            "taskEntries": [
                {
                    "taskId": work_task_id,
                    "contentDomain": "personal",
                    "note": "工作任务复盘",
                    "structuredNote": {},
                },
                {
                    "taskId": personal_task_id,
                    "contentDomain": "work",
                    "note": "个人任务复盘",
                    "structuredNote": {},
                },
            ],
        },
    )
    assert response.status_code == 200, response.text


def test_mixed_local_review_uses_task_scope_as_content_domain(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        list_id = client.get("/api/v1/tasks").json()["lists"][0]["id"]
        work_task_id = _create_task(
            client,
            list_id=list_id,
            title="本周工作任务",
            scope_mode="COLLAB_SHARED",
        )
        personal_task_id = _create_task(
            client,
            list_id=list_id,
            title="本周个人任务",
            scope_mode="PERSONAL_ONLY",
        )

        _save_mixed_draft(client, work_task_id, personal_task_id)

        dashboard = client.get(
            "/api/v1/reviews",
            params={"weekLabel": "2026-W29", "skipAi": "true"},
        )
        assert dashboard.status_code == 200, dashboard.text
        payload = dashboard.json()
        stored_draft = client.app.state.app_state.db.fetchone(
            "SELECT payload_json FROM weekly_review_drafts WHERE week_label = ?",
            ("2026-W29",),
        )
        assert stored_draft is not None
        stored_domains = {
            str(row["taskId"]): str(row["contentDomain"])
            for row in json.loads(stored_draft["payload_json"])["taskEntries"]
        }

    assert stored_domains == {work_task_id: "work", personal_task_id: "personal"}
    assert [item["taskId"] for item in payload["workItems"]] == [work_task_id]
    assert [item["taskId"] for item in payload["personalItems"]] == [personal_task_id]
    assert payload["workItems"][0]["contentDomain"] == "work"
    assert payload["personalItems"][0]["contentDomain"] == "personal"
    assert payload["personalAnalysis"] is not None
    assert payload["personalAnalysis"]["scope"] == "personal"
    assert "本周个人任务" not in json.dumps(payload["workItems"], ensure_ascii=False)
    assert "本周工作任务" not in json.dumps(payload["personalItems"], ensure_ascii=False)


def test_personal_task_on_sunday_is_included_only_in_my_growth_review(tmp_path: Path) -> None:
    """ISO 周的结束日（周日）也必须进入本人私密复盘，且不串入工作域。"""
    with TestClient(create_app(tmp_path / "data")) as client:
        list_id = client.get("/api/v1/tasks").json()["lists"][0]["id"]
        created = client.post(
            "/api/v1/tasks",
            json={
                "title": "周日成长复盘边界事项",
                "desc": "验证 2026-W29 的周日边界",
                "priority": "normal",
                "listId": list_id,
                "startDate": "2026-07-19",
                "dueDate": "2026-07-19",
                "scheduledStartAt": "2026-07-19T20:00:00",
                "scheduledEndAt": "2026-07-19T20:45:00",
                "deadlineAt": "2026-07-19T20:45:00",
                "ddl": "2026-07-19",
                "scopeMode": "PERSONAL_ONLY",
            },
        )
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]

        response = client.get(
            "/api/v1/reviews",
            params={"weekLabel": "2026-W29", "skipAi": "true", "perspective": "mine"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()

    assert task_id in {item["taskId"] for item in payload["personalItems"]}
    assert task_id not in {item["taskId"] for item in payload["workItems"]}


def test_personal_items_are_mine_only_across_review_perspectives(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        workspace = create_sandbox(
            db,
            kind="organization",
            name="隔离测试组织",
            cloud_api_url="https://cloud.example.test",
        )
        db.execute(
            """
            UPDATE sandboxes
               SET organization_id = 'org_1', organization_name = '隔离测试组织',
                   cloud_instance_id = 'cloud_1', identity_state = 'verified'
             WHERE id = ?
            """,
            (workspace.id,),
        )
        activate_sandbox(db, workspace.id)
        user_payload = {
            "id": "admin_1",
            "organizationId": "org_1",
            "email": "admin@example.com",
            "fullName": "管理员",
            "primaryRole": "admin",
            "accountStatus": "approved",
            "membershipStatus": "approved",
        }
        serialized_user = json.dumps(user_payload, ensure_ascii=False)
        set_sandbox_setting(db, workspace.id, "cloud_session_user_snapshot", serialized_user)
        set_sandbox_setting(
            db,
            workspace.id,
            "cloud_offline_local_access",
            build_cloud_offline_local_access_marker(
                sandbox_id=workspace.id,
                organization_id="org_1",
                cloud_instance_id="cloud_1",
                cloud_api_url="https://cloud.example.test",
                user_id="admin_1",
            ),
        )
        set_sandbox_setting(
            db,
            workspace.id,
            "settings.review_governance",
            json.dumps(
                {
                    "departments": [
                        {
                            "id": "dept_ops",
                            "name": "运营部",
                            "color": "#5B7BFE",
                            "leaders": [{"id": "admin_1", "fullName": "管理员"}],
                            "members": [{"id": "admin_1", "fullName": "管理员"}],
                        }
                    ],
                    "updatedAt": "2026-07-19T00:00:00Z",
                }
            ),
        )
        list_id = client.get("/api/v1/tasks").json()["lists"][0]["id"]
        work_task_id = _create_task(
            client,
            list_id=list_id,
            title="管理员工作任务",
            scope_mode="COLLAB_SHARED",
            owner_id="admin_1",
            owner_name="管理员",
        )
        personal_task_id = _create_task(
            client,
            list_id=list_id,
            title="管理员个人任务",
            scope_mode="PERSONAL_ONLY",
            owner_id="admin_1",
            owner_name="管理员",
        )
        _save_mixed_draft(client, work_task_id, personal_task_id)

        organization = client.get(
            "/api/v1/reviews",
            params={"weekLabel": "2026-W29", "skipAi": "true", "perspective": "organization"},
        ).json()
        department = client.get(
            "/api/v1/reviews",
            params={
                "weekLabel": "2026-W29",
                "skipAi": "true",
                "perspective": "department",
                "departmentId": "dept_ops",
            },
        ).json()
        mine = client.get(
            "/api/v1/reviews",
            params={"weekLabel": "2026-W29", "skipAi": "true", "perspective": "mine"},
        ).json()
        denied_department = client.get(
            "/api/v1/reviews",
            params={
                "weekLabel": "2026-W29",
                "skipAi": "true",
                "perspective": "department",
                "departmentId": "dept_not_authorized",
            },
        )

    assert organization["activePerspective"] == "organization"
    assert department["activePerspective"] == "department"
    assert mine["activePerspective"] == "mine"
    assert denied_department.status_code == 403
    for team_payload in (organization, department):
        assert team_payload["personalItems"] == []
        assert team_payload["personalAnalysis"] is None
        assert "管理员个人任务" not in json.dumps(team_payload, ensure_ascii=False)
        assert [item["taskId"] for item in team_payload["workItems"]] == [work_task_id]
    assert [item["taskId"] for item in mine["workItems"]] == [work_task_id]
    assert [item["taskId"] for item in mine["personalItems"]] == [personal_task_id]
    assert mine["personalAnalysis"] is not None
    assert mine["personalAnalysis"]["scope"] == "personal"


def test_weekly_drafts_are_isolated_by_authenticated_user_not_device_operator(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        workspace = create_sandbox(
            db,
            kind="organization",
            name="双用户复盘隔离组织",
            cloud_api_url="https://cloud.example.test",
        )
        db.execute(
            """
            UPDATE sandboxes
               SET organization_id = 'org_review', organization_name = '双用户复盘隔离组织',
                   cloud_instance_id = 'cloud_review', identity_state = 'verified'
             WHERE id = ?
            """,
            (workspace.id,),
        )
        activate_sandbox(db, workspace.id)

        def switch_user(user_id: str, full_name: str) -> None:
            payload = json.dumps(
                {
                    "id": user_id,
                    "organizationId": "org_review",
                    "email": f"{user_id}@example.com",
                    "fullName": full_name,
                    "primaryRole": "employee",
                    "accountStatus": "approved",
                    "membershipStatus": "approved",
                },
                ensure_ascii=False,
            )
            set_sandbox_setting(db, workspace.id, "cloud_session_user_snapshot", payload)
            set_sandbox_setting(
                db,
                workspace.id,
                "cloud_offline_local_access",
                build_cloud_offline_local_access_marker(
                    sandbox_id=workspace.id,
                    organization_id="org_review",
                    cloud_instance_id="cloud_review",
                    cloud_api_url="https://cloud.example.test",
                    user_id=user_id,
                ),
            )

        switch_user("user_a", "用户甲")
        response_a = client.post(
            "/api/v1/reviews/weekly/draft",
            json={
                "weekLabel": "2026-W30",
                "workFreeNote": "甲的工作笔记",
                "personalGrowthNote": "甲的成长笔记",
                "personalPrivateNote": "甲的私人笔记",
                "taskEntries": [],
            },
        )
        assert response_a.status_code == 200, response_a.text

        switch_user("user_b", "用户乙")
        before_b = client.get(
            "/api/v1/reviews",
            params={"weekLabel": "2026-W30", "skipAi": "true"},
        )
        assert before_b.status_code == 200, before_b.text
        assert before_b.json()["currentReview"]["userId"] == "user_b"
        assert before_b.json()["currentReview"]["personalPrivateNote"] == ""

        response_b = client.post(
            "/api/v1/reviews/weekly/draft",
            json={
                "weekLabel": "2026-W30",
                "workFreeNote": "乙的工作笔记",
                "personalGrowthNote": "乙的成长笔记",
                "personalPrivateNote": "乙的私人笔记",
                "taskEntries": [],
            },
        )
        assert response_b.status_code == 200, response_b.text

        stored = db.fetchall(
            """
            SELECT user_id, payload_json
              FROM weekly_review_drafts
             WHERE sandbox_id = ? AND week_label = '2026-W30'
             ORDER BY user_id
            """,
            (workspace.id,),
        )
        assert [
            (row["user_id"], json.loads(row["payload_json"])["personalPrivateNote"])
            for row in stored
        ] == [
            ("user_a", "甲的私人笔记"),
            ("user_b", "乙的私人笔记"),
        ]

        switch_user("user_a", "用户甲")
        after_a = client.get(
            "/api/v1/reviews",
            params={"weekLabel": "2026-W30", "skipAi": "true"},
        )
        assert after_a.status_code == 200, after_a.text
        assert after_a.json()["currentReview"]["personalPrivateNote"] == "甲的私人笔记"


def test_simultaneous_weekly_draft_saves_keep_one_authoritative_row(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db

        def save(note: str):
            return client.post(
                "/api/v1/reviews/weekly/draft",
                json={
                    "weekLabel": "2026-W31",
                    "workFreeNote": note,
                    "personalGrowthNote": "",
                    "personalPrivateNote": "",
                    "taskEntries": [],
                },
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(save, ["并发笔记甲", "并发笔记乙"]))

        assert [response.status_code for response in responses] == [200, 200]
        rows = db.fetchall(
            """
            SELECT user_id, payload_json
              FROM weekly_review_drafts
             WHERE sandbox_id = ? AND week_label = '2026-W31'
            """,
            ("sbx_local_default",),
        )
        assert len(rows) == 1
        assert rows[0]["user_id"]
        assert json.loads(rows[0]["payload_json"])["workFreeNote"] in {
            "并发笔记甲",
            "并发笔记乙",
        }
