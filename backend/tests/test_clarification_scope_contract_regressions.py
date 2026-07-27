from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.chat_message_reverse_ingester import ingest_chat_message
from app.services.clarification_queue_writer import write_cross_source_candidate
from app.services.sandbox_registry import get_active_sandbox_id
from tests.verified_workspace import bind_verified_organization_identity


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _create_workspace(client: TestClient, name: str, *, user_id: str) -> str:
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
        organization_id=f"org-{name}",
        organization_name=name,
        cloud_instance_id=f"cli-{name}",
        user_id=user_id,
        full_name=f"测试用户 {user_id}",
        access_token=f"token-{name}",
        primary_role="employee",
        online=False,
    )
    return sandbox_id


def _create_client(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "澄清权限回归测试",
            "type": "公益组织",
            "intro": "只存在于临时测试数据库",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_private_event_line(client: TestClient, client_id: str) -> str:
    response = client.post(
        "/api/v1/event-lines",
        json={
            "name": "仅创建者可见的澄清测试事件线",
            "kind": "project_line",
            "visibilityScope": "private",
            "primaryClientId": client_id,
            "summary": "用于证明回答时必须重新校验当前回答者",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_task(client: TestClient, client_id: str) -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": "澄清作用域任务",
            "desc": "验证任务能力门禁与事实写回",
            "priority": "normal",
            "listId": "",
            "clientId": client_id,
            "sourceType": "manual",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _seed_clarification(
    client: TestClient,
    *,
    clarification_id: str,
    scope_type: str,
    scope_id: str,
    write_scope_json: str,
    producer_context_json: str = "{}",
    created_by_user_id: str = "test-seeder",
) -> None:
    timestamp = _now_iso()
    db = client.app.state.app_state.db
    sandbox_id = get_active_sandbox_id(db)
    sandbox_row = db.fetchone("SELECT organization_id FROM sandboxes WHERE id = ?", (sandbox_id,))
    assert sandbox_row is not None
    organization_id = str(sandbox_row["organization_id"] or "")
    db.execute(
        """
        INSERT INTO clarification_records(
            id, sandbox_id, organization_id, scope_type, scope_id, slot_key,
            question, status, answer_text, write_scope_json,
            producer_context_json, write_target_schema_version,
            resolved_fact_ids_json, created_by_user_id, record_version, reusable,
            created_at, answered_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, 'scope_contract', '请确认该信息', 'pending', NULL,
                 ?, ?, 1, '[]', ?, 1, 1, ?, NULL, ?)
        """,
        (
            clarification_id,
            sandbox_id,
            organization_id,
            scope_type,
            scope_id,
            write_scope_json,
            producer_context_json,
            created_by_user_id,
            timestamp,
            timestamp,
        ),
    )


def _clarification_fact_count(client: TestClient, scope_type: str, scope_id: str) -> int:
    return int(
        client.app.state.app_state.db.scalar(
            """
            SELECT COUNT(1)
            FROM memory_facts
            WHERE scope_type = ? AND scope_id = ? AND source_type = 'clarification'
            """,
            (scope_type, scope_id),
        )
        or 0
    )


def test_cross_sandbox_event_line_clarification_create_is_rejected_without_writing(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-a", user_id="owner-a")
        client_a_id = _create_client(client, "空间 A 客户")
        event_line_a_id = _create_private_event_line(client, client_a_id)
        _create_workspace(client, "clarification-b", user_id="owner-b")

        db = client.app.state.app_state.db
        before = int(db.scalar("SELECT COUNT(1) FROM clarification_records") or 0)
        response = client.post(
            "/api/v1/clarifications",
            json={
                "scopeType": "event_line",
                "scopeId": event_line_a_id,
                "slotKey": "cross_sandbox",
                "question": "这个问题不应跨空间创建",
            },
        )
        after = int(db.scalar("SELECT COUNT(1) FROM clarification_records") or 0)

        assert (response.status_code, after - before) == (404, 0)


def test_private_event_line_answer_rechecks_actor_and_has_zero_side_effects(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id = _create_workspace(client, "clarification-actor", user_id="owner-a")
        client_id = _create_client(client, "私密事件线客户")
        event_line_id = _create_private_event_line(client, client_id)
        created = client.post(
            "/api/v1/clarifications",
            json={
                "scopeType": "event_line",
                "scopeId": event_line_id,
                "slotKey": "private_fact",
                "question": "只有有权参与该事件线的人才能回答",
            },
        )
        assert created.status_code == 200, created.text
        clarification_id = str(created.json()["id"])

        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id="org-clarification-actor",
            organization_name="clarification-actor",
            cloud_instance_id="cli-clarification-actor",
            user_id="unrelated-user",
            full_name="无权查看者",
            access_token="token-clarification-actor",
            primary_role="employee",
            online=False,
        )

        db = client.app.state.app_state.db
        fact_count_before = _clarification_fact_count(client, "event_line", event_line_id)
        snapshot_count_before = int(
            db.scalar(
                "SELECT COUNT(1) FROM event_line_memory_snapshots WHERE event_line_id = ?",
                (event_line_id,),
            )
            or 0
        )
        response = client.post(
            f"/api/v1/clarifications/{clarification_id}/answer",
            json={"answer": "无权查看者伪造的事实"},
        )
        row = db.fetchone(
            "SELECT status, answer_text FROM clarification_records WHERE id = ?",
            (clarification_id,),
        )
        fact_count_after = _clarification_fact_count(client, "event_line", event_line_id)
        snapshot_count_after = int(
            db.scalar(
                "SELECT COUNT(1) FROM event_line_memory_snapshots WHERE event_line_id = ?",
                (event_line_id,),
            )
            or 0
        )

        assert row is not None
        assert (
            response.status_code,
            str(row["status"]),
            row["answer_text"],
            fact_count_after - fact_count_before,
            snapshot_count_after - snapshot_count_before,
        ) == (404, "pending", None, 0, 0)


def test_answer_rejects_cross_sandbox_write_target_atomically(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-target-a", user_id="owner-a")
        client_a_id = _create_client(client, "目标空间 A 客户")
        _create_workspace(client, "clarification-target-b", user_id="owner-b")
        client_b_id = _create_client(client, "来源空间 B 客户")
        clarification_id = "clar_cross_sandbox_target"
        _seed_clarification(
            client,
            clarification_id=clarification_id,
            scope_type="client",
            scope_id=client_b_id,
            write_scope_json=f'["client:{client_a_id}"]',
        )

        db = client.app.state.app_state.db
        before = _clarification_fact_count(client, "client", client_a_id)
        response = client.post(
            f"/api/v1/clarifications/{clarification_id}/answer",
            json={"answer": "不得写入另一个工作空间"},
        )
        row = db.fetchone(
            "SELECT status, answer_text FROM clarification_records WHERE id = ?",
            (clarification_id,),
        )
        after = _clarification_fact_count(client, "client", client_a_id)

        assert row is not None
        assert (
            response.status_code,
            str(row["status"]),
            row["answer_text"],
            after - before,
        ) == (404, "pending", None, 0)


def test_answer_rejects_nonexistent_write_target_without_orphan_fact(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-orphan", user_id="owner")
        client_id = _create_client(client, "孤儿事实来源客户")
        clarification_id = "clar_nonexistent_target"
        nonexistent_task_id = "task-that-does-not-exist"
        _seed_clarification(
            client,
            clarification_id=clarification_id,
            scope_type="client",
            scope_id=client_id,
            write_scope_json=f'["task:{nonexistent_task_id}"]',
        )

        db = client.app.state.app_state.db
        before = _clarification_fact_count(client, "task", nonexistent_task_id)
        response = client.post(
            f"/api/v1/clarifications/{clarification_id}/answer",
            json={"answer": "不得产生没有权威对象的孤儿事实"},
        )
        row = db.fetchone(
            "SELECT status, answer_text FROM clarification_records WHERE id = ?",
            (clarification_id,),
        )
        after = _clarification_fact_count(client, "task", nonexistent_task_id)

        assert row is not None
        assert (
            response.status_code,
            str(row["status"]),
            row["answer_text"],
            after - before,
        ) == (404, "pending", None, 0)


def test_answer_never_executes_producer_metadata_object_as_a_write_target(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-metadata", user_id="owner")
        client_id = _create_client(client, "生产者元数据来源客户")
        clarification_id = "clar_metadata_is_not_target"
        metadata_json = (
            '{"source":"meeting_minute_processor",'
            '"run_id":"run-1","options":["是","否"]}'
        )
        _seed_clarification(
            client,
            clarification_id=clarification_id,
            scope_type="client",
            scope_id=client_id,
            write_scope_json=metadata_json,
        )

        db = client.app.state.app_state.db
        malformed_before = int(
            db.scalar(
                """
                SELECT COUNT(1)
                FROM memory_facts
                WHERE source_type = 'clarification'
                  AND scope_type NOT IN ('client', 'event_line', 'task', 'person', 'product')
                """
            )
            or 0
        )
        response = client.post(
            f"/api/v1/clarifications/{clarification_id}/answer",
            json={"answer": "元数据只能用于展示和决策，不能当成写入地址"},
        )
        row = db.fetchone(
            "SELECT status, answer_text FROM clarification_records WHERE id = ?",
            (clarification_id,),
        )
        malformed_after = int(
            db.scalar(
                """
                SELECT COUNT(1)
                FROM memory_facts
                WHERE source_type = 'clarification'
                  AND scope_type NOT IN ('client', 'event_line', 'task', 'person', 'product')
                """
            )
            or 0
        )

        assert row is not None
        assert response.status_code in {400, 409}
        assert (
            str(row["status"]),
            row["answer_text"],
            malformed_after - malformed_before,
        ) == ("pending", None, 0)


def test_create_rejects_cross_sandbox_write_target_without_writing(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-create-target-a", user_id="owner-a")
        client_a_id = _create_client(client, "不可写入的空间 A 客户")
        _create_workspace(client, "clarification-create-target-b", user_id="owner-b")
        client_b_id = _create_client(client, "澄清来源空间 B 客户")

        db = client.app.state.app_state.db
        before = int(db.scalar("SELECT COUNT(1) FROM clarification_records") or 0)
        response = client.post(
            "/api/v1/clarifications",
            json={
                "scopeType": "client",
                "scopeId": client_b_id,
                "slotKey": "cross_sandbox_create_target",
                "question": "不得建立一条通往另一个空间的写入支线",
                "writeScope": [f"client:{client_a_id}"],
            },
        )
        after = int(db.scalar("SELECT COUNT(1) FROM clarification_records") or 0)

        assert (response.status_code, after - before) == (404, 0)


def test_successful_answer_persists_tenant_actor_and_version_contract(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id = _create_workspace(client, "clarification-success", user_id="owner-success")
        client_id = _create_client(client, "成功写回作用域客户")
        created = client.post(
            "/api/v1/clarifications",
            json={
                "scopeType": "client",
                "scopeId": client_id,
                "slotKey": "verified_fact",
                "question": "请确认这条作用域事实",
            },
        )
        assert created.status_code == 200, created.text
        created_body = created.json()
        assert created_body["recordVersion"] == 1
        assert created_body["createdByUserId"] == "owner-success"

        answered = client.post(
            f"/api/v1/clarifications/{created_body['id']}/answer",
            json={"answer": "这是已确认且带租户归属的事实", "expectedVersion": 1},
        )
        assert answered.status_code == 200, answered.text
        answered_body = answered.json()
        assert answered_body["recordVersion"] == 2
        assert answered_body["answeredByUserId"] == "owner-success"

        fact_row = client.app.state.app_state.db.fetchone(
            "SELECT * FROM memory_facts WHERE id = ?",
            (answered_body["resolvedFactIds"][0],),
        )
        assert fact_row is not None
        assert (
            str(fact_row["sandbox_id"]),
            str(fact_row["organization_id"]),
            str(fact_row["owner_user_id"]),
        ) == (sandbox_id, "org-clarification-success", "owner-success")

        replay = client.post(
            f"/api/v1/clarifications/{created_body['id']}/answer",
            json={"answer": "旧页面不应覆盖", "expectedVersion": 1},
        )
        assert replay.status_code == 409


def test_stale_clarification_version_is_conflict_with_zero_fact_write(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-stale", user_id="owner-stale")
        client_id = _create_client(client, "澄清版本冲突客户")
        created = client.post(
            "/api/v1/clarifications",
            json={
                "scopeType": "client",
                "scopeId": client_id,
                "slotKey": "stale_fact",
                "question": "旧窗口不得覆盖新版本",
            },
        )
        assert created.status_code == 200, created.text
        clarification_id = str(created.json()["id"])
        client.app.state.app_state.db.execute(
            "UPDATE clarification_records SET record_version=2 WHERE id=?",
            (clarification_id,),
        )

        before = _clarification_fact_count(client, "client", client_id)
        stale = client.post(
            f"/api/v1/clarifications/{clarification_id}/answer",
            json={"answer": "旧窗口答案", "expectedVersion": 1},
        )
        after = _clarification_fact_count(client, "client", client_id)

        assert stale.status_code == 409
        row = client.app.state.app_state.db.fetchone(
            "SELECT status, answer_text, record_version FROM clarification_records WHERE id=?",
            (clarification_id,),
        )
        assert (
            str(row["status"]),
            row["answer_text"],
            int(row["record_version"]),
            after - before,
        ) == ("pending", None, 2, 0)


def test_answer_transaction_rolls_back_facts_when_record_update_fails(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-rollback", user_id="owner-rollback")
        client_id = _create_client(client, "事务回滚客户")
        created = client.post(
            "/api/v1/clarifications",
            json={
                "scopeType": "client",
                "scopeId": client_id,
                "slotKey": "must_rollback",
                "question": "更新澄清记录失败时，事实也必须回滚",
            },
        )
        assert created.status_code == 200, created.text
        clarification_id = str(created.json()["id"])

        db = client.app.state.app_state.db
        db.execute(
            f"""
            CREATE TRIGGER abort_clarification_answer
            BEFORE UPDATE OF status ON clarification_records
            WHEN NEW.id = '{clarification_id}' AND NEW.status = 'answered'
            BEGIN
                SELECT RAISE(ABORT, 'forced clarification update failure');
            END
            """
        )
        before = _clarification_fact_count(client, "client", client_id)
        response = client.post(
            f"/api/v1/clarifications/{clarification_id}/answer",
            json={"answer": "这条事实不得单独残留"},
        )
        row = db.fetchone(
            "SELECT status, answer_text FROM clarification_records WHERE id = ?",
            (clarification_id,),
        )
        after = _clarification_fact_count(client, "client", client_id)

        assert row is not None
        assert response.status_code == 500
        assert (str(row["status"]), row["answer_text"], after - before) == (
            "pending",
            None,
            0,
        )


def test_system_producer_uses_canonical_target_and_separate_metadata(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id = _create_workspace(client, "clarification-producer", user_id="owner-producer")
        client_id = _create_client(client, "生产者统一入口客户")

        clarification_id = write_cross_source_candidate(
            client.app.state.app_state.db,
            client_id=client_id,
            text_a="测试项目甲",
            text_b="测试项目A",
            suspicion=0.91,
            fact_ids=["fact-a", "fact-b"],
        )
        row = client.app.state.app_state.db.fetchone(
            "SELECT * FROM clarification_records WHERE id = ?",
            (clarification_id,),
        )

        assert row is not None
        assert json.loads(str(row["write_scope_json"])) == [f"client:{client_id}"]
        assert json.loads(str(row["producer_context_json"]))["candidates"] == [
            "测试项目甲",
            "测试项目A",
        ]
        assert (
            str(row["sandbox_id"]),
            str(row["organization_id"]),
            str(row["created_by_user_id"]),
            int(row["write_target_schema_version"]),
            int(row["record_version"]),
        ) == (
            sandbox_id,
            "org-clarification-producer",
            "system:clarification_queue_writer",
            1,
            1,
        )


def test_task_clarification_requires_and_uses_task_capability_contract(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-task", user_id="owner-task")
        client_id = _create_client(client, "任务澄清客户")
        task_id = _create_task(client, client_id)

        created = client.post(
            "/api/v1/clarifications",
            json={
                "scopeType": "task",
                "scopeId": task_id,
                "slotKey": "task_verified_fact",
                "question": "请确认任务事实",
            },
        )
        assert created.status_code == 200, created.text
        answered = client.post(
            f"/api/v1/clarifications/{created.json()['id']}/answer",
            json={"answer": "任务事实已由有操作能力的用户确认"},
        )
        assert answered.status_code == 200, answered.text
        assert _clarification_fact_count(client, "task", task_id) == 1


def _ingest_user_correction(
    client: TestClient,
    *,
    client_id: str,
    message_id: str,
    content: str,
    user_id: str,
) -> dict:
    db = client.app.state.app_state.db
    timestamp = _now_iso()
    thread_id = f"thread_{message_id}"
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
        (thread_id, client_id, "纠错闭环路由测试", timestamp, timestamp),
    )
    db.execute(
        """
        INSERT INTO chat_messages(id, thread_id, role, content, evidence_json, status, created_at)
        VALUES(?, ?, 'user', ?, '[]', 'success', ?)
        """,
        (message_id, thread_id, content, timestamp),
    )
    _, action = ingest_chat_message(
        db,
        client_id=client_id,
        message_id=message_id,
        content=content,
        user_id=user_id,
    )
    return action


def test_chat_correction_get_and_confirm_route_promotes_original_fact(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-chat-confirm", user_id="owner-chat")
        client_id = _create_client(client, "聊天纠错确认客户")
        correction = "纠正一下，项目目前共有31个服务点"
        action = _ingest_user_correction(
            client,
            client_id=client_id,
            message_id="msg_route_confirm",
            content=correction,
            user_id="owner-chat",
        )
        clarification_id = str(action["candidate_clarification_id"])

        fetched = client.get(f"/api/v1/clarifications/{clarification_id}")
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["producerContext"]["candidate_text"] == correction
        source_registry_id = str(
            fetched.json()["producerContext"]["source_registry_id"]
        )
        source_row = client.app.state.app_state.db.fetchone(
            "SELECT status FROM source_registry WHERE source_id = ?",
            (source_registry_id,),
        )
        sync_row = client.app.state.app_state.db.fetchone(
            "SELECT status FROM team_sync_state WHERE source_id = ?",
            (source_registry_id,),
        )
        assert source_row is not None and str(source_row["status"]) == "active"
        assert sync_row is not None and str(sync_row["status"]) == "pending"

        answered = client.post(
            f"/api/v1/clarifications/{clarification_id}/answer",
            json={"answer": "确认属实", "decision": "confirm", "expectedVersion": 1},
        )
        assert answered.status_code == 200, answered.text
        assert answered.json()["answerText"] == correction
        fact_ids = [str(value) for value in answered.json()["resolvedFactIds"]]
        assert len(fact_ids) == 1
        fact_row = client.app.state.app_state.db.fetchone(
            "SELECT fact_value FROM memory_facts WHERE id = ?",
            (fact_ids[0],),
        )
        assert fact_row is not None and str(fact_row["fact_value"]) == correction


def test_chat_correction_dismiss_route_writes_no_fact(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-chat-dismiss", user_id="owner-chat")
        client_id = _create_client(client, "聊天纠错驳回客户")
        action = _ingest_user_correction(
            client,
            client_id=client_id,
            message_id="msg_route_dismiss",
            content="纠正一下，项目目前共有32个服务点",
            user_id="owner-chat",
        )
        clarification_id = str(action["candidate_clarification_id"])

        dismissed = client.post(
            f"/api/v1/clarifications/{clarification_id}/answer",
            json={"decision": "dismiss", "expectedVersion": 1},
        )
        assert dismissed.status_code == 200, dismissed.text
        assert dismissed.json()["status"] == "dismissed"
        assert dismissed.json()["resolvedFactIds"] == []
        assert _clarification_fact_count(client, "client", client_id) == 0


def test_chat_message_rehydrates_persisted_clarification_projection_after_restart(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    clarification_id = "clar_reload_persistence"
    message_id = "msg_reload_persistence"
    thread_id = "thread_reload_persistence"
    with TestClient(create_app(data_dir), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-reload", user_id="owner-reload")
        client_id = _create_client(client, "澄清刷新恢复客户")
        _seed_clarification(
            client,
            clarification_id=clarification_id,
            scope_type="client",
            scope_id=client_id,
            write_scope_json=f'["client:{client_id}"]',
            producer_context_json='{"candidate_text":"刷新后仍应显示的候选事实"}',
        )
        timestamp = _now_iso()
        projection = {
            "companyBrainUiProjection": {
                "version": 1,
                "companyBrainSummary": {
                    "evidence_summary": {"clarifications_pending": 1},
                    "used_tables": ["clarification_records"],
                },
                "evidenceTypes": ["clarifications_pending"],
                "usedTables": ["clarification_records"],
                "singleFileOnly": False,
                "uncertaintyItems": [
                    {"type": "pending_clarifications", "count": 1}
                ],
                "proposedClarifications": [
                    {
                        "id": clarification_id,
                        "question": "刷新后还能继续处理吗？",
                        "candidateText": "刷新后仍应显示的候选事实",
                        "recordVersion": 1,
                    }
                ],
            }
        }
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT INTO chat_threads(id, client_id, title, created_at, updated_at)
            VALUES(?, ?, '刷新恢复测试', ?, ?)
            """,
            (thread_id, client_id, timestamp, timestamp),
        )
        db.execute(
            """
            INSERT INTO chat_messages(
                id, thread_id, role, content, retrieval_summary_json,
                evidence_json, status, created_at
            ) VALUES(?, ?, 'assistant', '合成回答', ?, '[]', 'success', ?)
            """,
            (message_id, thread_id, json.dumps(projection, ensure_ascii=False), timestamp),
        )
        before_restart = client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{message_id}"
        )
        assert before_restart.status_code == 200, before_restart.text
        assert before_restart.json()["companyBrainProjectionStatus"] == "available"
        assert before_restart.json()["proposedClarifications"][0]["id"] == clarification_id

    with TestClient(create_app(data_dir), raise_server_exceptions=False) as restarted:
        after_restart = restarted.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{message_id}"
        )
        assert after_restart.status_code == 200, after_restart.text
        payload = after_restart.json()
        assert payload["companyBrainProjectionStatus"] == "available"
        assert payload["proposedClarifications"] == [
            {
                "id": clarification_id,
                "question": "刷新后还能继续处理吗？",
                "candidateText": "刷新后仍应显示的候选事实",
                "recordVersion": 1,
            }
        ]


def test_chat_message_marks_failed_clarification_projection_as_unavailable(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "clarification-unavailable", user_id="owner-unavailable")
        client_id = _create_client(client, "澄清失败诚实展示客户")
        timestamp = _now_iso()
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT INTO chat_threads(id, client_id, title, created_at, updated_at)
            VALUES('thread_projection_unavailable', ?, '状态失败测试', ?, ?)
            """,
            (client_id, timestamp, timestamp),
        )
        db.execute(
            """
            INSERT INTO chat_messages(
                id, thread_id, role, content, retrieval_summary_json,
                evidence_json, status, created_at
            ) VALUES(
                'msg_projection_unavailable',
                'thread_projection_unavailable',
                'assistant',
                '回答正文仍可阅读',
                '{"companyBrainUiProjection":{"version":1,"status":"unavailable","failureReason":"company_brain_projection_unavailable","proposedClarifications":[]}}',
                '[]',
                'success',
                ?
            )
            """,
            (timestamp,),
        )

        response = client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/msg_projection_unavailable"
        )
        assert response.status_code == 200, response.text
        assert response.json()["companyBrainProjectionStatus"] == "unavailable"
