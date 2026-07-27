from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Lock

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import FeishuNotificationService, create_app, now_iso  # noqa: E402


def _make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("YIYU_CLOUD_DATA_DIR", str(tmp_path / "cloud-data"))
    monkeypatch.setenv("YIYU_CLOUD_BOOTSTRAP_ADMIN_PASSWORD", "Admin123!")
    return TestClient(create_app())


def test_two_consumers_can_claim_a_due_notification_only_once(tmp_path, monkeypatch):
    """两个后台消费者同时看到同一行时，只允许一个进入外部发送阶段。"""

    client = _make_client(tmp_path, monkeypatch)
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@yiyu-system.com", "password": "Admin123!"},
    )
    assert login.status_code == 200, login.text
    user = login.json()["user"]
    state = client.app.state.app_state
    timestamp = now_iso()
    notification_id = "fs_notice_atomic_claim"
    state.db.execute(
        """
        INSERT INTO org_feishu_notifications(
            id, organization_id, message_type, object_type, object_id, event_type,
            recipient_user_id, title, payload_json, dedupe_key, delivery_status,
            delivery_message, due_at, created_at, updated_at
        ) VALUES(?, ?, 'task_content_changed', 'task', 'task_atomic_claim',
                 'content_fields_changed', ?, '并发领取测试', '{}', ?, 'queued', '',
                 ?, ?, ?)
        """,
        (
            notification_id,
            user["organizationId"],
            user["id"],
            "task_content_changed:task_atomic_claim:user_admin",
            timestamp,
            timestamp,
            timestamp,
        ),
    )

    # 强制两个消费者都先完成相同的 due 查询，再继续，稳定复现旧实现的重复领取。
    query_barrier = Barrier(2)
    original_fetchall = state.db.fetchall

    def synchronized_fetchall(query: str, params: tuple = ()):
        rows = original_fetchall(query, params)
        if "SELECT * FROM org_feishu_notifications" in query and "delivery_status = 'queued'" in query:
            query_barrier.wait(timeout=5)
        return rows

    monkeypatch.setattr(state.db, "fetchall", synchronized_fetchall)

    delivered_ids: list[str] = []
    delivered_lock = Lock()

    def record_delivery(_service, row) -> None:
        with delivered_lock:
            delivered_ids.append(str(row["id"]))

    monkeypatch.setattr(FeishuNotificationService, "_deliver_task_changed_row", record_delivery)

    first = FeishuNotificationService(state)
    second = FeishuNotificationService(state)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(first.process_due_notifications),
            executor.submit(second.process_due_notifications),
        ]
        for future in futures:
            future.result(timeout=10)

    assert delivered_ids == [notification_id]
    row = original_fetchall(
        "SELECT delivery_status FROM org_feishu_notifications WHERE id = ?",
        (notification_id,),
    )[0]
    assert str(row["delivery_status"]) == "sending"
