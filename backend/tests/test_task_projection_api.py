from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as app_main  # noqa: E402
from app.main import create_app, now_iso  # noqa: E402
from app.services.sandbox_registry import (  # noqa: E402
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


def current_operator_id(client: TestClient) -> str:
    db = client.app.state.app_state.db
    configured = str(db.get_setting("current_operator_id", "") or "")
    if configured:
        return configured
    row = db.fetchone("SELECT id FROM operators ORDER BY created_at LIMIT 1")
    assert row is not None
    return str(row["id"])


def insert_task(
    client: TestClient,
    *,
    task_id: str,
    creator_id: str,
    owner_id: str,
    owner_status: str | None,
    collaborator_id: str | None = None,
    collaborator_status: str = "pending",
    task_status: str = "todo",
) -> None:
    db = client.app.state.app_state.db
    timestamp = now_iso()
    sandbox_id = get_active_sandbox_id(db)
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority,
            list_id, creator_id, owner_id, owner_name, ddl, source_type, tags_json,
            created_at, updated_at
        ) VALUES(?, ?, '', ?, '', ?, 'normal', 'list-0', ?, ?, ?, '待确认',
                 'manual', '[]', ?, ?)
        """,
        (
            task_id,
            sandbox_id,
            task_id,
            task_status,
            creator_id,
            owner_id,
            owner_id,
            timestamp,
            timestamp,
        ),
    )
    if owner_status is not None:
        db.execute(
            """
            INSERT INTO task_collaborators(
                task_id, user_id, full_name, email, order_index, is_owner,
                inbox_status, created_at, updated_at
            ) VALUES(?, ?, ?, '', 0, 1, ?, ?, ?)
            """,
            (task_id, owner_id, owner_id, owner_status, timestamp, timestamp),
        )
    if collaborator_id:
        db.execute(
            """
            INSERT INTO task_collaborators(
                task_id, user_id, full_name, email, order_index, is_owner,
                inbox_status, created_at, updated_at
            ) VALUES(?, ?, ?, '', 1, 0, ?, ?, ?)
            """,
            (
                task_id,
                collaborator_id,
                collaborator_id,
                collaborator_status,
                timestamp,
                timestamp,
            ),
        )


def test_task_board_returns_authoritative_projection_and_hides_unrelated_tasks(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    actor_id = current_operator_id(client)
    insert_task(
        client,
        task_id="initiated-pending",
        creator_id=actor_id,
        owner_id="owner-b",
        owner_status="pending",
        collaborator_id="collaborator-c",
    )
    insert_task(
        client,
        task_id="initiated-accepted",
        creator_id=actor_id,
        owner_id="owner-b-accepted",
        owner_status="accepted",
    )
    insert_task(
        client,
        task_id="accepted-owner",
        creator_id="creator-x",
        owner_id=actor_id,
        owner_status="accepted",
    )
    insert_task(
        client,
        task_id="pending-collaborator",
        creator_id="creator-y",
        owner_id="owner-y",
        owner_status="accepted",
        collaborator_id=actor_id,
    )
    insert_task(
        client,
        task_id="unrelated-secret",
        creator_id="creator-z",
        owner_id="owner-z",
        owner_status="accepted",
    )

    response = client.get("/api/v1/tasks")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["taskProjectionPolicyVersion"] == 1
    tasks = {task["id"]: task for task in payload["tasks"]}
    assert "unrelated-secret" not in tasks
    assert set(tasks) >= {
        "initiated-pending",
        "initiated-accepted",
        "accepted-owner",
        "pending-collaborator",
    }

    pending_outbound = tasks["initiated-pending"]
    assert pending_outbound["viewerRoles"] == ["initiator"]
    assert pending_outbound["viewerAssignmentState"] is None
    assert pending_outbound["viewerSurfaces"] == {
        "inboxInbound": False,
        "inboxOutbound": True,
        "delegationHistory": True,
        "taskList": False,
        "calendar": False,
    }

    accepted_outbound = tasks["initiated-accepted"]
    assert accepted_outbound["viewerSurfaces"]["inboxOutbound"] is False
    assert accepted_outbound["viewerSurfaces"]["delegationHistory"] is True
    assert accepted_outbound["viewerSurfaces"]["taskList"] is False
    assert accepted_outbound["viewerSurfaces"]["calendar"] is False

    accepted_owner = tasks["accepted-owner"]
    assert accepted_owner["viewerAssignmentState"] == "accepted"
    assert accepted_owner["viewerSurfaces"]["taskList"] is True
    assert accepted_owner["viewerSurfaces"]["calendar"] is True

    pending_collaborator = tasks["pending-collaborator"]
    assert pending_collaborator["viewerAssignmentState"] == "pending"
    assert pending_collaborator["viewerSurfaces"]["inboxInbound"] is True
    assert pending_collaborator["viewerSurfaces"]["taskList"] is False
    assert pending_collaborator["viewerSurfaces"]["calendar"] is False


def test_weekly_review_mine_reuses_task_list_participation_projection(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    actor_id = current_operator_id(client)
    cases = (
        ("weekly-creator-only", actor_id, "local-draft-user", "pending", None, "pending"),
        ("weekly-accepted-owner", "creator-owner", actor_id, "accepted", None, "pending"),
        ("weekly-pending-collaborator", "creator-pending", "owner-pending", "accepted", actor_id, "pending"),
        ("weekly-accepted-collaborator", "creator-accepted", "owner-accepted", "accepted", actor_id, "accepted"),
    )
    for task_id, creator_id, owner_id, owner_status, collaborator_id, collaborator_status in cases:
        insert_task(
            client,
            task_id=task_id,
            creator_id=creator_id,
            owner_id=owner_id,
            owner_status=owner_status,
            collaborator_id=collaborator_id,
            collaborator_status=collaborator_status,
        )

    db = client.app.state.app_state.db
    db.execute(
        """
        UPDATE tasks
        SET due_date = '2026-07-20', ddl = '2026-07-20'
        WHERE id LIKE 'weekly-%'
        """
    )

    board = client.get("/api/v1/tasks")
    assert board.status_code == 200, board.text
    tasks = {task["id"]: task for task in board.json()["tasks"]}
    assert tasks["weekly-creator-only"]["viewerSurfaces"]["taskList"] is False
    assert tasks["weekly-accepted-owner"]["viewerSurfaces"]["taskList"] is True
    assert tasks["weekly-pending-collaborator"]["viewerSurfaces"]["taskList"] is False
    assert tasks["weekly-accepted-collaborator"]["viewerSurfaces"]["taskList"] is True

    response = client.get(
        "/api/v1/reviews?weekLabel=2026-W30&skipAi=true&perspective=mine"
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    visible_task_ids = {item["taskId"] for item in payload["workItems"]}
    assert "weekly-creator-only" not in visible_task_ids
    assert "weekly-pending-collaborator" not in visible_task_ids
    assert "weekly-accepted-owner" in visible_task_ids
    assert "weekly-accepted-collaborator" in visible_task_ids
    cache_key = payload["weeklyOverviewGenerationStatus"]["cacheKey"]
    assert actor_id in cache_key
    assert "task-projection-v1" in cache_key

    draft = client.post(
        "/api/v1/reviews/weekly/draft",
        json={
            "weekLabel": "2026-W30",
            "taskEntries": [
                {
                    "taskId": "weekly-accepted-collaborator",
                    "contentDomain": "work",
                    "note": "这条旧快照不得在退回协作后复活。",
                }
            ],
        },
    )
    assert draft.status_code == 200, draft.text
    stored_draft = db.fetchone(
        "SELECT payload_json FROM weekly_review_drafts WHERE week_label = ?",
        ("2026-W30",),
    )
    assert stored_draft is not None
    assert {
        item["taskId"]
        for item in json.loads(stored_draft["payload_json"])["taskEntries"]
    } == {"weekly-accepted-collaborator"}
    db.execute(
        """
        UPDATE task_collaborators
        SET inbox_status = 'returned'
        WHERE task_id = 'weekly-accepted-collaborator' AND user_id = ?
        """,
        (actor_id,),
    )

    after_return = client.get(
        "/api/v1/reviews?weekLabel=2026-W30&skipAi=true&perspective=mine"
    )
    assert after_return.status_code == 200, after_return.text
    returned_visible_ids = {
        item["taskId"] for item in after_return.json()["workItems"]
    }
    assert "weekly-accepted-collaborator" not in returned_visible_ids


def test_weekly_review_cloud_task_ids_reuse_local_shadow_projection(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client = make_client(tmp_path)
    db = client.app.state.app_state.db
    actor_id = "cloud-review-user"
    organization_id = "org-weekly-projection"
    workspace = create_sandbox(
        db,
        kind="organization",
        name="周复盘投影测试组织",
        cloud_api_url="http://127.0.0.1:47830",
    )
    db.execute(
        """
        UPDATE sandboxes
        SET organization_id = ?, cloud_instance_id = ?, identity_state = 'verified'
        WHERE id = ?
        """,
        (organization_id, "cloud-weekly-projection", workspace.id),
    )
    session_user = {
        "id": actor_id,
        "organizationId": organization_id,
        "organizationName": "周复盘投影测试组织",
        "email": "weekly-projection@example.test",
        "fullName": "周复盘测试用户",
        "primaryRole": "employee",
        "accountStatus": "approved",
        "membershipStatus": "approved",
    }
    set_sandbox_setting(db, workspace.id, "cloud_access_token", "cloud-review-token")
    set_sandbox_setting(
        db,
        workspace.id,
        "cloud_session_user",
        json.dumps(session_user, ensure_ascii=False),
    )
    set_sandbox_setting(
        db,
        workspace.id,
        "cloud_session_user_snapshot",
        json.dumps(session_user, ensure_ascii=False),
    )
    activated = client.post(f"/api/v1/workspaces/{workspace.id}/activate")
    assert activated.status_code == 200, activated.text

    insert_task(
        client,
        task_id="local-cloud-visible",
        creator_id="cloud-visible-creator",
        owner_id=actor_id,
        owner_status="accepted",
    )
    insert_task(
        client,
        task_id="local-cloud-creator-only",
        creator_id=actor_id,
        owner_id="cloud-other-owner",
        owner_status="pending",
    )
    db.execute(
        "UPDATE tasks SET cloud_id = ? WHERE id = ?",
        ("cloud-visible", "local-cloud-visible"),
    )
    db.execute(
        "UPDATE tasks SET cloud_id = ? WHERE id = ?",
        ("cloud-creator-only", "local-cloud-creator-only"),
    )

    def cloud_item(task_id: str, title: str) -> dict[str, object]:
        return {
            "id": f"entry-{task_id}",
            "taskId": task_id,
            "weekLabel": "2026-W30",
            "contentDomain": "work",
            "taskSnapshot": {
                "title": title,
                "status": "todo",
                "dueDate": "2026-07-20",
                "createdAt": "2026-07-20T09:00:00+08:00",
                "listName": "任务",
                "listColor": "#7c8fa6",
            },
        }

    cloud_payload = {
        "weekLabel": "2026-W30",
        "workItems": [
            cloud_item("cloud-visible", "云端已接受负责人任务"),
            cloud_item("cloud-creator-only", "云端仅发起人任务"),
        ],
    }

    def fake_cloud_request(method: str, url: str, **_kwargs) -> FakeCloudResponse:
        assert method == "GET"
        if "/api/v1/reviews/dashboard" in url:
            return FakeCloudResponse(cloud_payload)
        if url.endswith("/api/v1/settings/org-model/profile"):
            return FakeCloudResponse({})
        if url.endswith("/api/v1/employees/directory"):
            return FakeCloudResponse([])
        raise AssertionError(f"unexpected cloud request: {url}")

    monkeypatch.setattr(app_main.httpx, "request", fake_cloud_request)
    response = client.get(
        "/api/v1/reviews?weekLabel=2026-W30&skipAi=true&perspective=mine"
    )

    assert response.status_code == 200, response.text
    visible_task_ids = {item["taskId"] for item in response.json()["workItems"]}
    assert "cloud-visible" in visible_task_ids
    assert "cloud-creator-only" not in visible_task_ids


def test_backend_health_advertises_task_projection_contract(tmp_path: Path) -> None:
    client = make_client(tmp_path)

    response = client.get("/api/v1/system/health")

    assert response.status_code == 200, response.text
    assert "task-projection-v1" in response.json()["featureFlags"]


def test_local_draft_rejects_unverified_cross_person_delegation(tmp_path: Path) -> None:
    client = make_client(tmp_path)

    response = client.post(
        "/api/v1/tasks",
        json={
            "title": "交给樂樂执行",
            "desc": "发起人不应进入自己的日历",
            "priority": "normal",
            "listId": "list-0",
            "ownerId": "user-lele",
            "ownerName": "樂樂",
            "collaboratorIds": ["user-jiawei"],
        },
    )

    assert response.status_code == 422, response.text
    assert "只能创建由当前本人执行" in response.json()["detail"]
    assert client.app.state.app_state.db.fetchone(
        "SELECT 1 FROM tasks WHERE title = '交给樂樂执行'"
    ) is None


def test_initiator_can_edit_but_cannot_update_execution_progress(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    actor_id = current_operator_id(client)
    insert_task(
        client,
        task_id="initiator-capabilities",
        creator_id=actor_id,
        owner_id="owner-b",
        owner_status="accepted",
    )

    edit_response = client.patch(
        "/api/v1/tasks/initiator-capabilities",
        json={"title": "发起人补充任务说明"},
    )
    progress_response = client.patch(
        "/api/v1/tasks/initiator-capabilities",
        json={"status": "done", "progressStatus": "done"},
    )

    assert edit_response.status_code == 200, edit_response.text
    assert edit_response.json()["title"] == "发起人补充任务说明"
    assert progress_response.status_code == 403, progress_response.text


def test_accepted_executor_can_update_progress_but_cannot_delete_task(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    actor_id = current_operator_id(client)
    insert_task(
        client,
        task_id="executor-capabilities",
        creator_id="creator-x",
        owner_id=actor_id,
        owner_status="accepted",
    )

    progress_response = client.patch(
        "/api/v1/tasks/executor-capabilities",
        json={"status": "doing", "progressStatus": "doing"},
    )
    delete_response = client.delete("/api/v1/tasks/executor-capabilities")

    assert progress_response.status_code == 200, progress_response.text
    assert progress_response.json()["viewerAssignmentState"] == "accepted"
    assert delete_response.status_code == 403, delete_response.text


def test_creator_delete_removes_rebuildable_task_context_projections(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    actor_id = current_operator_id(client)
    task_id = "delete-derived-context"
    insert_task(
        client,
        task_id=task_id,
        creator_id=actor_id,
        owner_id=actor_id,
        owner_status="accepted",
    )
    db = client.app.state.app_state.db
    timestamp = now_iso()
    db.execute(
        """
        INSERT INTO task_context_brief_snapshots(
            id, task_id, brief, should_display, material_pack_hash,
            used_project_signals_json, material_boundary, quality_flags_json,
            generation_model, generation_prompt_version, created_at, updated_at
        ) VALUES(?, ?, ?, 1, 'hash', '[]', '', '[]', 'synthetic', 'v1', ?, ?)
        """,
        ("brief-delete-derived-context", task_id, "contains deleted task context", timestamp, timestamp),
    )
    db.execute(
        """
        INSERT INTO task_understanding_cache(
            task_id, snapshot_json, task_hash, created_at, updated_at
        ) VALUES(?, ?, 'hash', ?, ?)
        """,
        (task_id, '{"whatIsThis":"contains deleted task title"}', timestamp, timestamp),
    )

    response = client.delete(f"/api/v1/tasks/{task_id}")

    assert response.status_code == 200, response.text
    assert response.json() == {"deleted": True}
    assert db.fetchone("SELECT 1 FROM tasks WHERE id = ?", (task_id,)) is None
    assert db.fetchone(
        "SELECT 1 FROM task_context_brief_snapshots WHERE task_id = ?",
        (task_id,),
    ) is None
    assert db.fetchone(
        "SELECT 1 FROM task_understanding_cache WHERE task_id = ?",
        (task_id,),
    ) is None


def test_pending_executor_can_accept_only_once(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    actor_id = current_operator_id(client)
    insert_task(
        client,
        task_id="pending-accept-once",
        creator_id="creator-y",
        owner_id=actor_id,
        owner_status="pending",
    )

    first_response = client.post("/api/v1/tasks/pending-accept-once/confirm")
    second_response = client.post("/api/v1/tasks/pending-accept-once/confirm")

    assert first_response.status_code == 200, first_response.text
    assert first_response.json()["viewerAssignmentState"] == "accepted"
    assert second_response.status_code in {403, 409}, second_response.text


def test_pending_executor_return_preserves_reason_without_rejecting_whole_task(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    actor_id = current_operator_id(client)
    task_id = "pending-return-once"
    insert_task(
        client,
        task_id=task_id,
        creator_id="creator-return",
        owner_id=actor_id,
        owner_status="pending",
    )
    reason = "当前缺少两份授权回执，请补齐后重新发起。"

    first_response = client.post(
        f"/api/v1/tasks/{task_id}/reject",
        json={"reason": reason},
    )
    second_response = client.post(
        f"/api/v1/tasks/{task_id}/reject",
        json={"reason": "不得覆盖第一次理由"},
    )

    assert first_response.status_code == 200, first_response.text
    assert first_response.json()["status"] == "todo"
    assert first_response.json()["viewerAssignmentState"] == "returned"
    assert second_response.status_code in {403, 409}, second_response.text
    db = client.app.state.app_state.db
    row = db.fetchone(
        """
        SELECT tc.inbox_status, tc.return_reason, tc.handled_at, t.status
        FROM task_collaborators tc
        JOIN tasks t ON t.id = tc.task_id
        WHERE tc.task_id = ? AND tc.user_id = ?
        """,
        (task_id, actor_id),
    )
    assert row is not None
    assert str(row["inbox_status"]) == "returned"
    assert str(row["return_reason"]) == reason
    assert str(row["handled_at"] or "")
    assert str(row["status"]) == "todo"


def test_pending_invitation_confirm_return_race_has_one_terminal_winner(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    actor_id = current_operator_id(client)
    task_id = "pending-confirm-return-race"
    insert_task(
        client,
        task_id=task_id,
        creator_id="creator-race",
        owner_id=actor_id,
        owner_status="pending",
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        confirm_future = executor.submit(
            client.post,
            f"/api/v1/tasks/{task_id}/confirm",
        )
        return_future = executor.submit(
            client.post,
            f"/api/v1/tasks/{task_id}/reject",
            json={"reason": "并发退回只允许一个终态获胜"},
        )
        responses = [confirm_future.result(), return_future.result()]

    assert sorted(response.status_code == 200 for response in responses) == [False, True]
    assert all(
        response.status_code in {200, 403, 409}
        for response in responses
    ), [(response.status_code, response.text) for response in responses]
    db = client.app.state.app_state.db
    row = db.fetchone(
        """
        SELECT inbox_status, return_reason, handled_at
        FROM task_collaborators
        WHERE task_id = ? AND user_id = ?
        """,
        (task_id, actor_id),
    )
    assert row is not None
    assert str(row["inbox_status"]) in {"accepted", "returned"}
    assert str(row["handled_at"] or "")
    if str(row["inbox_status"]) == "accepted":
        assert row["return_reason"] is None
    else:
        assert str(row["return_reason"]) == "并发退回只允许一个终态获胜"


def test_unrelated_actor_cannot_read_activity_or_mutate_task(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    insert_task(
        client,
        task_id="unrelated-protected",
        creator_id="creator-z",
        owner_id="owner-z",
        owner_status="accepted",
    )

    activity_response = client.get("/api/v1/tasks/unrelated-protected/activity")
    update_response = client.patch(
        "/api/v1/tasks/unrelated-protected",
        json={"title": "不应成功"},
    )
    delete_response = client.delete("/api/v1/tasks/unrelated-protected")

    assert activity_response.status_code == 404, activity_response.text
    assert update_response.status_code == 404, update_response.text
    assert delete_response.status_code == 404, delete_response.text


def test_task_attachment_routes_use_participant_capabilities(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    actor_id = current_operator_id(client)
    insert_task(
        client,
        task_id="pending-attachment",
        creator_id="creator-pending",
        owner_id=actor_id,
        owner_status="pending",
    )
    insert_task(
        client,
        task_id="accepted-attachment",
        creator_id="creator-accepted",
        owner_id=actor_id,
        owner_status="accepted",
    )
    insert_task(
        client,
        task_id="unrelated-attachment",
        creator_id="creator-secret",
        owner_id="owner-secret",
        owner_status="accepted",
    )

    pending_upload = client.post(
        "/api/v1/tasks/pending-attachment/attachments",
        files={"file": ("pending.txt", b"pending must not upload", "text/plain")},
    )
    unrelated_upload = client.post(
        "/api/v1/tasks/unrelated-attachment/attachments",
        files={"file": ("secret.txt", b"must stay hidden", "text/plain")},
    )
    pending_delete = client.delete(
        "/api/v1/tasks/pending-attachment/attachments/missing-attachment"
    )
    accepted_delete = client.delete(
        "/api/v1/tasks/accepted-attachment/attachments/missing-attachment"
    )

    assert pending_upload.status_code == 403, pending_upload.text
    assert unrelated_upload.status_code == 404, unrelated_upload.text
    assert pending_delete.status_code == 403, pending_delete.text
    # The accepted executor passes capability authorization and reaches the
    # attachment existence check.
    assert accepted_delete.status_code == 404, accepted_delete.text


def test_task_attachment_download_is_hidden_from_unrelated_actor(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    insert_task(
        client,
        task_id="unrelated-attachment-download",
        creator_id="creator-secret",
        owner_id="owner-secret",
        owner_status="accepted",
    )
    db = client.app.state.app_state.db
    timestamp = now_iso()
    sandbox_id = get_active_sandbox_id(db)
    client_id = "client-secret-attachment"
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, color,
            created_at, updated_at
        ) VALUES(?, ?, '秘密客户', '', '', '公益组织', '', 'active',
                 '#5B7BFE', ?, ?)
        """,
        (client_id, sandbox_id, timestamp, timestamp),
    )
    attachment_path = client.app.state.app_state.data_dir / "secret-attachment.txt"
    attachment_path.write_text("secret attachment body", encoding="utf-8")
    db.execute(
        """
        INSERT INTO task_attachments(
            id, task_id, client_id, event_line_id, document_id, title, path,
            kind, source, size_bytes, created_at
        ) VALUES(
            'secret-task-attachment', 'unrelated-attachment-download', ?, NULL,
            NULL, 'secret.txt', ?, 'txt', 'test', ?, ?
        )
        """,
        (client_id, str(attachment_path), attachment_path.stat().st_size, timestamp),
    )

    response = client.get("/api/public/task-attachments/secret-task-attachment")

    assert response.status_code == 404, response.text
    assert "secret attachment body" not in response.text


def test_unrelated_actor_cannot_use_task_detail_subresources(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    insert_task(
        client,
        task_id="unrelated-detail",
        creator_id="creator-secret",
        owner_id="owner-secret",
        owner_status="accepted",
    )

    read_paths = (
        "/api/v1/tasks/unrelated-detail/understanding",
        "/api/v1/tasks/unrelated-detail/page-context",
        "/api/v1/tasks/unrelated-detail/context-preview",
        "/api/v1/tasks/unrelated-detail/smart-brief",
        "/api/v1/tasks/unrelated-detail/context-brief",
        "/api/v1/tasks/unrelated-detail/prep-pack",
        "/api/v1/tasks/unrelated-detail/plan-link",
    )
    for path in read_paths:
        response = client.get(path)
        assert response.status_code == 404, (path, response.status_code, response.text)

    note_response = client.post(
        "/api/v1/tasks/unrelated-detail/note",
        json={"note": "must not be written"},
    )
    assert note_response.status_code == 404, note_response.text
    db = client.app.state.app_state.db
    assert db.scalar(
        "SELECT COUNT(1) FROM task_notes WHERE task_id = ?",
        ("unrelated-detail",),
    ) == 0
