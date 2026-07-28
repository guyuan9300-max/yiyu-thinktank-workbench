from __future__ import annotations

import json
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as app_main  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services import local_memory  # noqa: E402
from app.services.sandbox_registry import (  # noqa: E402
    get_active_sandbox_id,
    get_sandbox_setting,
)
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def _make_client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)


def _current_review_week_label() -> str:
    iso = datetime.now().isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _create_verified_workspace(
    client: TestClient,
    *,
    user_id: str,
    role: str = "employee",
) -> tuple[str, str]:
    created = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": "事件线回归组织",
            "cloudApiUrl": "https://event-line-review-contract.example.test",
        },
    )
    assert created.status_code == 200, created.text
    sandbox_id = str(created.json()["activeSandboxId"])
    organization_id = "org_event_line_review_contract"
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=organization_id,
        user_id=user_id,
        primary_role=role,
        online=False,
    )
    return sandbox_id, organization_id


def _switch_identity(
    client: TestClient,
    sandbox_id: str,
    organization_id: str,
    *,
    user_id: str,
) -> None:
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=organization_id,
        user_id=user_id,
        online=False,
    )


def _create_client_record(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "权限回归",
            "type": "公益组织",
            "intro": "事件线与周复盘权限回归测试",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_event_line(
    client: TestClient,
    client_id: str,
    *,
    name: str,
    private: bool = False,
) -> str:
    state = client.app.state.app_state
    sandbox_id = get_active_sandbox_id(state.db)
    sandbox = state.db.fetchone(
        "SELECT organization_id FROM sandboxes WHERE id = ?",
        (sandbox_id,),
    )
    assert sandbox is not None
    session = json.loads(
        get_sandbox_setting(
            state.db,
            sandbox_id,
            "cloud_session_user_snapshot",
            "{}",
        )
        or "{}"
    )
    actor_id = str(session.get("id") or "")
    event_line_id = f"event_{uuid4().hex}"
    now = datetime.now().isoformat()
    state.db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, cloud_id, name, kind, status,
            primary_client_id, owner_id, created_by_user_id,
            participant_ids_json, visibility_scope, version, sync_status,
            created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, 'project_line', 'active', ?, ?, ?, '[]', ?,
                 1, 'synced', ?, ?)
        """,
        (
            event_line_id,
            sandbox_id,
            str(sandbox["organization_id"] or ""),
            event_line_id,
            name,
            client_id,
            actor_id,
            actor_id,
            "private" if private else "project_public",
            now,
            now,
        ),
    )
    return event_line_id


def _create_task(
    client: TestClient,
    *,
    title: str,
    client_id: str,
    event_line_id: str | None,
) -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": title,
            "desc": "验证事件线上下文不会跨查看者或跨共享边界串线。",
            "priority": "normal",
            "listId": "",
            "clientId": client_id,
            "eventLineId": event_line_id,
            "dueDate": date.today().isoformat(),
            "sourceType": "manual",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _accept_task_for(client: TestClient, task_id: str, user_id: str) -> None:
    now = "2026-07-19T12:00:00"
    client.app.state.app_state.db.execute(
        """
        INSERT INTO task_collaborators(
            task_id, user_id, full_name, email, order_index, is_owner,
            inbox_status, created_at, updated_at
        ) VALUES(?, ?, ?, '', 1, 0, 'accepted', ?, ?)
        """,
        (task_id, user_id, user_id, now, now),
    )


def test_context_preview_cache_is_partitioned_by_verified_viewer_identity(tmp_path: Path) -> None:
    owner_id = "viewer_cache_owner"
    collaborator_id = "viewer_cache_collaborator"
    with _make_client(tmp_path) as client:
        sandbox_id, organization_id = _create_verified_workspace(client, user_id=owner_id)
        client_id = _create_client_record(client, "身份分区客户")
        private_line_id = _create_event_line(
            client,
            client_id,
            name="PRIVATE_CONTEXT_PREVIEW_CANARY",
            private=True,
        )
        task_id = _create_task(
            client,
            title="两个成员都可见的协作任务",
            client_id=client_id,
            event_line_id=private_line_id,
        )
        _accept_task_for(client, task_id, collaborator_id)

        owner_preview = client.get(f"/api/v1/tasks/{task_id}/context-preview")
        assert owner_preview.status_code == 200, owner_preview.text
        assert owner_preview.json()["contextBundle"]["eventLineId"] == private_line_id
        assert "PRIVATE_CONTEXT_PREVIEW_CANARY" in owner_preview.text

        _switch_identity(
            client,
            sandbox_id,
            organization_id,
            user_id=collaborator_id,
        )
        collaborator_preview = client.get(f"/api/v1/tasks/{task_id}/context-preview")
        assert collaborator_preview.status_code == 200, collaborator_preview.text
        assert "PRIVATE_CONTEXT_PREVIEW_CANARY" not in collaborator_preview.text
        assert collaborator_preview.json()["contextBundle"]["eventLineId"] != private_line_id

        _switch_identity(client, sandbox_id, organization_id, user_id=owner_id)
        owner_preview_again = client.get(f"/api/v1/tasks/{task_id}/context-preview")
        assert owner_preview_again.status_code == 200, owner_preview_again.text
        assert owner_preview_again.json() == owner_preview.json()


def test_personal_weekly_view_keeps_private_line_for_owner_and_participant(tmp_path: Path) -> None:
    owner_id = "personal_review_owner"
    participant_id = "personal_review_participant"
    with _make_client(tmp_path) as client:
        sandbox_id, organization_id = _create_verified_workspace(client, user_id=owner_id)
        client_id = _create_client_record(client, "个人周复盘客户")
        private_line_id = _create_event_line(
            client,
            client_id,
            name="个人视角可读的私密事件线",
            private=True,
        )
        task_id = _create_task(
            client,
            title="私密线上的协作任务",
            client_id=client_id,
            event_line_id=private_line_id,
        )
        _accept_task_for(client, task_id, participant_id)
        client.app.state.app_state.db.execute(
            "UPDATE event_lines SET participant_ids_json = ? WHERE id = ?",
            (json.dumps([participant_id]), private_line_id),
        )

        params = {
            "weekLabel": _current_review_week_label(),
            "skipAi": "true",
            "perspective": "mine",
        }
        owner_review = client.get("/api/v1/reviews", params=params)
        assert owner_review.status_code == 200, owner_review.text
        owner_item = next(item for item in owner_review.json()["workItems"] if item["taskId"] == task_id)
        assert owner_item["taskSnapshot"]["eventLineId"] == private_line_id

        _switch_identity(client, sandbox_id, organization_id, user_id=participant_id)
        participant_review = client.get("/api/v1/reviews", params=params)
        assert participant_review.status_code == 200, participant_review.text
        participant_item = next(
            item for item in participant_review.json()["workItems"] if item["taskId"] == task_id
        )
        assert participant_item["taskSnapshot"]["eventLineId"] == private_line_id


def test_weekly_review_never_guesses_event_line_from_matching_title(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_verified_workspace(client, user_id="no_fuzzy_review_owner")
        client_id = _create_client_record(client, "禁止模糊归线客户")
        bait_line_id = _create_event_line(client, client_id, name="完全相同的诱饵标题")
        unbound_task_id = _create_task(
            client,
            title="完全相同的诱饵标题",
            client_id=client_id,
            event_line_id=None,
        )

        captured_event_line_ids: list[str] = []
        project_write_finished = threading.Event()

        def capture_event_line_write(*args, **kwargs):  # type: ignore[no-untyped-def]
            captured_event_line_ids.append(
                str(args[2] if len(args) > 2 else kwargs.get("event_line_id") or "")
            )

        def capture_project_write(*args, **kwargs):  # type: ignore[no-untyped-def]
            project_write_finished.set()

        monkeypatch.setattr(local_memory, "write_event_line_memory", capture_event_line_write)
        monkeypatch.setattr(local_memory, "write_project_memory", capture_project_write)
        monkeypatch.setattr(app_main, "write_event_line_memory", capture_event_line_write)
        monkeypatch.setattr(app_main, "write_project_memory", capture_project_write)

        submitted = client.post(
            "/api/v1/reviews/weekly",
            json={
                "weekLabel": _current_review_week_label(),
                "workFreeNote": "",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [
                    {
                        "taskId": unbound_task_id,
                        "contentDomain": "work",
                        "note": "这个任务没有事件线编号，即使标题完全相同，也不能猜测归线或污染事件线记忆。",
                    }
                ],
            },
        )
        assert submitted.status_code == 200, submitted.text
        assert project_write_finished.wait(timeout=5), "周复盘项目记忆写回未结束"
        time.sleep(0.05)
        assert bait_line_id not in captured_event_line_ids
        assert captured_event_line_ids == []


def test_weekly_review_shared_memory_uses_only_explicit_public_event_line(
    tmp_path: Path,
    monkeypatch,
) -> None:
    owner_id = "weekly_review_owner"
    participant_id = "weekly_review_participant"
    with _make_client(tmp_path) as client:
        sandbox_id, organization_id = _create_verified_workspace(client, user_id=owner_id)
        client_id = _create_client_record(client, "周复盘权限客户")
        public_line_id = _create_event_line(client, client_id, name="明确公开事件线")
        private_line_id = _create_event_line(
            client,
            client_id,
            name="PRIVATE_WEEKLY_REVIEW_CANARY",
            private=True,
        )
        fuzzy_bait_line_id = _create_event_line(
            client,
            client_id,
            name="标题相同也不能自动归线",
        )

        public_task_id = _create_task(
            client,
            title="明确绑定公开事件线的任务",
            client_id=client_id,
            event_line_id=public_line_id,
        )
        private_task_id = _create_task(
            client,
            title="明确绑定私密事件线的任务",
            client_id=client_id,
            event_line_id=private_line_id,
        )
        unbound_task_id = _create_task(
            client,
            title="标题相同也不能自动归线",
            client_id=client_id,
            event_line_id=None,
        )

        # 私密线不是“永不读取”：owner 和明确 participant 的个人入口均应可读。
        owner_memory = client.get(f"/api/v1/event-lines/{private_line_id}/memory")
        assert owner_memory.status_code == 200, owner_memory.text
        client.app.state.app_state.db.execute(
            "UPDATE event_lines SET participant_ids_json = ? WHERE id = ?",
            (json.dumps([participant_id]), private_line_id),
        )
        _switch_identity(client, sandbox_id, organization_id, user_id=participant_id)
        participant_memory = client.get(f"/api/v1/event-lines/{private_line_id}/memory")
        assert participant_memory.status_code == 200, participant_memory.text
        _switch_identity(client, sandbox_id, organization_id, user_id=owner_id)

        captured_event_line_ids: list[str] = []
        project_write_count = 0
        writes_finished = threading.Event()
        writes_lock = threading.Lock()

        def capture_event_line_write(*args, **kwargs):  # type: ignore[no-untyped-def]
            event_line_id = str(args[2] if len(args) > 2 else kwargs.get("event_line_id") or "")
            with writes_lock:
                captured_event_line_ids.append(event_line_id)

        def capture_project_write(*args, **kwargs):  # type: ignore[no-untyped-def]
            nonlocal project_write_count
            with writes_lock:
                project_write_count += 1
                # A successful submit now emits one post-commit memory
                # projection.  Older code regenerated the dashboard twice and
                # the test waited for three duplicate projection paths.
                if project_write_count >= 1:
                    writes_finished.set()

        monkeypatch.setattr(local_memory, "write_event_line_memory", capture_event_line_write)
        monkeypatch.setattr(local_memory, "write_project_memory", capture_project_write)
        monkeypatch.setattr(app_main, "write_event_line_memory", capture_event_line_write)
        monkeypatch.setattr(app_main, "write_project_memory", capture_project_write)

        note = "本周已经完成关键节点复盘，并补充了下一步、负责人、时间和验证证据。"
        submitted = client.post(
            "/api/v1/reviews/weekly",
            json={
                "weekLabel": _current_review_week_label(),
                "workFreeNote": "",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [
                    {"taskId": public_task_id, "contentDomain": "work", "note": note},
                    {"taskId": private_task_id, "contentDomain": "work", "note": note},
                    {"taskId": unbound_task_id, "contentDomain": "work", "note": note},
                ],
            },
        )
        assert submitted.status_code == 200, submitted.text
        assert writes_finished.wait(timeout=5), "周复盘后台记忆写回未在时限内结束"
        # 提交后的唯一后台投影已经开始，再给事件线写入一个极短收尾窗口。
        time.sleep(0.05)

        assert public_line_id in captured_event_line_ids
        assert private_line_id not in captured_event_line_ids
        assert fuzzy_bait_line_id not in captured_event_line_ids
