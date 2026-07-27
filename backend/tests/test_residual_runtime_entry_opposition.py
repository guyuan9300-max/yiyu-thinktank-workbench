"""剩余真实前台入口的独立反对审查。

只使用一次性 TestClient 数据目录。普通测试证明当前安全行为；strict xfail
固定已经复现的架构缺口，避免把 HTTP 200 或按钮可点击误当成完整成功。
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app, now_iso
from app.services.file_identity_classifier import FileIdentity
from app.services.sandbox_registry import set_sandbox_setting
from tests.verified_workspace import bind_verified_organization_identity


REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_client(data_dir: Path) -> TestClient:
    return TestClient(create_app(data_dir), raise_server_exceptions=False)


def _create_workspace(
    client: TestClient,
    name: str,
    *,
    user_id: str | None = None,
    primary_role: str = "admin",
) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": name,
            "cloudApiUrl": f"https://{name}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org_{name}",
        user_id=user_id or f"user_{name}",
        primary_role=primary_role,
        online=False,
    )
    return sandbox_id


def _activate_workspace(client: TestClient, sandbox_id: str) -> None:
    response = client.post(f"/api/v1/workspaces/{sandbox_id}/activate")
    assert response.status_code == 200, response.text


def _create_client_record(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "residual-runtime-opposition",
            "type": "公益组织",
            "intro": "一次性反对审查数据",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _insert_chat_pair(client: TestClient, client_id: str, suffix: str) -> tuple[str, str, str]:
    db = client.app.state.app_state.db
    thread_id = f"thread_{suffix}"
    user_id = f"message_user_{suffix}"
    assistant_id = f"message_assistant_{suffix}"
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
        (thread_id, client_id, suffix, "2026-07-20T01:00:00Z", "2026-07-20T01:00:01Z"),
    )
    for message_id, role, created_at in (
        (user_id, "user", "2026-07-20T01:00:00Z"),
        (assistant_id, "assistant", "2026-07-20T01:00:01Z"),
    ):
        db.execute(
            """
            INSERT INTO chat_messages(
                id, thread_id, role, content, evidence_json, status, created_at
            ) VALUES(?, ?, ?, ?, '[]', 'success', ?)
            """,
            (message_id, thread_id, role, f"{role}-{suffix}", created_at),
        )
    db.execute(
        """
        INSERT INTO chat_thread_memory_packs(
            client_id, thread_id, version, context_pack_json, updated_at, created_at
        ) VALUES(?, ?, 'v1', '{"summary":"secret"}', ?, ?)
        """,
        (client_id, thread_id, now_iso(), now_iso()),
    )
    return thread_id, user_id, assistant_id


def _create_smart_import_session(client: TestClient, client_id: str) -> str:
    response = client.post(
        "/api/v1/smart-import/sessions",
        json={"clientId": client_id, "title": "后处理恢复审查"},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["session"]["id"])


def _fake_main_commit(client: TestClient, session_id: str):
    def _commit(*_args, **_kwargs):
        db = client.app.state.app_state.db
        db.execute(
            "UPDATE import_story_sessions SET status='imported', imported_at=?, updated_at=? WHERE id=?",
            (now_iso(), now_iso(), session_id),
        )
        return {
            "entities_created": 0,
            "atomic_facts_created": 0,
            "commitments_created": 0,
            "risk_signals_created": 0,
            "events_created": 0,
            "documents_created": 1,
            "errors": [],
            "ingest_job_id": "",
            "ingest_pending_count": 1,
        }

    return _commit


def test_renderer_really_reaches_all_three_runtime_entries() -> None:
    api_source = (REPO_ROOT / "src/renderer/lib/api.ts").read_text(encoding="utf-8")
    app_source = (REPO_ROOT / "src/renderer/App.tsx").read_text(encoding="utf-8")
    smart_modal = (
        REPO_ROOT / "src/renderer/components/smart_file_import/SmartFileImportModal.tsx"
    ).read_text(encoding="utf-8")

    assert "deleteClientChatMessagePair(currentClientId, message.id)" in app_source
    assert "workspace/chat/messages/${messageId}" in api_source
    assert "await createTaskTag(" in app_source
    assert "await updateTaskTag(" in app_source
    assert "await deleteTaskTag(" in app_source
    assert "'/api/v1/task-tags'" in api_source
    assert "await commitSmartImportSession(sessionState.session.id)" in smart_modal
    assert "smart-import/sessions/${sessionId}/commit" in api_source


def test_chat_pair_delete_removes_pair_memory_pack_and_replays_safely(tmp_path: Path) -> None:
    with _make_client(tmp_path / "chat-safe") as client:
        _create_workspace(client, "chat-safe")
        client_id = _create_client_record(client, "聊天安全客户")
        thread_id, user_id, assistant_id = _insert_chat_pair(client, client_id, "safe")

        response = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert response.status_code == 200, response.text
        assert set(response.json()["deletedIds"]) == {user_id, assistant_id}
        assert response.json()["threadDeleted"] is True

        db = client.app.state.app_state.db
        assert db.scalar("SELECT COUNT(*) FROM chat_messages WHERE thread_id=?", (thread_id,)) == 0
        assert db.scalar("SELECT COUNT(*) FROM chat_thread_memory_packs WHERE thread_id=?", (thread_id,)) == 0
        assert db.scalar("SELECT COUNT(*) FROM chat_threads WHERE id=?", (thread_id,)) == 0

        replay = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["alreadyDeleted"] is True


def test_chat_pair_delete_fails_closed_after_workspace_switch(tmp_path: Path) -> None:
    with _make_client(tmp_path / "chat-cross-sandbox") as client:
        _create_workspace(client, "chat-a")
        client_a = _create_client_record(client, "聊天客户 A")
        thread_id, user_id, _ = _insert_chat_pair(client, client_a, "cross-sandbox")
        _create_workspace(client, "chat-b")

        response = client.delete(
            f"/api/v1/clients/{client_a}/workspace/chat/messages/{user_id}"
        )
        assert response.status_code == 404
        db = client.app.state.app_state.db
        assert db.scalar("SELECT COUNT(*) FROM chat_messages WHERE thread_id=?", (thread_id,)) == 2
        assert db.scalar("SELECT COUNT(*) FROM chat_thread_memory_packs WHERE thread_id=?", (thread_id,)) == 1


def test_revoked_actor_cannot_delete_chat_pair(tmp_path: Path) -> None:
    with _make_client(tmp_path / "chat-revoked-actor") as client:
        sandbox_id = _create_workspace(client, "chat-revoked", user_id="actor_revoked")
        client_id = _create_client_record(client, "撤权后的聊天客户")
        thread_id, user_id, _ = _insert_chat_pair(client, client_id, "revoked-actor")
        revoked_user = {
            "id": "actor_revoked",
            "organizationId": "org_chat-revoked",
            "organizationName": "撤权组织",
            "email": "actor_revoked@example.test",
            "fullName": "已撤权成员",
            "primaryRole": "employee",
            "accountStatus": "approved",
            "membershipStatus": "revoked",
        }
        serialized = json.dumps(revoked_user, ensure_ascii=False)
        db = client.app.state.app_state.db
        set_sandbox_setting(db, sandbox_id, "cloud_session_user", serialized)
        set_sandbox_setting(db, sandbox_id, "cloud_session_user_snapshot", serialized)

        response = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert response.status_code in {401, 403}
        assert int(
            db.scalar("SELECT COUNT(*) FROM chat_messages WHERE thread_id=?", (thread_id,)) or 0
        ) == 2


def test_chat_stale_message_id_from_another_client_is_not_reported_as_deleted(tmp_path: Path) -> None:
    with _make_client(tmp_path / "chat-stale-id") as client:
        _create_workspace(client, "chat-stale")
        client_a = _create_client_record(client, "聊天客户 A")
        client_b = _create_client_record(client, "聊天客户 B")
        thread_id, user_id, _ = _insert_chat_pair(client, client_b, "stale-id")

        response = client.delete(
            f"/api/v1/clients/{client_a}/workspace/chat/messages/{user_id}"
        )
        assert response.status_code in {404, 409}
        assert client.app.state.app_state.db.scalar(
            "SELECT COUNT(*) FROM chat_messages WHERE thread_id=?", (thread_id,)
        ) == 2


def test_chat_pair_delete_rolls_back_every_side_effect_on_memory_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path / "chat-atomic") as client:
        _create_workspace(client, "chat-atomic")
        client_id = _create_client_record(client, "聊天事务客户")
        thread_id, user_id, _ = _insert_chat_pair(client, client_id, "atomic")
        db = client.app.state.app_state.db
        original_execute = db.execute

        def _fail_memory_delete(query: str, params: tuple = ()) -> None:
            if "DELETE FROM chat_thread_memory_packs" in query:
                raise RuntimeError("injected memory-pack delete failure")
            original_execute(query, params)

        monkeypatch.setattr(db, "execute", _fail_memory_delete)
        response = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert response.status_code >= 500
        assert db.scalar("SELECT COUNT(*) FROM chat_messages WHERE thread_id=?", (thread_id,)) == 2
        assert db.scalar("SELECT COUNT(*) FROM chat_thread_memory_packs WHERE thread_id=?", (thread_id,)) == 1
        assert db.scalar("SELECT COUNT(*) FROM chat_threads WHERE id=?", (thread_id,)) == 1


def test_task_tag_duplicate_and_cross_workspace_direct_id_are_safe(tmp_path: Path) -> None:
    with _make_client(tmp_path / "tag-safe") as client:
        sandbox_a = _create_workspace(client, "tag-safe-a")
        first = client.post(
            "/api/v1/task-tags",
            json={"name": "待跟进", "scope": "org", "color": "#5B7BFE"},
        )
        second = client.post(
            "/api/v1/task-tags",
            json={"name": "待跟进", "scope": "org", "color": "#22C55E"},
        )
        assert first.status_code == second.status_code == 200
        assert first.json()["id"] == second.json()["id"]
        tag_id = str(first.json()["id"])

        sandbox_b = _create_workspace(client, "tag-safe-b")
        assert sandbox_b != sandbox_a
        patch = client.patch(
            f"/api/v1/task-tags/{tag_id}",
            json={"name": "越界修改", "scope": "org", "color": "#000000"},
        )
        delete = client.delete(f"/api/v1/task-tags/{tag_id}")
        assert patch.status_code == delete.status_code == 404
        _activate_workspace(client, sandbox_a)
        assert any(item["id"] == tag_id for item in client.get("/api/v1/task-tags").json()["tags"])


def test_task_creation_persists_selected_reachable_tag(tmp_path: Path) -> None:
    with _make_client(tmp_path / "tag-task-link") as client:
        _create_workspace(client, "tag-task-link")
        tag = client.post(
            "/api/v1/task-tags",
            json={"name": "必须进入任务", "scope": "org", "color": "#5B7BFE"},
        )
        assert tag.status_code == 200, tag.text
        tag_id = str(tag.json()["id"])
        task = client.post(
            "/api/v1/tasks",
            json={
                "title": "标签完整逻辑",
                "desc": "前台选择标签后必须形成可读取事实",
                "priority": "normal",
                "listId": "",
                "sourceType": "manual",
                "tagIds": [tag_id],
            },
        )
        assert task.status_code == 200, task.text
        task_id = str(task.json()["id"])
        row = client.app.state.app_state.db.fetchone(
            "SELECT tag_ids_json FROM tasks WHERE id=?", (task_id,)
        )
        assert row is not None
        assert json.loads(str(row["tag_ids_json"] or "[]")) == [tag_id]


def test_task_tag_duplicate_is_safe_under_concurrent_create(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path / "tag-concurrent") as client:
        _create_workspace(client, "tag-concurrent")
        db = client.app.state.app_state.db
        original_fetchone = db.fetchone
        barrier = threading.Barrier(2)

        def _barrier_after_duplicate_read(query: str, params: tuple = ()):
            row = original_fetchone(query, params)
            if "FROM task_tags" in query and "WHERE name = ?" in query:
                barrier.wait(timeout=5)
            return row

        monkeypatch.setattr(db, "fetchone", _barrier_after_duplicate_read)

        def _create() -> tuple[int, str]:
            response = client.post(
                "/api/v1/task-tags",
                json={"name": "并发同名", "scope": "org", "color": "#5B7BFE"},
            )
            return response.status_code, str(response.json().get("id", ""))

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: _create(), range(2)))

        assert all(status == 200 for status, _ in results)
        assert len({tag_id for _, tag_id in results}) == 1
        assert int(
            db.scalar("SELECT COUNT(*) FROM task_tags WHERE name='并发同名'") or 0
        ) == 1


def test_employee_cannot_create_public_task_tag_via_reachable_api(tmp_path: Path) -> None:
    with _make_client(tmp_path / "tag-role") as client:
        _create_workspace(client, "tag-role", user_id="employee_a", primary_role="employee")
        response = client.post(
            "/api/v1/task-tags",
            json={"name": "未授权公共标签", "scope": "org", "color": "#5B7BFE"},
        )
        assert response.status_code == 403
        assert client.app.state.app_state.db.scalar(
            "SELECT COUNT(*) FROM task_tags WHERE name='未授权公共标签'"
        ) == 0


def test_second_actor_cannot_mutate_first_actors_personal_task_tag(tmp_path: Path) -> None:
    with _make_client(tmp_path / "tag-actor") as client:
        sandbox_id = _create_workspace(
            client,
            "tag-actor",
            user_id="employee_a",
            primary_role="employee",
        )
        created = client.post(
            "/api/v1/task-tags",
            json={"name": "甲的个人标签", "scope": "self", "color": "#9CA3AF"},
        )
        assert created.status_code == 200, created.text
        tag_id = str(created.json()["id"])

        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id="org_tag-actor",
            user_id="employee_b",
            primary_role="employee",
            online=False,
        )
        response = client.patch(
            f"/api/v1/task-tags/{tag_id}",
            json={"name": "乙越权改名", "scope": "self", "color": "#000000"},
        )
        assert response.status_code in {403, 404}
        row = client.app.state.app_state.db.fetchone("SELECT name FROM task_tags WHERE id=?", (tag_id,))
        assert row is not None and str(row["name"]) == "甲的个人标签"


def test_task_tag_delete_converges_references_in_related_tasks(tmp_path: Path) -> None:
    with _make_client(tmp_path / "tag-delete") as client:
        _create_workspace(client, "tag-delete")
        tag = client.post(
            "/api/v1/task-tags",
            json={"name": "待删除标签", "scope": "org", "color": "#5B7BFE"},
        )
        assert tag.status_code == 200, tag.text
        tag_id = str(tag.json()["id"])
        task = client.post(
            "/api/v1/tasks",
            json={
                "title": "引用标签的任务",
                "desc": "验证标签删除的完整副作用",
                "priority": "normal",
                "listId": "",
                "sourceType": "manual",
                "tagIds": [tag_id],
            },
        )
        assert task.status_code == 200, task.text
        task_id = str(task.json()["id"])
        db = client.app.state.app_state.db
        db.execute(
            "UPDATE tasks SET tag_ids_json=?, tags_json=? WHERE id=?",
            (json.dumps([tag_id]), json.dumps(["待删除标签"], ensure_ascii=False), task_id),
        )
        before = db.fetchone("SELECT tag_ids_json FROM tasks WHERE id=?", (task_id,))
        assert before is not None
        assert json.loads(str(before["tag_ids_json"])) == [tag_id]

        deleted = client.delete(f"/api/v1/task-tags/{tag_id}")
        assert deleted.status_code == 200, deleted.text
        row = db.fetchone("SELECT tag_ids_json FROM tasks WHERE id=?", (task_id,))
        assert row is not None
        assert json.loads(str(row["tag_ids_json"] or "[]")) == []


def test_smart_import_postprocess_failure_is_durable_and_retried_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "smart-restart"
    with _make_client(data_dir) as client:
        _create_workspace(client, "smart-restart")
        client_id = _create_client_record(client, "智能导入恢复客户")
        session_id = _create_smart_import_session(client, client_id)
        monkeypatch.setattr(
            "app.services.smart_file_import.commit_session",
            _fake_main_commit(client, session_id),
        )

        response = client.post(
            f"/api/v1/smart-import/sessions/{session_id}/commit",
            headers={"Idempotency-Key": "postprocess-restart"},
        )
        assert response.status_code == 200, response.text
        frontend_claimed_complete = response.json().get("ok") is True

    with _make_client(data_dir) as restarted:
        replay = restarted.post(
            f"/api/v1/smart-import/sessions/{session_id}/commit",
            headers={"Idempotency-Key": "postprocess-restart"},
        )
        db = restarted.app.state.app_state.db
        identity_count = int(db.scalar("SELECT COUNT(*) FROM file_identities") or 0)
        retry_count = int(
            db.scalar(
                """
                SELECT COUNT(*) FROM knowledge_jobs
                WHERE job_type IN ('file_identity', 'contract_structure', 'smart_import_postprocess')
                  AND payload_json LIKE ?
                """,
                (f"%{session_id}%",),
            )
            or 0
        )
        assert replay.status_code in {200, 202}
        assert (not frontend_claimed_complete) and (identity_count > 0 or retry_count > 0)


def test_smart_import_contract_postprocess_does_not_leave_partial_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path / "smart-partial") as client:
        _create_workspace(client, "smart-partial")
        client_id = _create_client_record(client, "智能导入合同客户")
        session_id = _create_smart_import_session(client, client_id)
        db = client.app.state.app_state.db
        db.execute("ALTER TABLE v2_documents ADD COLUMN title TEXT")
        db.execute("ALTER TABLE v2_documents ADD COLUMN import_session_id TEXT")
        timestamp = now_iso()
        db.execute(
            """
            INSERT INTO documents(
                id, client_id, folder_id, title, path, original_source_path,
                kind, source, excerpt, tags_json, created_at
            ) VALUES('legacy_contract_doc', ?, NULL, '测试合同.pdf', '/tmp/contract.pdf',
                     '/tmp/contract.pdf', 'pdf', 'smart_import', '甲乙双方合同', '[]', ?)
            """,
            (client_id, timestamp),
        )
        db.execute(
            """
            INSERT INTO v2_documents(
                id, client_id, document_id, original_path, managed_path, file_name,
                kind, imported_at, updated_at, title, import_session_id
            ) VALUES('v2_contract_doc', ?, 'legacy_contract_doc', '/tmp/contract.pdf',
                     '/tmp/contract.pdf', '测试合同.pdf', 'pdf', ?, ?, '测试合同.pdf', ?)
            """,
            (client_id, timestamp, timestamp, session_id),
        )
        db.execute(
            """
            INSERT INTO v2_sections(id, v2_document_id, section_index, title, content, created_at)
            VALUES('section_contract', 'v2_contract_doc', 0, '合同', '甲方A，乙方B。', ?)
            """,
            (timestamp,),
        )
        db.execute(
            """
            INSERT INTO v2_chunks(
                id, v2_document_id, v2_section_id, chunk_index, content, created_at
            ) VALUES('chunk_contract', 'v2_contract_doc', 'section_contract', 0, '甲方A，乙方B。', ?)
            """,
            (timestamp,),
        )
        monkeypatch.setattr(
            "app.services.smart_file_import.commit_session",
            _fake_main_commit(client, session_id),
        )
        monkeypatch.setattr(
            "app.services.file_identity_classifier.classify_file_identity",
            lambda *_args, **_kwargs: FileIdentity(
                file_name="测试合同.pdf",
                file_type="contract",
                confidence=1.0,
            ),
        )
        monkeypatch.setattr(
            "app.services.file_identity_classifier.record_contract_structure",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("injected contract structure failure")
            ),
        )

        response = client.post(f"/api/v1/smart-import/sessions/{session_id}/commit")
        identity_count = int(db.scalar("SELECT COUNT(*) FROM file_identities") or 0)
        contract_count = int(db.scalar("SELECT COUNT(*) FROM contract_structures") or 0)
        retry_count = int(
            db.scalar(
                "SELECT COUNT(*) FROM knowledge_jobs WHERE job_type='smart_import_postprocess'"
            )
            or 0
        )
        assert response.status_code >= 500 or response.json().get("ok") is not True
        assert (identity_count, contract_count, retry_count) in {(0, 0, 0), (1, 0, 1)}
