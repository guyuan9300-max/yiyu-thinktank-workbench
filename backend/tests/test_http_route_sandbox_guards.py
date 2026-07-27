from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as app_main  # noqa: E402
from app.main import create_app, now_iso  # noqa: E402
from app.services import understanding_builder  # noqa: E402
from app.services.data_center_access import DataCenterAccessContext  # noqa: E402
from app.services.narrative_collector import collect_client_fact_bundle  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def make_client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)


def create_workspace(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={"kind": "organization", "name": name, "cloudApiUrl": f"https://{name}.example.test"},
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org_{name.replace('-', '_')}",
        online=False,
    )
    return sandbox_id


def create_client_record(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "sandbox-guard-test",
            "type": "公益组织",
            "intro": "HTTP direct-id sandbox guard test",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def create_task_record(client: TestClient, title: str, client_id: str | None = None) -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": title,
            "desc": "HTTP direct-id sandbox guard test",
            "priority": "normal",
            "listId": "",
            "clientId": client_id,
            "sourceType": "manual",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def activate_workspace(client: TestClient, sandbox_id: str) -> None:
    response = client.post(f"/api/v1/workspaces/{sandbox_id}/activate")
    assert response.status_code == 200, response.text


def _install_blocking_understanding_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[threading.Event, threading.Event, list[threading.Thread]]:
    build_started = threading.Event()
    release_build = threading.Event()
    workers: list[threading.Thread] = []
    original_build = understanding_builder.build_understanding_basic

    def blocking_build(*args, **kwargs):
        build_started.set()
        if not release_build.wait(timeout=5):
            raise AssertionError("timed out waiting to release understanding builder")
        # Keep the race deterministic and offline while still returning the real
        # UnderstandingSnapshot model consumed by the production cache writer.
        kwargs["ai"] = None
        return original_build(*args, **kwargs)

    def tracking_thread(*args, **kwargs):
        worker = threading.Thread(*args, **kwargs)
        target = kwargs.get("target")
        if getattr(target, "__name__", "") == "_precompute_task_understanding":
            workers.append(worker)
        return worker

    monkeypatch.setattr(understanding_builder, "build_understanding_basic", blocking_build)
    monkeypatch.setattr(app_main, "Thread", tracking_thread)
    return build_started, release_build, workers


@pytest.mark.parametrize("mutation", ["edit", "move"])
def test_slow_task_understanding_does_not_cache_stale_or_moved_task(
    mutation: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with make_client(tmp_path) as client:
        sandbox_a = create_workspace(client, f"understanding-{mutation}-a")
        started, release, workers = _install_blocking_understanding_builder(monkeypatch)
        task_id = create_task_record(client, f"慢理解任务-{mutation}")
        assert started.wait(timeout=5), "background understanding build did not start"
        assert workers, "precompute worker was not captured"
        db = client.app.state.app_state.db

        if mutation == "edit":
            db.execute(
                "UPDATE tasks SET title = ?, updated_at = ? WHERE id = ? AND sandbox_id = ?",
                ("慢理解任务-已编辑", now_iso(), task_id, sandbox_a),
            )
        else:
            sandbox_b = create_workspace(client, "understanding-move-b")
            assert sandbox_b != sandbox_a
            db.execute(
                "UPDATE tasks SET sandbox_id = ?, updated_at = ? WHERE id = ? AND sandbox_id = ?",
                (sandbox_b, now_iso(), task_id, sandbox_a),
            )

        release.set()
        for worker in workers:
            worker.join(timeout=5)
            assert not worker.is_alive(), "understanding precompute worker did not finish"

        assert db.fetchone(
            "SELECT task_id FROM task_understanding_cache WHERE task_id = ?",
            (task_id,),
        ) is None


def test_slow_task_understanding_caches_when_scope_and_content_are_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with make_client(tmp_path) as client:
        create_workspace(client, "understanding-unchanged")
        started, release, workers = _install_blocking_understanding_builder(monkeypatch)
        task_id = create_task_record(client, "慢理解任务-内容未变")
        assert started.wait(timeout=5), "background understanding build did not start"
        assert workers, "precompute worker was not captured"

        release.set()
        for worker in workers:
            worker.join(timeout=5)
            assert not worker.is_alive(), "understanding precompute worker did not finish"

        cached = client.app.state.app_state.db.fetchone(
            "SELECT snapshot_json, task_hash FROM task_understanding_cache WHERE task_id = ?",
            (task_id,),
        )
        assert cached is not None
        assert str(cached["task_hash"])
        assert json.loads(str(cached["snapshot_json"]))["humanBrief"]


def test_task_read_routes_guard_before_cache_or_query(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        sandbox_a = create_workspace(client, "route-read-a")
        client_id = create_client_record(client, "读取域客户 A")
        task_id = create_task_record(client, "读取域任务 A", client_id)
        db = client.app.state.app_state.db
        timestamp = now_iso()
        db.execute(
            """
            INSERT INTO task_understanding_cache(task_id, snapshot_json, task_hash, created_at, updated_at)
            VALUES(?, '{"secret":"sandbox-a-understanding"}', 'scope-test', ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                snapshot_json=excluded.snapshot_json,
                task_hash=excluded.task_hash,
                updated_at=excluded.updated_at
            """,
            (task_id, timestamp, timestamp),
        )
        db.execute(
            """
            INSERT INTO activity_logs(id, actor_name, action, entity_type, entity_id, detail_json, created_at)
            VALUES('activity_route_scope_a', 'A user', 'scope.secret', 'task', ?,
                   '{"secret":"sandbox-a-activity"}', ?)
            """,
            (task_id, timestamp),
        )

        preview = client.get(f"/api/v1/tasks/{task_id}/context-preview")
        assert preview.status_code == 200, preview.text

        sandbox_b = create_workspace(client, "route-read-b")
        assert sandbox_b != sandbox_a

        for suffix in ("understanding", "page-context", "context-preview", "activity"):
            response = client.get(f"/api/v1/tasks/{task_id}/{suffix}")
            assert response.status_code == 404, (suffix, response.status_code, response.text)
            assert "sandbox-a" not in response.text


def test_data_center_rejects_foreign_task_and_contradictory_page_scope_before_kernel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with make_client(tmp_path) as client:
        create_workspace(client, "data-center-scope-a")
        client_a = create_client_record(client, "数据中心客户 A")
        task_a = create_task_record(client, "数据中心任务 A", client_a)
        module_response = client.post(
            f"/api/v1/clients/{client_a}/project-modules",
            json={"name": "TENANT_A_SECRET_MODULE", "description": "A 模块机密"},
        )
        assert module_response.status_code == 200, module_response.text
        module_a = str(module_response.json()["id"])
        flow_response = client.post(
            f"/api/v1/clients/{client_a}/project-flows",
            json={"moduleId": module_a, "name": "TENANT_A_SECRET_FLOW", "steps": ["A 流程机密"]},
        )
        assert flow_response.status_code == 200, flow_response.text
        flow_a = str(flow_response.json()["id"])
        meeting_a = "meeting_data_center_scope_a"
        timestamp = now_iso()
        client.app.state.app_state.db.execute(
            """
            INSERT INTO meetings(id, client_id, title, stage, transcript_text, notes, created_at, updated_at)
            VALUES(?, ?, 'TENANT_A_SECRET_MEETING', 'completed', 'A 会议机密', '', ?, ?)
            """,
            (meeting_a, client_a, timestamp, timestamp),
        )

        create_workspace(client, "data-center-scope-b")
        client_b = create_client_record(client, "数据中心客户 B")

        def forbidden_kernel(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("scope guard must reject before data-center kernel")

        monkeypatch.setattr(app_main, "resolve_data_center_kernel", forbidden_kernel)

        foreign_task = client.post(
            "/api/v1/data-center/resolve",
            json={
                "scope": {
                    "page": "task_detail",
                    "scopeType": "task",
                    "scopeId": task_a,
                    "taskId": task_a,
                    "clientId": client_a,
                },
                "mode": "page_context",
            },
        )
        assert foreign_task.status_code == 404, foreign_task.text
        assert "数据中心任务 A" not in foreign_task.text

        contradictory_scope = client.post(
            "/api/v1/data-center/resolve",
            json={
                "scope": {
                    "page": "task_detail",
                    "scopeType": "client",
                    "scopeId": client_b,
                    "taskId": task_a,
                    "clientId": client_b,
                },
                "mode": "page_context",
            },
        )
        assert contradictory_scope.status_code == 400, contradictory_scope.text
        assert "page and scope type do not match" in contradictory_scope.text

        foreign_page_requests = (
            f"/api/v1/clients/{client_b}/page-context?page=task_detail&taskId={task_a}",
            f"/api/v1/clients/{client_b}/page-context?page=meeting_detail&meetingId={meeting_a}",
            f"/api/v1/clients/{client_b}/page-context?page=project_module_detail&projectModuleId={module_a}",
            f"/api/v1/clients/{client_b}/page-context?page=project_flow_detail&projectFlowId={flow_a}",
            f"/api/v1/meetings/{meeting_a}/page-context",
            f"/api/v1/clients/{client_b}/meetings/{meeting_a}/page-context",
            f"/api/v1/clients/{client_b}/project-modules/{module_a}/page-context",
            f"/api/v1/clients/{client_b}/project-flows/{flow_a}/page-context",
        )
        for path in foreign_page_requests:
            response = client.get(path)
            assert response.status_code == 404, (path, response.status_code, response.text)
            assert "TENANT_A_SECRET" not in response.text
            assert "A 会议机密" not in response.text


def test_data_center_task_context_requires_the_same_viewer_capability_as_task_detail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with make_client(tmp_path) as client:
        create_workspace(client, "data-center-viewer-capability")
        client_id = create_client_record(client, "任务查看权限客户")
        task_id = create_task_record(client, "UNRELATED_TASK_SECRET_OMEGA", client_id)
        orphan_task_id = create_task_record(client, "ORPHAN_TASK_MUST_NOT_JOIN_CLIENT_OMEGA")
        orphan_event_response = client.post(
            "/api/v1/event-lines",
            json={"name": "ORPHAN_EVENT_MUST_NOT_JOIN_CLIENT_OMEGA", "kind": "project_line"},
        )
        assert orphan_event_response.status_code == 200, orphan_event_response.text
        orphan_event_id = str(orphan_event_response.json()["id"])
        db = client.app.state.app_state.db

        # 把测试任务改成同一组织、同一沙箱内的另一组成员任务。这样可以证明
        # 沙箱归属检查本身不够，数据中心还必须执行 readDetail 查看者能力门。
        db.execute(
            "UPDATE tasks SET creator_id = 'other_creator', owner_id = 'other_owner' WHERE id = ?",
            (task_id,),
        )
        db.execute("DELETE FROM task_collaborators WHERE task_id = ?", (task_id,))

        direct = client.get(f"/api/v1/tasks/{task_id}/page-context")
        assert direct.status_code in {403, 404}, direct.text
        assert "UNRELATED_TASK_SECRET_OMEGA" not in direct.text
        orphan_direct = client.get(f"/api/v1/tasks/{orphan_task_id}/page-context")
        assert orphan_direct.status_code == 200, orphan_direct.text
        orphan_event_direct = client.get(f"/api/v1/event-lines/{orphan_event_id}/page-context")
        assert orphan_event_direct.status_code == 200, orphan_event_direct.text

        def forbidden_kernel(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("viewer capability guard must reject before data-center kernel")

        monkeypatch.setattr(app_main, "resolve_data_center_kernel", forbidden_kernel)

        data_center = client.post(
            "/api/v1/data-center/resolve",
            json={
                "scope": {
                    "page": "task_detail",
                    "scopeType": "task",
                    "scopeId": task_id,
                    "taskId": task_id,
                    "clientId": client_id,
                },
                "mode": "page_context",
            },
        )
        assert data_center.status_code in {403, 404}, data_center.text
        assert "UNRELATED_TASK_SECRET_OMEGA" not in data_center.text

        aggregate = client.get(
            f"/api/v1/clients/{client_id}/page-context?page=task_detail&taskId={task_id}",
        )
        assert aggregate.status_code in {403, 404}, aggregate.text
        assert "UNRELATED_TASK_SECRET_OMEGA" not in aggregate.text

        orphan_data_center = client.post(
            "/api/v1/data-center/resolve",
            json={
                "scope": {
                    "page": "task_detail",
                    "scopeType": "task",
                    "scopeId": orphan_task_id,
                    "taskId": orphan_task_id,
                    "clientId": client_id,
                },
                "mode": "page_context",
            },
        )
        assert orphan_data_center.status_code == 404, orphan_data_center.text
        assert "ORPHAN_TASK_MUST_NOT_JOIN_CLIENT_OMEGA" not in orphan_data_center.text

        orphan_aggregate = client.get(
            f"/api/v1/clients/{client_id}/page-context?page=task_detail&taskId={orphan_task_id}",
        )
        assert orphan_aggregate.status_code == 404, orphan_aggregate.text
        assert "ORPHAN_TASK_MUST_NOT_JOIN_CLIENT_OMEGA" not in orphan_aggregate.text

        orphan_event_data_center = client.post(
            "/api/v1/data-center/resolve",
            json={
                "scope": {
                    "page": "event_line_detail",
                    "scopeType": "event_line",
                    "scopeId": orphan_event_id,
                    "eventLineId": orphan_event_id,
                    "clientId": client_id,
                },
                "mode": "page_context",
            },
        )
        assert orphan_event_data_center.status_code == 404, orphan_event_data_center.text
        assert "ORPHAN_EVENT_MUST_NOT_JOIN_CLIENT_OMEGA" not in orphan_event_data_center.text

        orphan_event_aggregate = client.get(
            f"/api/v1/clients/{client_id}/page-context?page=event_line_detail&eventLineId={orphan_event_id}",
        )
        assert orphan_event_aggregate.status_code == 404, orphan_event_aggregate.text
        assert "ORPHAN_EVENT_MUST_NOT_JOIN_CLIENT_OMEGA" not in orphan_event_aggregate.text


def test_event_line_private_visibility_is_shared_by_all_read_and_write_surfaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with make_client(tmp_path) as client:
        create_workspace(client, "event-line-private-visibility")
        client_id = create_client_record(client, "事件线私密权限客户")
        actor_id = "user_org_event_line_private_visibility"

        hidden_response = client.post(
            "/api/v1/event-lines",
            json={
                "name": "PRIVATE_EVENT_SECRET_OMEGA",
                "kind": "project_line",
                "primaryClientId": client_id,
            },
        )
        assert hidden_response.status_code == 200, hidden_response.text
        hidden_id = str(hidden_response.json()["id"])

        owned_response = client.post(
            "/api/v1/event-lines",
            json={
                "name": "当前用户私密事件线",
                "kind": "project_line",
                "visibilityScope": "private",
                "primaryClientId": client_id,
            },
        )
        assert owned_response.status_code == 200, owned_response.text
        owned_id = str(owned_response.json()["id"])
        assert owned_response.json()["ownerId"] == actor_id

        db = client.app.state.app_state.db
        db.execute(
            """
            UPDATE event_lines
            SET visibility_scope = 'private', owner_id = 'other_user',
                participant_ids_json = '[]'
            WHERE id = ?
            """,
            (hidden_id,),
        )

        listed = client.get("/api/v1/event-lines")
        assert listed.status_code == 200, listed.text
        listed_ids = {str(item["id"]) for item in listed.json()}
        assert owned_id in listed_ids
        assert hidden_id not in listed_ids
        assert "PRIVATE_EVENT_SECRET_OMEGA" not in listed.text

        hidden_paths = (
            f"/api/v1/event-lines/{hidden_id}",
            f"/api/v1/event-lines/{hidden_id}/memory",
            f"/api/v1/event-lines/{hidden_id}/context-bundle",
            f"/api/v1/event-lines/{hidden_id}/page-context?prompt=这条事件线现在进展如何",
            f"/api/v1/clients/{client_id}/page-context?page=event_line_detail&eventLineId={hidden_id}&prompt=这条事件线现在进展如何",
        )
        for path in hidden_paths:
            response = client.get(path)
            assert response.status_code == 404, (path, response.status_code, response.text)
            assert "PRIVATE_EVENT_SECRET_OMEGA" not in response.text

        activity_count = db.scalar(
            "SELECT COUNT(*) FROM event_line_activities WHERE event_line_id = ?",
            (hidden_id,),
        )
        note_response = client.post(
            f"/api/v1/event-lines/{hidden_id}/notes",
            json={"text": "unauthorized write"},
        )
        assert note_response.status_code == 404, note_response.text
        assert db.scalar(
            "SELECT COUNT(*) FROM event_line_activities WHERE event_line_id = ?",
            (hidden_id,),
        ) == activity_count

        orphan_owner = client.patch(
            f"/api/v1/event-lines/{owned_id}",
            json={"ownerId": "other_user", "participantIds": []},
        )
        assert orphan_owner.status_code == 403, orphan_owner.text
        assert db.fetchone(
            "SELECT owner_id FROM event_lines WHERE id = ?",
            (owned_id,),
        )["owner_id"] == actor_id

        def forbidden_kernel(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("private event line must be rejected before data-center kernel")

        monkeypatch.setattr(app_main, "resolve_data_center_kernel", forbidden_kernel)
        data_center = client.post(
            "/api/v1/data-center/resolve",
            json={
                "scope": {
                    "page": "event_line_detail",
                    "scopeType": "event_line",
                    "scopeId": hidden_id,
                    "eventLineId": hidden_id,
                    "clientId": client_id,
                },
                "prompt": "这条事件线现在进展如何",
                "mode": "page_context",
                "shadow": False,
            },
        )
        assert data_center.status_code == 404, data_center.text
        assert "PRIVATE_EVENT_SECRET_OMEGA" not in data_center.text

        # 智能导入既会读事件线，也会把解析结果写回数据中心；绑定阶段必须
        # 走同一 contribute 权限门，不能只凭同沙箱放行。
        import_session_count = db.scalar("SELECT COUNT(*) FROM import_story_sessions")
        hidden_import = client.post(
            "/api/v1/smart-import/sessions",
            json={
                "clientId": client_id,
                "projectEventLineId": hidden_id,
                "title": "不得绑定私密事件线",
            },
        )
        assert hidden_import.status_code == 404, hidden_import.text
        assert db.scalar("SELECT COUNT(*) FROM import_story_sessions") == import_session_count

        unbound_import = client.post(
            "/api/v1/smart-import/sessions",
            json={"clientId": client_id, "title": "授权变化测试"},
        )
        assert unbound_import.status_code == 200, unbound_import.text
        import_session_id = str(unbound_import.json()["session"]["id"])
        hidden_bind = client.patch(
            f"/api/v1/smart-import/sessions/{import_session_id}",
            json={"projectEventLineId": hidden_id},
        )
        assert hidden_bind.status_code == 404, hidden_bind.text
        assert not db.fetchone(
            "SELECT project_event_line_id FROM import_story_sessions WHERE id = ?",
            (import_session_id,),
        )["project_event_line_id"]

        # participant 与 owner 使用同一查看合同；补入当前用户后，各读取面恢复可见。
        db.execute(
            "UPDATE event_lines SET participant_ids_json = ? WHERE id = ?",
            (json.dumps([actor_id]), hidden_id),
        )
        participant_detail = client.get(f"/api/v1/event-lines/{hidden_id}")
        assert participant_detail.status_code == 200, participant_detail.text
        participant_context = client.get(
            f"/api/v1/event-lines/{hidden_id}/page-context",
        )
        assert participant_context.status_code == 200, participant_context.text

        bound_import = client.patch(
            f"/api/v1/smart-import/sessions/{import_session_id}",
            json={"projectEventLineId": hidden_id},
        )
        assert bound_import.status_code == 200, bound_import.text
        db.execute(
            "UPDATE event_lines SET participant_ids_json = '[]' WHERE id = ?",
            (hidden_id,),
        )
        from app.services import agent_governance

        def forbidden_governance(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("revoked event-line access must fail before governance side effects")

        monkeypatch.setattr(agent_governance, "check_idempotency", forbidden_governance)
        monkeypatch.setattr(agent_governance, "record_idempotency", forbidden_governance)
        monkeypatch.setattr(agent_governance, "log_agent_run_start", forbidden_governance)
        revoked_commit = client.post(
            f"/api/v1/smart-import/sessions/{import_session_id}/commit",
            headers={"Idempotency-Key": "must-not-be-recorded"},
        )
        assert revoked_commit.status_code == 404, revoked_commit.text
        assert db.fetchone(
            "SELECT status FROM import_story_sessions WHERE id = ?",
            (import_session_id,),
        )["status"] == "drafting"


def test_event_line_progress_context_uses_a_supported_analysis_intent(
    tmp_path: Path,
) -> None:
    with make_client(tmp_path) as client:
        create_workspace(client, "event-line-progress-intent")
        client_id = create_client_record(client, "事件线进展查询客户")
        event_response = client.post(
            "/api/v1/event-lines",
            json={
                "name": "进展查询主线",
                "kind": "project_line",
                "primaryClientId": client_id,
                "summary": "当前处于材料核对阶段",
                "nextStep": "完成理事会材料",
            },
        )
        assert event_response.status_code == 200, event_response.text
        event_id = str(event_response.json()["id"])
        prompt = "这条事件线现在进展如何，下一步是什么？"

        direct = client.get(
            f"/api/v1/event-lines/{event_id}/page-context",
            params={"prompt": prompt},
        )
        assert direct.status_code == 200, direct.text
        assert direct.json()["scopeType"] == "event_line"

        aggregate = client.get(
            f"/api/v1/clients/{client_id}/page-context",
            params={
                "page": "event_line_detail",
                "eventLineId": event_id,
                "prompt": prompt,
            },
        )
        assert aggregate.status_code == 200, aggregate.text
        assert aggregate.json()["scopeId"] == event_id

        data_center = client.post(
            "/api/v1/data-center/resolve",
            json={
                "scope": {
                    "page": "event_line_detail",
                    "scopeType": "event_line",
                    "scopeId": event_id,
                    "eventLineId": event_id,
                    "clientId": client_id,
                },
                "prompt": prompt,
                "mode": "page_context",
                "shadow": False,
            },
        )
        assert data_center.status_code == 200, data_center.text
        assert data_center.json()["pageContext"]["scopeId"] == event_id


def test_task_mutation_routes_fail_closed_before_any_write(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        sandbox_a = create_workspace(client, "route-write-a")
        task_id = create_task_record(client, "写入域任务 A")
        db = client.app.state.app_state.db
        before_task = db.fetchone(
            "SELECT status, progress_status, updated_at FROM tasks WHERE id = ?",
            (task_id,),
        )
        assert before_task is not None
        before_activity_count = db.scalar(
            "SELECT COUNT(*) FROM activity_logs WHERE entity_type = 'task' AND entity_id = ?",
            (task_id,),
        )

        sandbox_b = create_workspace(client, "route-write-b")
        assert sandbox_b != sandbox_a

        requests = (
            ("confirm", None),
            ("reject", {"reason": "foreign reject"}),
            ("complete-with-review", {"reviewNote": "foreign completion"}),
            ("review/approve", None),
            ("review/return", {"reason": "foreign review return"}),
            ("note", {"note": "foreign note"}),
        )
        for suffix, payload in requests:
            response = client.post(f"/api/v1/tasks/{task_id}/{suffix}", json=payload)
            assert response.status_code == 404, (suffix, response.status_code, response.text)

        after_task = db.fetchone(
            "SELECT status, progress_status, updated_at FROM tasks WHERE id = ?",
            (task_id,),
        )
        assert after_task is not None
        assert dict(after_task) == dict(before_task)
        assert db.scalar("SELECT COUNT(*) FROM task_notes WHERE task_id = ?", (task_id,)) == 0
        assert db.scalar(
            "SELECT COUNT(*) FROM activity_logs WHERE entity_type = 'task' AND entity_id = ?",
            (task_id,),
        ) == before_activity_count


def test_delete_attachment_requires_task_in_active_sandbox(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        sandbox_a = create_workspace(client, "route-attachment-a")
        client_id = create_client_record(client, "附件域客户 A")
        task_id = create_task_record(client, "附件域任务 A", client_id)
        state = client.app.state.app_state
        attachment_id = "attachment_route_scope_a"
        attachment_path = state.data_dir / "task-attachments" / task_id / "scope-secret.txt"
        attachment_path.parent.mkdir(parents=True, exist_ok=True)
        attachment_path.write_text("sandbox-a attachment secret", encoding="utf-8")
        state.db.execute(
            """
            INSERT INTO task_attachments(
                id, task_id, client_id, event_line_id, document_id, title,
                path, kind, source, size_bytes, created_at
            ) VALUES(?, ?, ?, NULL, NULL, 'A scope attachment', ?, 'txt', 'manual', ?, ?)
            """,
            (
                attachment_id,
                task_id,
                client_id,
                str(attachment_path),
                attachment_path.stat().st_size,
                now_iso(),
            ),
        )

        sandbox_b = create_workspace(client, "route-attachment-b")
        assert sandbox_b != sandbox_a
        response = client.delete(
            f"/api/v1/tasks/{task_id}/attachments/{attachment_id}",
            params={"syncKnowledge": "false"},
        )

        assert response.status_code == 404, response.text
        assert state.db.fetchone("SELECT id FROM task_attachments WHERE id = ?", (attachment_id,)) is not None
        assert attachment_path.exists()


def test_fact_bundle_and_narrative_cache_use_client_workspace_scope(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with make_client(tmp_path) as client:
        sandbox_a = create_workspace(client, "route-client-a")
        client_a = create_client_record(client, "事实域客户 A")
        task_a = create_task_record(client, "事实域任务 A", client_a)
        db = client.app.state.app_state.db
        timestamp = now_iso()
        narrative = {
            "clientId": client_a,
            "dimensions": [{"dimension": "essence", "narrative": "sandbox-a-narrative-secret"}],
            "generatedAt": timestamp,
        }
        db.execute(
            """
            INSERT INTO client_narrative_local_mirror(
                client_id, generated_at, record_json, source, mirrored_at
            ) VALUES(?, ?, ?, 'local-only', ?)
            """,
            (client_a, timestamp, json.dumps(narrative), timestamp),
        )
        db.execute(
            """
            INSERT INTO client_narrative_source_dependencies(
                client_id, dependency_type, dependency_id,
                authorized_sandbox_id, authorized_organization_id, authorized_at
            ) VALUES(?, 'authorization_snapshot', 'verified', ?, ?, ?)
            """,
            (client_a, sandbox_a, "org_route_client_a", timestamp),
        )
        db.execute(
            """
            INSERT INTO narrative_stale_signals(client_id, marked_at, last_doc_title, reason)
            VALUES(?, ?, 'sandbox-a-document', 'sandbox-a-stale-secret')
            """,
            (client_a, timestamp),
        )

        sandbox_b = create_workspace(client, "route-client-b")
        task_b = create_task_record(client, "跨域伪关联任务 B")
        # Simulate legacy/corrupt data: a task owned by B points at A's client.
        db.execute("UPDATE tasks SET client_id = ? WHERE id = ?", (client_a, task_b))

        activate_workspace(client, sandbox_a)
        fact_response = client.get(f"/api/v1/clients/{client_a}/fact-bundle")
        assert fact_response.status_code == 200, fact_response.text
        fact_task_ids = {str(item["id"]) for item in fact_response.json()["tasks"]}
        assert task_a in fact_task_ids
        assert task_b not in fact_task_ids
        collected_bundle = collect_client_fact_bundle(
            db,
            client_a,
            viewer_user_id="user_org_route_client_a",
            sandbox_id=sandbox_a,
            organization_id="org_route_client_a",
            access_context=DataCenterAccessContext(
                sandbox_id=sandbox_a,
                organization_id="org_route_client_a",
                viewer_user_id="user_org_route_client_a",
            ),
        )
        collected_task_ids = {item.id for item in collected_bundle.tasks}
        # Shared narratives only inherit tasks attached to an explicitly public
        # event line.  The general fact-bundle endpoint above still exposes the
        # viewer-readable unbound task; the shared generator must not persist it.
        assert task_a not in collected_task_ids
        assert task_b not in collected_task_ids
        narrative_response = client.get(f"/api/v1/clients/{client_a}/narrative")
        # A legacy authorization sentinel has neither the complete public-input
        # manifest nor the methodology receipt, so it must fail closed.
        assert narrative_response.status_code == 409, narrative_response.text
        assert "sandbox-a-narrative-secret" not in narrative_response.text
        generated_dimension = {
            "narrative": "sandbox-a-regenerated-secret",
            "confidence": "high",
            "confidenceReason": "scope test",
            "references": [],
            "dataLayerGap": "",
            "openClarifications": [],
            "structuredTodos": [],
        }
        monkeypatch.setattr(
            "app.services.narrative_generator.generate_narrative_dimensions",
            lambda *_args, **_kwargs: ({"essence": generated_dimension}, 0.9, "scope-test"),
        )
        regenerate_response = client.post(
            f"/api/v1/clients/{client_a}/narrative/regenerate",
            json={},
        )
        assert regenerate_response.status_code == 200, regenerate_response.text
        regenerated_mirror = db.fetchone(
            "SELECT record_json, source FROM client_narrative_local_mirror WHERE client_id = ?",
            (client_a,),
        )
        assert regenerated_mirror is not None
        assert regenerated_mirror["source"] == "local-only"
        assert "sandbox-a-regenerated-secret" in regenerated_mirror["record_json"]

        activate_workspace(client, sandbox_b)
        for method, suffix in (
            ("get", "fact-bundle"),
            ("get", "narrative"),
            ("get", "narrative/stale-status"),
            ("post", "narrative/stale-clear"),
        ):
            response = getattr(client, method)(f"/api/v1/clients/{client_a}/{suffix}")
            assert response.status_code == 404, (suffix, response.status_code, response.text)
            assert "sandbox-a" not in response.text
        for suffix, payload in (
            ("narrative/clarifications", {}),
            ("narrative/regenerate", {}),
        ):
            response = client.post(
                f"/api/v1/clients/{client_a}/{suffix}",
                json=payload,
            )
            assert response.status_code == 404, (suffix, response.status_code, response.text)
            assert "sandbox-a" not in response.text
        response = client.get(f"/api/v1/clients/{client_a}/narrative/clarifications")
        assert response.status_code == 404, response.text
        assert "sandbox-a" not in response.text
        assert db.fetchone(
            "SELECT client_id FROM narrative_stale_signals WHERE client_id = ?",
            (client_a,),
        ) is not None
