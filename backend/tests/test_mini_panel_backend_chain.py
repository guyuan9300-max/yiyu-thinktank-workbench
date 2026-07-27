from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


SANDBOX_ID = "sbx_local_default"


def _client(data_dir: Path) -> TestClient:
    client = TestClient(create_app(data_dir), raise_server_exceptions=False)
    client.__enter__()
    return client


def _quick_add_payload(title: str = "迷你面板真实任务") -> dict[str, object]:
    return {
        "title": title,
        "desc": "",
        "priority": "normal",
        "listId": "list-0",
        "dueDate": "2026-07-24",
        "deadlineAt": "2026-07-24",
        "ddl": "今天",
        "ownerId": None,
        "ownerName": "",
        "collaboratorIds": [],
        "tagIds": [],
        "sourceType": "mini_panel_quick_add",
    }


def test_quick_add_is_idempotent_scoped_visible_and_restart_durable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    data_dir = tmp_path / "data"
    client = _client(data_dir)
    headers = {
        "X-Yiyu-Sandbox-Id": SANDBOX_ID,
        "Idempotency-Key": f"{SANDBOX_ID}:mini-task-create-restart",
    }

    first = client.post("/api/v1/tasks", json=_quick_add_payload(), headers=headers)
    replay = client.post("/api/v1/tasks", json=_quick_add_payload(), headers=headers)
    assert first.status_code == replay.status_code == 200
    assert first.json()["id"] == replay.json()["id"]
    task_id = first.json()["id"]
    assert first.json()["dueDate"] == "2026-07-24"
    assert first.json()["viewerSurfaces"]["calendar"] is True
    assert {"edit", "updateProgress"}.issubset(first.json()["viewerCapabilities"])
    assert client.app.state.app_state.db.scalar(
        "SELECT COUNT(1) FROM tasks WHERE id = ? AND sandbox_id = ?",
        (task_id, SANDBOX_ID),
    ) == 1

    tampered = client.post(
        "/api/v1/tasks",
        json=_quick_add_payload("同键不同内容必须拒绝"),
        headers=headers,
    )
    assert tampered.status_code == 422
    assert client.app.state.app_state.db.scalar(
        "SELECT COUNT(1) FROM tasks WHERE source_type = 'mini_panel_quick_add'"
    ) == 1

    completed = client.patch(
        f"/api/v1/tasks/{task_id}",
        json={
            "status": "done",
            "progressStatus": "done",
            "completedAt": "2026-07-24T10:00:00+08:00",
        },
        headers={
            "X-Yiyu-Sandbox-Id": SANDBOX_ID,
            "X-Yiyu-Client-Mutation-Id": "mini-complete-2",
            "X-Yiyu-Client-Mutation-Session": "mini-session-a",
            "X-Yiyu-Client-Mutation-Order": "2",
        },
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "done"

    stale_restore = client.patch(
        f"/api/v1/tasks/{task_id}",
        json={"status": "doing", "progressStatus": "doing", "completedAt": None},
        headers={
            "X-Yiyu-Sandbox-Id": SANDBOX_ID,
            "X-Yiyu-Client-Mutation-Id": "mini-stale-restore-1",
            "X-Yiyu-Client-Mutation-Session": "mini-session-a",
            "X-Yiyu-Client-Mutation-Order": "1",
        },
    )
    assert stale_restore.status_code == 200
    assert stale_restore.json()["status"] == "done"
    client.__exit__(None, None, None)

    restarted = _client(data_dir)
    board = restarted.get("/api/v1/tasks")
    assert board.status_code == 200
    durable = next(item for item in board.json()["tasks"] if item["id"] == task_id)
    assert durable["status"] == "done"
    assert durable["dueDate"] == "2026-07-24"

    restored = restarted.patch(
        f"/api/v1/tasks/{task_id}",
        json={"status": "doing", "progressStatus": "doing", "completedAt": None},
        headers={
            "X-Yiyu-Sandbox-Id": SANDBOX_ID,
            "X-Yiyu-Client-Mutation-Id": "mini-restore-new-session",
            "X-Yiyu-Client-Mutation-Session": "mini-session-after-restart",
            "X-Yiyu-Client-Mutation-Order": "1",
        },
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["status"] == "doing"
    assert restored.json()["completedAt"] is None
    restarted.__exit__(None, None, None)


def test_quick_add_rejects_workspace_switch_and_concurrent_replay(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    client = _client(tmp_path / "data")

    foreign = client.post(
        "/api/v1/tasks",
        json=_quick_add_payload("不应跨空间写入"),
        headers={
            "X-Yiyu-Sandbox-Id": "foreign-sandbox",
            "Idempotency-Key": "foreign-sandbox:mini-task-create",
        },
    )
    assert foreign.status_code == 409
    assert client.app.state.app_state.db.scalar(
        "SELECT COUNT(1) FROM tasks WHERE title = '不应跨空间写入'"
    ) == 0

    headers = {
        "X-Yiyu-Sandbox-Id": SANDBOX_ID,
        "Idempotency-Key": f"{SANDBOX_ID}:mini-task-create-concurrent",
    }

    def submit():
        return client.post(
            "/api/v1/tasks",
            json=_quick_add_payload("并发只创建一次"),
            headers=headers,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _index: submit(), range(4)))

    assert all(response.status_code in {200, 409} for response in responses)
    replay = submit()
    assert replay.status_code == 200, replay.text
    assert client.app.state.app_state.db.scalar(
        "SELECT COUNT(1) FROM tasks WHERE title = '并发只创建一次'"
    ) == 1
    successful_ids = {
        response.json()["id"]
        for response in [*responses, replay]
        if response.status_code == 200
    }
    assert successful_ids == {replay.json()["id"]}
    client.__exit__(None, None, None)
