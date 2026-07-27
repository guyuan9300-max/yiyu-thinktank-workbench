from __future__ import annotations

from typing import Protocol


class TransactionalDatabase(Protocol):
    def run_in_transaction(self, callback, mode: str = "IMMEDIATE"): ...


def claim_queued_feishu_notification(
    db: TransactionalDatabase,
    *,
    notification_id: str,
    claimed_at: str,
) -> bool:
    """原子领取一条待发送通知。

    SQLite 的 ``BEGIN IMMEDIATE`` 会串行化两个同时领取的消费者；条件更新则保证
    只有仍处于 queued 的消费者拿到发送权。这里不做自动租约回收，因为飞书发送
    成功但本地回执尚未写入时自动重发可能造成重复外部消息。
    """

    def _claim(conn) -> bool:
        cursor = conn.execute(
            """
            UPDATE org_feishu_notifications
            SET delivery_status = 'sending',
                delivery_message = '后台消费者已领取，正在发送。',
                updated_at = ?
            WHERE id = ?
              AND delivery_status = 'queued'
            """,
            (claimed_at, notification_id),
        )
        return cursor.rowcount == 1

    return bool(db.run_in_transaction(_claim, mode="IMMEDIATE"))
