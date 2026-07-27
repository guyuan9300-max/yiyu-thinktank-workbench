"""实体金标与战略研判的领域专用命令门。

这两个入口会改变后续检索、叙事和任务所采用的身份/判断，不能按普通
``id -> UPDATE`` 处理。每条命令都在一个 ``BEGIN IMMEDIATE`` 事务内重新
核验冻结的工作区、客户、执行者、来源和关联对象；失败时整个命令回滚。

本模块复用现有实体、研判和审阅表，不引入万能表，也不猜测缺失的权限关系。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Literal, Protocol, TypeVar

from app.services.business_command_gate import build_revision_token, normalize_expected_revision
from app.services.entity_merger import merge_entities


_T = TypeVar("_T")


class _Database(Protocol):
    def run_in_transaction(self, callback, mode: str = "IMMEDIATE") -> Any: ...


@dataclass(frozen=True)
class CommandActor:
    user_id: str
    role: str
    account_active: bool
    membership_active: bool


@dataclass(frozen=True)
class CommandScope:
    sandbox_id: str
    organization_id: str


class EntityStrategicCommandError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


_WRITER_ROLES = frozenset(
    {"local_owner", "ceo", "admin", "owner", "manager", "employee", "member"}
)


def _require_actor(actor: CommandActor) -> str:
    actor_id = str(actor.user_id or "").strip()
    if not actor_id:
        raise EntityStrategicCommandError(401, "当前组织身份未验证。")
    if not actor.account_active or not actor.membership_active:
        raise EntityStrategicCommandError(403, "当前成员身份已失效。")
    if str(actor.role or "").strip().lower() not in _WRITER_ROLES:
        raise EntityStrategicCommandError(403, "当前成员没有执行此命令的权限。")
    return actor_id


def _require_client_scope(conn, client_id: str, scope: CommandScope) -> None:
    row = conn.execute(
        """
        SELECT c.id, c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
        FROM clients c
        JOIN sandboxes s ON s.id=c.sandbox_id
        WHERE c.id=?
        LIMIT 1
        """,
        (client_id,),
    ).fetchone()
    if row is None:
        raise EntityStrategicCommandError(404, "客户不存在。")
    if str(row["sandbox_id"] or "") != str(scope.sandbox_id or ""):
        raise EntityStrategicCommandError(404, "业务对象不在当前工作区。")
    expected_org = str(scope.organization_id or "").strip()
    if expected_org and str(row["organization_id"] or "") != expected_org:
        raise EntityStrategicCommandError(404, "业务对象不在当前组织。")


def merge_entity_command(
    db: _Database,
    *,
    scope: CommandScope,
    actor: CommandActor,
    merged_id: str,
    surviving_id: str,
    merge_reason: str,
) -> dict[str, int]:
    """在同一事务内验证归属并完成实体合并。"""

    actor_id = _require_actor(actor)

    def _apply(conn):
        if not merged_id or not surviving_id:
            raise EntityStrategicCommandError(400, "实体 ID 不能为空。")
        if merged_id == surviving_id:
            raise EntityStrategicCommandError(400, "不能把实体合并到自身。")
        rows = conn.execute(
            "SELECT id, client_id, status FROM entities WHERE id IN (?, ?)",
            (merged_id, surviving_id),
        ).fetchall()
        by_id = {str(row["id"]): row for row in rows}
        if set(by_id) != {merged_id, surviving_id}:
            raise EntityStrategicCommandError(404, "实体不存在。")
        client_id = str(by_id[merged_id]["client_id"] or "")
        if str(by_id[surviving_id]["client_id"] or "") != client_id:
            raise EntityStrategicCommandError(400, "两个实体必须属于同一客户。")
        _require_client_scope(conn, client_id, scope)
        if any(str(by_id[item]["status"] or "") != "active" for item in by_id):
            raise EntityStrategicCommandError(409, "实体状态已经变化，请刷新后重试。")
        try:
            return merge_entities(
                conn,
                client_id=client_id,
                surviving_id=surviving_id,
                merged_id=merged_id,
                merge_reason=merge_reason,
                merged_by=actor_id,
            )
        except ValueError as exc:
            raise EntityStrategicCommandError(400, str(exc)) from exc

    return dict(db.run_in_transaction(_apply, mode="IMMEDIATE"))


def verify_entity_command(
    db: _Database,
    *,
    scope: CommandScope,
    actor: CommandActor,
    entity_id: str,
    status: Literal["canonical", "noise", "alias_of"],
    alias_target_id: str | None,
    reason: str,
    now: str,
) -> dict[str, object]:
    """原子执行实体金标；别名合并的验证和全部副作用同进退。"""

    actor_id = _require_actor(actor)

    def _apply(conn):
        row = conn.execute(
            "SELECT id, client_id, status FROM entities WHERE id=? LIMIT 1",
            (entity_id,),
        ).fetchone()
        if row is None:
            raise EntityStrategicCommandError(404, "实体不存在。")
        client_id = str(row["client_id"] or "")
        _require_client_scope(conn, client_id, scope)
        if str(row["status"] or "") != "active":
            raise EntityStrategicCommandError(409, "实体状态已经变化，请刷新后重试。")

        if status == "canonical":
            changed = conn.execute(
                """
                UPDATE entities SET verified_status='verified_canonical',
                    verified_by=?, verified_at=?, updated_at=?
                WHERE id=? AND client_id=? AND status='active'
                """,
                (actor_id, now, now, entity_id, client_id),
            ).rowcount
            if changed != 1:
                raise EntityStrategicCommandError(409, "实体已经被其他审阅者处理。")
            return {"entityId": entity_id, "verifiedStatus": "verified_canonical", "verifiedAt": now}

        if status == "noise":
            changed = conn.execute(
                """
                UPDATE entities SET verified_status='verified_noise',
                    verified_by=?, verified_at=?, status='ignored', updated_at=?
                WHERE id=? AND client_id=? AND status='active'
                """,
                (actor_id, now, now, entity_id, client_id),
            ).rowcount
            if changed != 1:
                raise EntityStrategicCommandError(409, "实体已经被其他审阅者处理。")
            return {"entityId": entity_id, "verifiedStatus": "verified_noise", "verifiedAt": now}

        target_id = str(alias_target_id or "").strip()
        if not target_id:
            raise EntityStrategicCommandError(400, "alias_of 时必须提供 alias_target_id。")
        if target_id == entity_id:
            # 必须在任何金标或合并副作用之前拒绝。
            raise EntityStrategicCommandError(400, "不能把实体标为自身的别名。")
        target = conn.execute(
            "SELECT id, client_id, status FROM entities WHERE id=? LIMIT 1",
            (target_id,),
        ).fetchone()
        if target is None:
            raise EntityStrategicCommandError(404, "别名目标不存在。")
        if str(target["client_id"] or "") != client_id:
            raise EntityStrategicCommandError(400, "别名目标必须属于同一客户。")
        if str(target["status"] or "") != "active":
            raise EntityStrategicCommandError(409, "别名目标状态已经变化。")
        try:
            result = merge_entities(
                conn,
                client_id=client_id,
                surviving_id=target_id,
                merged_id=entity_id,
                merge_reason=f"human verify alias_of (by {actor_id}): {reason}",
                merged_by=actor_id,
            )
        except ValueError as exc:
            raise EntityStrategicCommandError(400, str(exc)) from exc
        conn.execute(
            """
            UPDATE entities SET verified_status=?, verified_by=?, verified_at=?, updated_at=?
            WHERE id=? AND client_id=?
            """,
            (
                f"verified_alias_of:{target_id}", actor_id, now, now, entity_id, client_id,
            ),
        )
        conn.execute(
            """
            UPDATE entities SET verified_status='verified_canonical', verified_by=?,
                verified_at=?, updated_at=? WHERE id=? AND client_id=?
            """,
            (
                actor_id, now, now, target_id, client_id,
            ),
        )
        return {
            "entityId": entity_id,
            "verifiedStatus": f"verified_alias_of:{target_id}",
            "verifiedAt": now,
            "mergedInto": target_id,
            "mentionsMoved": int(result.get("mentions_moved", 0)),
            "factsMoved": int(result.get("facts_moved", 0)),
        }

    return dict(db.run_in_transaction(_apply, mode="IMMEDIATE"))


def strategic_review_revision(row: Any) -> str:
    """基于现有字段构造稳定版本，无需新增 schema 列。"""

    return build_revision_token(
        namespace="strategic-thought-review-v1",
        values=(
            row["id"], row["thought_id"], row["client_id"], row["status"],
            row["note"], row["task_id"], row["judgment_id"], row["source_type"],
            row["source_id"], row["reviewed_by_id"], row["reviewed_at"], row["updated_at"],
        ),
    )


def _require_thought_sources_current(conn, thought_row: Any, scope: CommandScope) -> None:
    raw = str(thought_row["source_refs_json"] or "").strip()
    if not raw:
        return
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise EntityStrategicCommandError(422, "研判来源记录损坏，不能执行采纳。") from exc
    if not isinstance(parsed, list):
        raise EntityStrategicCommandError(422, "研判来源记录格式无效。")
    source_ids: set[str] = set()
    for item in parsed:
        if not isinstance(item, dict):
            continue
        source_type = str(item.get("sourceType") or "").strip()
        source_id = str(item.get("sourceId") or "").strip()
        if source_type == "source_registry" or source_id.startswith(("source_", "src_")):
            if not source_id:
                raise EntityStrategicCommandError(422, "研判来源缺少有效回执。")
            source_ids.add(source_id)
    for source_id in source_ids:
        source = conn.execute(
            """
            SELECT client_id, sandbox_id, COALESCE(org_id, '') AS org_id, status
            FROM source_registry WHERE source_id=? LIMIT 1
            """,
            (source_id,),
        ).fetchone()
        if (
            source is None
            or str(source["status"] or "") != "active"
            or str(source["client_id"] or "") != str(thought_row["client_id"] or "")
            or str(source["sandbox_id"] or "") != str(scope.sandbox_id or "")
            or (
                str(scope.organization_id or "").strip()
                and str(source["org_id"] or "") != str(scope.organization_id or "").strip()
            )
        ):
            raise EntityStrategicCommandError(409, "研判来源已经撤权或不属于当前范围。")


def update_strategic_thought_state_command(
    db: _Database,
    *,
    scope: CommandScope,
    actor: CommandActor,
    thought_id: str,
    action: Literal["favorite", "unfavorite", "delete", "restore"],
    now: str,
) -> Any:
    """收藏/删除也必须服从当前工作区，不能凭旧 ID 穿透。"""

    _require_actor(actor)

    def _apply(conn):
        row = conn.execute(
            "SELECT * FROM strategic_thought_insights WHERE id=? LIMIT 1", (thought_id,)
        ).fetchone()
        if row is None:
            raise EntityStrategicCommandError(404, "研判不存在。")
        client_id = str(row["client_id"] or "")
        if not client_id:
            raise EntityStrategicCommandError(409, "系统级研判尚无可验证客户范围。")
        _require_client_scope(conn, client_id, scope)
        column, value = {
            "favorite": ("is_favorite", 1),
            "unfavorite": ("is_favorite", 0),
            "delete": ("is_deleted", 1),
            "restore": ("is_deleted", 0),
        }[action]
        conn.execute(
            f"UPDATE strategic_thought_insights SET {column}=?, updated_at=? WHERE id=? AND client_id=?",
            (value, now, thought_id, client_id),
        )
        return conn.execute(
            "SELECT * FROM strategic_thought_insights WHERE id=? AND client_id=?",
            (thought_id, client_id),
        ).fetchone()

    return db.run_in_transaction(_apply, mode="IMMEDIATE")


def review_strategic_thought_command(
    db: _Database,
    *,
    scope: CommandScope,
    actor: CommandActor,
    thought_id: str,
    action: Literal["confirm", "dismiss", "mark_task_created"],
    task_id: str | None,
    expected_revision: object,
    write: Callable[[Any, str], _T],
) -> _T:
    """事务内重验来源、任务和终态，再调用已有审阅写入逻辑。"""

    actor_id = _require_actor(actor)

    def _apply(conn):
        thought = conn.execute(
            "SELECT * FROM strategic_thought_insights WHERE id=? LIMIT 1", (thought_id,)
        ).fetchone()
        if thought is None:
            raise EntityStrategicCommandError(404, "研判不存在。")
        client_id = str(thought["client_id"] or "")
        if not client_id:
            raise EntityStrategicCommandError(409, "系统级研判尚无可验证客户范围。")
        _require_client_scope(conn, client_id, scope)
        _require_thought_sources_current(conn, thought, scope)

        normalized_task_id = str(task_id or "").strip()
        if action == "mark_task_created":
            if not normalized_task_id:
                raise EntityStrategicCommandError(400, "mark_task_created 必须提供 taskId。")
            task = conn.execute(
                "SELECT id, client_id FROM tasks WHERE id=? LIMIT 1", (normalized_task_id,)
            ).fetchone()
            if task is None or str(task["client_id"] or "") != client_id:
                raise EntityStrategicCommandError(404, "关联任务不存在或不属于同一客户。")

        existing = conn.execute(
            "SELECT * FROM strategic_thought_reviews WHERE thought_id=? LIMIT 1",
            (thought_id,),
        ).fetchone()
        normalized_revision = normalize_expected_revision(
            str(expected_revision) if expected_revision is not None else None
        )
        if existing is not None:
            # 当前三个状态都是人工裁决/业务联动终态。旧页面不能用另一动作覆写，
            # 即使它带着初始 revision=1；事务锁提供 CAS 的互斥边界。
            if normalized_revision and normalized_revision != strategic_review_revision(existing):
                raise EntityStrategicCommandError(409, "研判审阅版本已经变化，请刷新后重试。")
            raise EntityStrategicCommandError(409, "研判已经审阅，不能被旧页面覆盖。")
        if normalized_revision and normalized_revision != "1":
            raise EntityStrategicCommandError(409, "研判审阅版本已经变化，请刷新后重试。")
        return write(thought, actor_id)

    return db.run_in_transaction(_apply, mode="IMMEDIATE")


__all__ = [
    "CommandActor",
    "CommandScope",
    "EntityStrategicCommandError",
    "merge_entity_command",
    "review_strategic_thought_command",
    "strategic_review_revision",
    "update_strategic_thought_state_command",
    "verify_entity_command",
]
