from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.trash_can import trash_file


def _idempotency_key(prefix: str, value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"test-client-delete-{prefix}-{digest}"


def _create_client(api: TestClient, name: str) -> str:
    response = api.post(
        "/api/v1/clients",
        headers={"Idempotency-Key": _idempotency_key("client", name)},
        json={
            "name": name,
            "alias": "",
            "domain": "删除完整性测试",
            "type": "测试客户",
            "intro": "只存在于一次性 pytest 数据目录",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_event_line(api: TestClient, client_id: str, name: str) -> str:
    response = api.post(
        "/api/v1/event-lines",
        headers={"Idempotency-Key": _idempotency_key("line", name)},
        json={
            "name": name,
            "kind": "project_line",
            "primaryClientId": client_id,
            "summary": "删除客户时应一并撤销",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_task(
    api: TestClient,
    client_id: str,
    event_line_id: str,
    title: str,
) -> str:
    response = api.post(
        "/api/v1/tasks",
        headers={"Idempotency-Key": _idempotency_key("task", title)},
        json={
            "title": title,
            "desc": "删除客户时应一并撤销",
            "priority": "normal",
            "listId": "",
            "clientId": client_id,
            "eventLineId": event_line_id,
            "sourceType": "manual",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _assert_no_known_residue(db, client_id: str, task_id: str, event_line_id: str) -> None:
    direct_client_tables = (
        "clients",
        "data_center_ingest_events",
        "event_lines",
        "knowledge_master_index_fts",
        "local_model_tasks",
        "source_registry",
        "tasks",
        "team_sync_state",
        "vector_index_manifests",
        "workspace_context_refresh_events",
    )
    for table_name in direct_client_tables:
        if not db.fetchone(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
            (table_name,),
        ):
            continue
        if table_name == "clients":
            client_column = "id"
        elif table_name == "event_lines":
            client_column = "primary_client_id"
        else:
            client_column = "client_id"
        count = int(
            db.scalar(
                f"SELECT COUNT(*) FROM {table_name} WHERE {client_column} = ?",
                (client_id,),
            )
            or 0
        )
        assert count == 0, f"{table_name}.{client_column} still references {client_id}"

    exact_references = (
        ("data_center_ingest_events", "task_id", task_id),
        ("data_center_ingest_events", "event_line_id", event_line_id),
        ("event_line_memory_snapshots", "event_line_id", event_line_id),
        ("growth_signal_events", "task_id", task_id),
        ("task_collaborators", "task_id", task_id),
        ("task_context_brief_snapshots", "task_id", task_id),
        ("task_understanding_cache", "task_id", task_id),
        ("workspace_context_refresh_events", "source_id", task_id),
        ("workspace_context_refresh_events", "source_id", event_line_id),
    )
    for table_name, column_name, value in exact_references:
        count = int(
            db.scalar(
                f"SELECT COUNT(*) FROM {table_name} WHERE {column_name} = ?",
                (value,),
            )
            or 0
        )
        assert count == 0, f"{table_name}.{column_name} still references {value}"

    polymorphic_references = (
        ("activity_logs", "entity_type", "entity_id", "task", task_id),
        ("memory_facts", "scope_type", "scope_id", "task", task_id),
        ("memory_facts", "source_type", "source_id", "task", task_id),
        ("memory_facts", "scope_type", "scope_id", "event_line", event_line_id),
        ("memory_facts", "source_type", "source_id", "event_line", event_line_id),
    )
    for table_name, type_column, id_column, entity_type, entity_id in polymorphic_references:
        count = int(
            db.scalar(
                f"SELECT COUNT(*) FROM {table_name} "
                f"WHERE {type_column} = ? AND {id_column} = ?",
                (entity_type, entity_id),
            )
            or 0
        )
        assert count == 0, f"{table_name} still references {entity_type}:{entity_id}"


def test_client_delete_removes_authoritative_rows_projections_and_artifacts(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    with TestClient(create_app(data_dir), raise_server_exceptions=False) as api:
        db = api.app.state.app_state.db
        deleted_client_id = _create_client(api, "待删除客户")
        survivor_client_id = _create_client(api, "保留客户")
        event_line_id = _create_event_line(api, deleted_client_id, "待删除事件线")
        task_id = _create_task(api, deleted_client_id, event_line_id, "待删除任务")
        survivor_event_line_id = _create_event_line(api, survivor_client_id, "保留事件线")
        survivor_task_id = _create_task(
            api,
            survivor_client_id,
            survivor_event_line_id,
            "保留任务",
        )

        workspace_root = data_dir / "client_workspace" / deleted_client_id
        vector_root = data_dir / "vector_store" / deleted_client_id
        workspace_root.mkdir(parents=True, exist_ok=True)
        vector_root.mkdir(parents=True, exist_ok=True)
        (workspace_root / "sentinel.txt").write_text("workspace", encoding="utf-8")
        (vector_root / "sentinel.txt").write_text("vector", encoding="utf-8")
        trash_source = data_dir / "trash-source.txt"
        trash_source.write_text("discarded client file", encoding="utf-8")
        trash_id = trash_file(
            db,
            data_dir,
            source_path=trash_source,
            client_id=deleted_client_id,
            reason="user_delete",
        )
        assert trash_id
        trash_row = db.fetchone(
            "SELECT trashed_path FROM trashed_files WHERE id = ?",
            (trash_id,),
        )
        assert trash_row
        trashed_path = Path(str(trash_row["trashed_path"]))
        assert trashed_path.is_file()

        response = api.delete(f"/api/v1/clients/{deleted_client_id}")
        assert response.status_code == 200, response.text
        assert response.json()["deleted"] is True
        assert response.json()["deletedTasks"] == 1
        assert response.json()["deletedEventLines"] == 1
        assert response.json()["deletedTrashFiles"] == 1
        assert response.json()["artifactCleanupPending"] == 0

        _assert_no_known_residue(db, deleted_client_id, task_id, event_line_id)
        assert not db.fetchone(
            "SELECT id FROM trashed_files WHERE client_id = ?",
            (deleted_client_id,),
        )
        assert not trashed_path.exists()
        assert not workspace_root.exists()
        assert not vector_root.exists()
        assert db.fetchone("SELECT id FROM clients WHERE id = ?", (survivor_client_id,))
        assert db.fetchone("SELECT id FROM tasks WHERE id = ?", (survivor_task_id,))
        assert db.fetchone(
            "SELECT id FROM event_lines WHERE id = ?",
            (survivor_event_line_id,),
        )
        assert api.delete(f"/api/v1/clients/{deleted_client_id}").status_code == 404


def test_client_delete_rolls_back_database_and_restores_staged_artifacts(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    with TestClient(create_app(data_dir), raise_server_exceptions=False) as api:
        db = api.app.state.app_state.db
        client_id = _create_client(api, "回滚客户")
        event_line_id = _create_event_line(api, client_id, "回滚事件线")
        task_id = _create_task(api, client_id, event_line_id, "回滚任务")

        workspace_root = data_dir / "client_workspace" / client_id
        vector_root = data_dir / "vector_store" / client_id
        workspace_root.mkdir(parents=True, exist_ok=True)
        vector_root.mkdir(parents=True, exist_ok=True)
        (workspace_root / "sentinel.txt").write_text("workspace", encoding="utf-8")
        (vector_root / "sentinel.txt").write_text("vector", encoding="utf-8")
        trash_source = data_dir / "rollback-trash-source.txt"
        trash_source.write_text("rollback discarded file", encoding="utf-8")
        trash_id = trash_file(
            db,
            data_dir,
            source_path=trash_source,
            client_id=client_id,
            reason="user_delete",
        )
        assert trash_id
        trash_row = db.fetchone(
            "SELECT trashed_path FROM trashed_files WHERE id = ?",
            (trash_id,),
        )
        assert trash_row
        trashed_path = Path(str(trash_row["trashed_path"]))

        db.execute(
            """
            CREATE TRIGGER reject_client_delete_audit
            BEFORE INSERT ON activity_logs
            WHEN NEW.action = 'client.delete'
            BEGIN
                SELECT RAISE(ABORT, 'injected client.delete audit failure');
            END
            """
        )
        response = api.delete(f"/api/v1/clients/{client_id}")
        assert response.status_code == 500, response.text

        assert db.fetchone("SELECT id FROM clients WHERE id = ?", (client_id,))
        assert db.fetchone("SELECT id FROM tasks WHERE id = ?", (task_id,))
        assert db.fetchone("SELECT id FROM event_lines WHERE id = ?", (event_line_id,))
        assert db.fetchone("SELECT id FROM trashed_files WHERE id = ?", (trash_id,))
        assert (workspace_root / "sentinel.txt").read_text(encoding="utf-8") == "workspace"
        assert (vector_root / "sentinel.txt").read_text(encoding="utf-8") == "vector"
        assert trashed_path.read_text(encoding="utf-8") == "rollback discarded file"
        assert not list((data_dir / ".client-delete-quarantine").glob(f"{client_id}-*"))
