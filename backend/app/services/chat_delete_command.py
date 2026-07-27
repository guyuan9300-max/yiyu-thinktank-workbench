"""聊天问答对删除的领域命令边界。

这个模块只负责一条业务主线：在当前已核验的本机或组织工作区内，原子删除一组
user/assistant 问答、失效它们的聊天来源沉淀、清空线程记忆投影，并写入可
用于幂等重放的审计回执。它不创建新表，也不猜测前端传来的客户或消息归属。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Callable, Protocol

from .source_lifecycle import revoke_active_source_in_transaction
from .team_sync_executor import require_team_sync_schema


class _DbLike(Protocol):
    def fetchone(self, query: str, params: tuple = ()) -> Any: ...
    def fetchall(self, query: str, params: tuple = ()) -> list[Any]: ...
    def execute(self, query: str, params: tuple = ()) -> Any: ...
    def scalar(self, query: str, params: tuple = ()) -> Any: ...
    def run_in_transaction(self, callback, mode: str = "IMMEDIATE") -> Any: ...


class ChatDeleteCommandError(RuntimeError):
    status_code = 500


class ChatDeleteUnauthorized(ChatDeleteCommandError):
    status_code = 403


class ChatDeleteNotFound(ChatDeleteCommandError):
    status_code = 404


class ChatDeleteConflict(ChatDeleteCommandError):
    status_code = 409


@dataclass(frozen=True)
class ChatDeleteActorScope:
    sandbox_id: str
    organization_id: str
    actor_id: str
    actor_name: str
    workspace_kind: str = "organization"


ActorRevalidator = Callable[[ChatDeleteActorScope], bool]


def _text(value: Any) -> str:
    return str(value or "").strip()


def _json_object(value: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(str(value or "{}"))
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json_text_list(value: Any) -> list[str]:
    try:
        parsed = json.loads(str(value or "[]"))
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in (_text(raw) for raw in parsed) if item]


def _table_exists(db: _DbLike, table_name: str) -> bool:
    return bool(
        db.fetchone(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
    )


def _require_current_actor(
    db: _DbLike,
    scope: ChatDeleteActorScope,
    actor_revalidator: ActorRevalidator,
) -> None:
    """在写事务内部重新证明活动沙箱、组织与成员仍是同一份身份。"""

    active = db.fetchone(
        "SELECT value FROM settings WHERE key='active_sandbox_id'"
    )
    if active is None or _text(active["value"]) != scope.sandbox_id:
        raise ChatDeleteUnauthorized("活动工作区已变化，请重新选择客户后再删除")

    sandbox = db.fetchone(
        """
        SELECT kind, status, organization_id, cloud_instance_id,
               identity_state, cloud_api_url
          FROM sandboxes
         WHERE id=?
        """,
        (scope.sandbox_id,),
    )
    workspace_kind = _text(scope.workspace_kind)
    if workspace_kind == "local":
        if (
            sandbox is None
            or _text(sandbox["kind"]) != "local"
            or _text(sandbox["status"]) != "active"
            or scope.organization_id
        ):
            raise ChatDeleteUnauthorized("当前本机工作区已变化或失效")
    elif (
        sandbox is None
        or _text(sandbox["kind"]) != "organization"
        or _text(sandbox["status"]) != "active"
        or _text(sandbox["identity_state"]) != "verified"
        or _text(sandbox["organization_id"]) != scope.organization_id
    ):
        raise ChatDeleteUnauthorized("当前组织工作区未通过核验或已失效")

    # 复用路由的同一个严格会话解析器，而不是在领域层另造一套只认识
    # 持久 token 的身份规则。回调在本写事务内再次读取当前 session；因此
    # persist=False 的合法在线会话可用，撤权、切换和离线标记失效仍会拒绝。
    if not actor_revalidator(scope):
        raise ChatDeleteUnauthorized("当前成员身份已失效或已被撤权")


def _already_deleted_receipt(
    db: _DbLike,
    *,
    client_id: str,
    message_id: str,
    scope: ChatDeleteActorScope,
) -> dict[str, Any] | None:
    rows = db.fetchall(
        """
        SELECT entity_id, detail_json
          FROM activity_logs
         WHERE action='workspace.chat.delete_message_pair'
           AND entity_type='chat_message'
         ORDER BY created_at DESC
        """
    )
    for row in rows:
        detail = _json_object(row["detail_json"])
        deleted_ids = detail.get("deletedIds")
        normalized_deleted_ids = (
            [_text(item) for item in deleted_ids]
            if isinstance(deleted_ids, list)
            else []
        )
        request_message_id = _text(detail.get("requestMessageId"))
        if (
            _text(detail.get("receiptVersion")) == "chat-delete-v1"
            and _text(detail.get("receiptState")) == "committed"
            and request_message_id
            and _text(row["entity_id"]) == request_message_id
            and _text(detail.get("clientId")) == client_id
            and _text(detail.get("sandboxId")) == scope.sandbox_id
            and _text(detail.get("organizationId")) == scope.organization_id
            and _text(detail.get("actorId"))
            and _text(detail.get("threadId"))
            and 1 <= len(normalized_deleted_ids) <= 2
            and len(set(normalized_deleted_ids)) == len(normalized_deleted_ids)
            and request_message_id in normalized_deleted_ids
            and message_id in normalized_deleted_ids
            and isinstance(detail.get("threadDeleted"), bool)
            and isinstance(detail.get("reverseIngest"), dict)
        ):
            return detail
    return None


def _delete_reverse_ingest(
    db: _DbLike,
    *,
    transaction_conn: Any,
    client_id: str,
    message_ids: list[str],
    scope: ChatDeleteActorScope,
    timestamp: str,
    command_id: str,
) -> dict[str, int]:
    """只清理由这些聊天消息直接产生的沉淀；不触碰无来源的业务事实。"""

    placeholders = ",".join("?" for _ in message_ids)
    message_params = tuple(message_ids)
    counts = {
        "sourcesRevoked": 0,
        "commitmentsDeleted": 0,
        "risksDeleted": 0,
        "clarificationsDeleted": 0,
        "clarificationsRetained": 0,
        "memoryFactsInactivated": 0,
        "historicalLinksDeleted": 0,
    }

    if _table_exists(db, "source_registry"):
        source_rows = db.fetchall(
            f"""
            SELECT source_id, lifecycle_version
              FROM source_registry
             WHERE client_id=? AND sandbox_id=?
               AND source_channel='workspace_chat'
               AND raw_reference IN ({placeholders})
               AND status='active'
             ORDER BY source_id
            """,
            (client_id, scope.sandbox_id, *message_params),
        )
        for source in source_rows:
            changed = revoke_active_source_in_transaction(
                transaction_conn,
                source_id=_text(source["source_id"]),
                expected_lifecycle_version=int(source["lifecycle_version"]),
                revoked_at=timestamp,
                revoked_by=scope.actor_id,
                revoke_reason="chat_message_deleted",
                command_id=command_id,
            )
            if changed != 1:
                raise ChatDeleteConflict("聊天来源状态或代次已变化，删除已回滚")
        counts["sourcesRevoked"] = len(source_rows)

    for table_name, count_key in (
        ("commitments", "commitmentsDeleted"),
        ("risk_signals", "risksDeleted"),
    ):
        if not _table_exists(db, table_name):
            continue
        before = int(
            db.scalar(
                f"""
                SELECT COUNT(*) FROM {table_name}
                 WHERE client_id=? AND source_type='chat_message'
                   AND source_id IN ({placeholders})
                """,
                (client_id, *message_params),
            )
            or 0
        )
        db.execute(
            f"""
            DELETE FROM {table_name}
             WHERE client_id=? AND source_type='chat_message'
               AND source_id IN ({placeholders})
            """,
            (client_id, *message_params),
        )
        counts[count_key] = before

    if _table_exists(db, "historical_reference_links"):
        before = int(
            db.scalar(
                f"""
                SELECT COUNT(*) FROM historical_reference_links
                 WHERE client_id=? AND source_doc_type='chat'
                   AND source_doc_id IN ({placeholders})
                """,
                (client_id, *message_params),
            )
            or 0
        )
        db.execute(
            f"""
            DELETE FROM historical_reference_links
             WHERE client_id=? AND source_doc_type='chat'
               AND source_doc_id IN ({placeholders})
            """,
            (client_id, *message_params),
        )
        counts["historicalLinksDeleted"] = before

    if _table_exists(db, "clarification_records"):
        clarification_rows = db.fetchall(
            """
            SELECT id, status, producer_context_json, resolved_fact_ids_json
              FROM clarification_records
             WHERE scope_type='client' AND scope_id=?
               AND sandbox_id=? AND organization_id=?
            """,
            (client_id, scope.sandbox_id, scope.organization_id),
        )
        pending_ids: list[str] = []
        retained_rows: list[Any] = []
        message_id_set = set(message_ids)
        for row in clarification_rows:
            context = _json_object(row["producer_context_json"])
            if _text(context.get("message_id")) not in message_id_set:
                continue
            if _text(row["status"]) == "answered":
                retained_rows.append(row)
            else:
                pending_ids.append(_text(row["id"]))

        if pending_ids:
            clarification_placeholders = ",".join("?" for _ in pending_ids)
            db.execute(
                f"DELETE FROM clarification_records WHERE id IN ({clarification_placeholders})",
                tuple(pending_ids),
            )
            counts["clarificationsDeleted"] = len(pending_ids)

        # 已经由用户回答并晋级的澄清是正式事实的唯一血缘，不能硬删。保留
        # 澄清记录、标注原聊天来源撤销，并让已解析出的正式事实退出活动读取。
        for row in retained_rows:
            clarification_id = _text(row["id"])
            context = _json_object(row["producer_context_json"])
            context["source_revoked_at"] = timestamp
            context["source_revoked_reason"] = "chat_message_deleted"
            resolved_fact_ids = _json_text_list(row["resolved_fact_ids_json"])
            if resolved_fact_ids and _table_exists(db, "memory_facts"):
                fact_placeholders = ",".join("?" for _ in resolved_fact_ids)
                active_count = int(
                    db.scalar(
                        f"""
                        SELECT COUNT(*) FROM memory_facts
                         WHERE id IN ({fact_placeholders})
                           AND sandbox_id=? AND organization_id=?
                           AND source_type='clarification'
                           AND substr(source_id, 1, length(?) + 1) = ? || ':'
                           AND COALESCE(NULLIF(lifecycle_status, ''), 'active')='active'
                        """,
                        (
                            *resolved_fact_ids,
                            scope.sandbox_id,
                            scope.organization_id,
                            clarification_id,
                            clarification_id,
                        ),
                    )
                    or 0
                )
                db.execute(
                    f"""
                    UPDATE memory_facts
                       SET lifecycle_status='inactive',
                           valid_to=COALESCE(NULLIF(valid_to, ''), ?),
                           updated_at=?
                     WHERE id IN ({fact_placeholders})
                       AND sandbox_id=? AND organization_id=?
                       AND source_type='clarification'
                       AND substr(source_id, 1, length(?) + 1) = ? || ':'
                    """,
                    (
                        timestamp,
                        timestamp,
                        *resolved_fact_ids,
                        scope.sandbox_id,
                        scope.organization_id,
                        clarification_id,
                        clarification_id,
                    ),
                )
                counts["memoryFactsInactivated"] += active_count
            db.execute(
                """
                UPDATE clarification_records
                   SET producer_context_json=?, updated_at=?
                 WHERE id=? AND status='answered'
                """,
                (
                    json.dumps(context, ensure_ascii=False, separators=(",", ":")),
                    timestamp,
                    clarification_id,
                ),
            )
        counts["clarificationsRetained"] = len(retained_rows)

    return counts


def delete_chat_message_pair(
    db: _DbLike,
    *,
    client_id: str,
    message_id: str,
    scope: ChatDeleteActorScope,
    actor_revalidator: ActorRevalidator,
    audit_id: str,
    timestamp: str,
) -> dict[str, Any]:
    client_id = _text(client_id)
    message_id = _text(message_id)
    if not client_id or not message_id:
        raise ChatDeleteNotFound("聊天消息不存在")
    # Schema work must happen before BEGIN IMMEDIATE.  Once a remote-scoped
    # source is revoked, its close message is staged in that same transaction.
    require_team_sync_schema(db)

    def _apply(_conn: Any) -> dict[str, Any]:
        _require_current_actor(db, scope, actor_revalidator)
        client = db.fetchone(
            "SELECT id, sandbox_id FROM clients WHERE id=?",
            (client_id,),
        )
        if client is None or _text(client["sandbox_id"]) != scope.sandbox_id:
            raise ChatDeleteNotFound("当前工作区中不存在这个客户")

        target = db.fetchone(
            """
            SELECT m.id, m.thread_id, m.role, m.created_at, t.client_id
              FROM chat_messages m
              JOIN chat_threads t ON t.id=m.thread_id
             WHERE m.id=?
            """,
            (message_id,),
        )
        if target is None:
            receipt = _already_deleted_receipt(
                db,
                client_id=client_id,
                message_id=message_id,
                scope=scope,
            )
            if receipt is None:
                raise ChatDeleteNotFound("当前客户中不存在这条聊天消息")
            return {
                "clientId": client_id,
                "threadId": _text(receipt.get("threadId")),
                "deletedIds": [],
                "threadDeleted": bool(receipt.get("threadDeleted")),
                "alreadyDeleted": True,
            }
        if _text(target["client_id"]) != client_id:
            raise ChatDeleteNotFound("聊天消息属于其他客户")

        thread_id = _text(target["thread_id"])
        run_rows = db.fetchall(
            """
            SELECT user_message_id, assistant_message_id
              FROM client_analysis_runs
             WHERE client_id=? AND thread_id=?
               AND (user_message_id=? OR assistant_message_id=?)
            """,
            (client_id, thread_id, message_id, message_id),
        )
        explicit_pairs = {
            (_text(row["user_message_id"]), _text(row["assistant_message_id"]))
            for row in run_rows
            if _text(row["user_message_id"]) and _text(row["assistant_message_id"])
        }
        if len(explicit_pairs) > 1:
            raise ChatDeleteConflict("聊天消息存在冲突配对，请先修复线程关系")
        if explicit_pairs:
            user_message_id, assistant_message_id = next(iter(explicit_pairs))
            pair_rows = db.fetchall(
                """
                SELECT id, role FROM chat_messages
                 WHERE thread_id=? AND id IN (?, ?)
                """,
                (thread_id, user_message_id, assistant_message_id),
            )
            roles_by_id = {_text(row["id"]): _text(row["role"]) for row in pair_rows}
            if roles_by_id != {
                user_message_id: "user",
                assistant_message_id: "assistant",
            }:
                raise ChatDeleteConflict("聊天显式配对不完整，已停止删除")
            deleted_ids = [user_message_id, assistant_message_id]
        else:
            # 历史数据可能早于 analysis run。只有线程恰好就是一个完整问答对
            # 时才允许安全退化；多轮线程绝不再按时间邻近猜配对。
            thread_rows = db.fetchall(
                "SELECT id, role FROM chat_messages WHERE thread_id=? ORDER BY created_at, id",
                (thread_id,),
            )
            if len(thread_rows) != 2:
                raise ChatDeleteConflict("旧线程缺少明确问答配对，已停止删除以避免误删")
            role_ids = {_text(row["role"]): _text(row["id"]) for row in thread_rows}
            if set(role_ids) != {"user", "assistant"} or message_id not in set(
                role_ids.values()
            ):
                raise ChatDeleteConflict("旧线程问答关系不完整，已停止删除")
            deleted_ids = [role_ids["user"], role_ids["assistant"]]

        reverse_counts = _delete_reverse_ingest(
            db,
            transaction_conn=_conn,
            client_id=client_id,
            message_ids=deleted_ids,
            scope=scope,
            timestamp=timestamp,
            command_id=audit_id,
        )
        placeholders = ",".join("?" for _ in deleted_ids)
        db.execute(
            f"DELETE FROM chat_messages WHERE id IN ({placeholders})",
            tuple(deleted_ids),
        )
        # 线程记忆是可重建投影。问答被删除后必须整体失效，不能继续把旧摘要
        # 喂给下一次回答。
        db.execute(
            "DELETE FROM chat_thread_memory_packs WHERE thread_id=? AND client_id=?",
            (thread_id, client_id),
        )

        remaining = int(
            db.scalar("SELECT COUNT(*) FROM chat_messages WHERE thread_id=?", (thread_id,))
            or 0
        )
        thread_deleted = remaining == 0
        if thread_deleted:
            db.execute(
                "DELETE FROM chat_threads WHERE id=? AND client_id=?",
                (thread_id, client_id),
            )
        else:
            db.execute(
                "UPDATE chat_threads SET updated_at=? WHERE id=? AND client_id=?",
                (timestamp, thread_id, client_id),
            )

        audit_detail: dict[str, Any] = {
            "receiptVersion": "chat-delete-v1",
            "receiptState": "committed",
            "requestMessageId": message_id,
            "clientId": client_id,
            "threadId": thread_id,
            "deletedIds": deleted_ids,
            "threadDeleted": thread_deleted,
            "sandboxId": scope.sandbox_id,
            "organizationId": scope.organization_id,
            "workspaceKind": scope.workspace_kind,
            "actorId": scope.actor_id,
            "reverseIngest": reverse_counts,
        }
        db.execute(
            """
            INSERT INTO activity_logs(
                id, actor_name, action, entity_type, entity_id, detail_json, created_at
            ) VALUES(?, ?, 'workspace.chat.delete_message_pair',
                     'chat_message', ?, ?, ?)
            """,
            (
                audit_id,
                scope.actor_name,
                message_id,
                json.dumps(audit_detail, ensure_ascii=False, separators=(",", ":")),
                timestamp,
            ),
        )
        return audit_detail

    return dict(db.run_in_transaction(_apply, mode="IMMEDIATE"))
