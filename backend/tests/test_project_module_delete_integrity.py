from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app, now_iso


def _create_client(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "数据库完整性测试",
            "type": "foundation",
            "intro": "仅用于项目模板删除完整性测试",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_module_and_flow(client: TestClient, client_id: str, suffix: str) -> tuple[str, str]:
    module = client.post(
        f"/api/v1/clients/{client_id}/project-modules",
        json={"name": f"{suffix}-模板", "description": "删除时不得留下悬空引用"},
    )
    assert module.status_code == 200, module.text
    module_id = str(module.json()["id"])
    flow = client.post(
        f"/api/v1/clients/{client_id}/project-flows",
        json={"moduleId": module_id, "name": f"{suffix}-流程", "steps": ["起草", "复核"]},
    )
    assert flow.status_code == 200, flow.text
    return module_id, str(flow.json()["id"])


def _create_task(
    client: TestClient,
    *,
    title: str,
    client_id: str,
    module_id: str,
    flow_id: str,
) -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": title,
            "desc": "已有业务任务必须保留",
            "priority": "normal",
            "listId": "list-0",
            "dueDate": "2026-07-24",
            "deadlineAt": "2026-07-24",
            "ddl": "2026/07/24",
            "clientId": client_id,
            "projectModuleId": module_id,
            "projectFlowId": flow_id,
            "ownerId": None,
            "ownerName": "",
            "collaboratorIds": [],
            "tagIds": [],
            "sourceType": "manual",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def test_delete_project_module_detaches_all_active_references_atomically(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        client_a = _create_client(client, "模板删除客户 A")
        module_a, flow_a = _create_module_and_flow(client, client_a, "A")
        task_a = _create_task(
            client,
            title="A 已有任务",
            client_id=client_a,
            module_id=module_a,
            flow_id=flow_a,
        )

        client_b = _create_client(client, "模板删除客户 B")
        module_b, flow_b = _create_module_and_flow(client, client_b, "B")
        task_b = _create_task(
            client,
            title="B 不得被影响",
            client_id=client_b,
            module_id=module_b,
            flow_id=flow_b,
        )

        db = client.app.state.app_state.db
        timestamp = now_iso()
        db.execute(
            """
            INSERT INTO handbook_entries(
                id, title, summary, tags_json, source_type, client_id,
                project_module_id, project_module_name, project_flow_id,
                project_flow_name, created_at
            ) VALUES(
                'handbook_module_delete', '模板方法', '保留正文', '[]', 'task',
                ?, ?, 'A-模板', ?, 'A-流程', ?
            )
            """,
            (client_a, module_a, flow_a, timestamp),
        )
        db.execute(
            """
            INSERT INTO intelligence_search_intents(
                id, scope_type, scope_id, client_id, project_module_id,
                content_kind, query, created_at, updated_at
            ) VALUES(
                'intent_module_delete', 'project_module', ?, ?, ?,
                'timely_intelligence', '保留并回退到客户范围', ?, ?
            )
            """,
            (module_a, client_a, module_a, timestamp, timestamp),
        )

        deleted = client.delete(f"/api/v1/clients/{client_a}/project-modules/{module_a}")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["status"] == "deleted"
        assert deleted.json()["deletedFlows"] == 1
        assert deleted.json()["detachedModuleReferences"] >= 3
        assert deleted.json()["detachedFlowReferences"] >= 2

        task_a_row = db.fetchone(
            "SELECT project_module_id, project_flow_id FROM tasks WHERE id = ?",
            (task_a,),
        )
        assert task_a_row is not None
        assert task_a_row["project_module_id"] is None
        assert task_a_row["project_flow_id"] is None

        task_b_row = db.fetchone(
            "SELECT project_module_id, project_flow_id FROM tasks WHERE id = ?",
            (task_b,),
        )
        assert task_b_row is not None
        assert str(task_b_row["project_module_id"]) == module_b
        assert str(task_b_row["project_flow_id"]) == flow_b

        handbook = db.fetchone(
            """
            SELECT project_module_id, project_module_name, project_flow_id, project_flow_name
            FROM handbook_entries
            WHERE id = 'handbook_module_delete'
            """
        )
        assert handbook is not None
        assert all(handbook[key] is None for key in handbook.keys())

        intent = db.fetchone(
            """
            SELECT scope_type, scope_id, client_id, project_module_id
            FROM intelligence_search_intents
            WHERE id = 'intent_module_delete'
            """
        )
        assert intent is not None
        assert str(intent["scope_type"]) == "client"
        assert str(intent["scope_id"]) == client_a
        assert str(intent["client_id"]) == client_a
        assert intent["project_module_id"] is None

        assert db.scalar("SELECT COUNT(*) FROM project_modules WHERE id = ?", (module_a,)) == 0
        assert db.scalar("SELECT COUNT(*) FROM project_flows WHERE id = ?", (flow_a,)) == 0
        assert db.scalar("SELECT COUNT(*) FROM tasks WHERE id IN (?, ?)", (task_a, task_b)) == 2
        assert db.scalar(
            """
            SELECT COUNT(*)
            FROM tasks AS task
            LEFT JOIN project_modules AS module ON module.id = task.project_module_id
            WHERE task.project_module_id IS NOT NULL AND module.id IS NULL
            """
        ) == 0

        repeated = client.delete(f"/api/v1/clients/{client_a}/project-modules/{module_a}")
        assert repeated.status_code == 404


def test_delete_project_module_rolls_back_when_audit_receipt_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        client_id = _create_client(client, "模板删除回滚客户")
        module_id, flow_id = _create_module_and_flow(client, client_id, "ROLLBACK")
        task_id = _create_task(
            client,
            title="删除失败时必须保留",
            client_id=client_id,
            module_id=module_id,
            flow_id=flow_id,
        )
        db = client.app.state.app_state.db
        db.executescript(
            """
            CREATE TRIGGER fail_project_module_delete_audit
            BEFORE INSERT ON activity_logs
            WHEN NEW.action = 'project.module.delete'
            BEGIN
                SELECT RAISE(ABORT, 'injected project module delete audit failure');
            END;
            """
        )

        failed = client.delete(f"/api/v1/clients/{client_id}/project-modules/{module_id}")
        assert failed.status_code == 500

        assert db.scalar("SELECT COUNT(*) FROM project_modules WHERE id = ?", (module_id,)) == 1
        assert db.scalar("SELECT COUNT(*) FROM project_flows WHERE id = ?", (flow_id,)) == 1
        task = db.fetchone(
            "SELECT project_module_id, project_flow_id FROM tasks WHERE id = ?",
            (task_id,),
        )
        assert task is not None
        assert str(task["project_module_id"]) == module_id
        assert str(task["project_flow_id"]) == flow_id
