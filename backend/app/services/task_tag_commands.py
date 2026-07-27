"""任务标签领域命令。

标签不是一张脱离任务的设置表：公共标签属于一个组织工作区，个人标签属于
一个已经验证的成员，任务只允许引用当前成员可见的标签。这里把权限复核、
并发去重、标签写入和删除后的任务引用收敛放进 ``BEGIN IMMEDIATE``，避免
前台一次成功动作在数据库里留下两套或半套事实。

本模块只复用 ``task_tags`` 与 ``tasks`` 两个既有领域表，不新增万能表，也不
修改数据库结构。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Protocol


class _Database(Protocol):
    def run_in_transaction(self, callback, mode: str = "IMMEDIATE") -> Any: ...

    def fetchall(self, query: str, params: tuple = ()) -> list[Any]: ...


@dataclass(frozen=True)
class TaskTagActor:
    user_id: str
    role: str
    account_active: bool
    membership_active: bool


@dataclass(frozen=True)
class TaskTagScope:
    sandbox_id: str
    organization_id: str


class TaskTagCommandError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


_MEMBER_ROLES = frozenset(
    {"local_owner", "ceo", "admin", "owner", "manager", "employee", "member"}
)
_PUBLIC_TAG_MANAGER_ROLES = frozenset({"local_owner", "admin"})


def _require_actor(actor: TaskTagActor) -> str:
    actor_id = str(actor.user_id or "").strip()
    if not actor_id:
        raise TaskTagCommandError(401, "当前组织身份未验证，不能修改任务标签。")
    if not actor.account_active or not actor.membership_active:
        raise TaskTagCommandError(403, "当前成员身份已经失效，不能修改任务标签。")
    if str(actor.role or "").strip().lower() not in _MEMBER_ROLES:
        raise TaskTagCommandError(403, "当前成员没有维护任务标签的权限。")
    return actor_id


def _require_scope(scope: TaskTagScope) -> tuple[str, str]:
    sandbox_id = str(scope.sandbox_id or "").strip()
    if not sandbox_id:
        raise TaskTagCommandError(404, "当前工作区不存在。")
    return sandbox_id, str(scope.organization_id or "").strip()


def _can_manage_public_tags(actor: TaskTagActor) -> bool:
    return str(actor.role or "").strip().lower() in _PUBLIC_TAG_MANAGER_ROLES


def _require_public_manager(actor: TaskTagActor) -> None:
    if not _can_manage_public_tags(actor):
        raise TaskTagCommandError(403, "只有组织管理员可以维护公共标签。")


def _row_dict(row: Any) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _normalized_name(name: str) -> str:
    value = " ".join(str(name or "").strip().split())
    if not value:
        raise TaskTagCommandError(400, "标签名称不能为空。")
    return value


def _load_scoped_tag(conn, *, tag_id: str, sandbox_id: str):
    return conn.execute(
        """
        SELECT * FROM task_tags
        WHERE id = ? AND COALESCE(sandbox_id, '') = ?
        LIMIT 1
        """,
        (str(tag_id or "").strip(), sandbox_id),
    ).fetchone()


def _require_tag_manager(row: Any, actor: TaskTagActor, actor_id: str) -> None:
    if str(row["scope"] or "org") == "org":
        _require_public_manager(actor)
        return
    if str(row["owner_operator_id"] or "").strip() != actor_id:
        # Direct-id probes intentionally do not reveal another member's tag.
        raise TaskTagCommandError(404, "标签不存在。")


def list_visible_task_tags(
    db: _Database,
    *,
    scope: TaskTagScope,
    actor: TaskTagActor,
) -> list[dict[str, Any]]:
    actor_id = _require_actor(actor)
    sandbox_id, _ = _require_scope(scope)
    rows = db.fetchall(
        """
        SELECT * FROM task_tags
        WHERE COALESCE(sandbox_id, '') = ?
          AND (scope = 'org' OR (scope = 'self' AND owner_operator_id = ?))
        ORDER BY CASE WHEN archived_at IS NULL OR archived_at = '' THEN 0 ELSE 1 END,
                 CASE scope WHEN 'org' THEN 0 ELSE 1 END,
                 name COLLATE NOCASE ASC,
                 id ASC
        """,
        (sandbox_id, actor_id),
    )
    return [_row_dict(row) for row in rows]


def create_task_tag(
    db: _Database,
    *,
    scope: TaskTagScope,
    actor: TaskTagActor,
    name: str,
    tag_scope: str,
    color: str | None,
    now: str,
    new_id: Callable[[str], str],
    created_by: str,
) -> dict[str, Any]:
    actor_id = _require_actor(actor)
    sandbox_id, organization_id = _require_scope(scope)
    normalized_scope = str(tag_scope or "org").strip()
    if normalized_scope not in {"org", "self"}:
        raise TaskTagCommandError(400, "标签范围无效。")
    if normalized_scope == "org":
        _require_public_manager(actor)
    normalized_name = _normalized_name(name)
    owner_id = actor_id if normalized_scope == "self" else ""
    resolved_color = str(color or ("#9CA3AF" if normalized_scope == "self" else "#5B7BFE"))

    def _apply(conn):
        existing = conn.execute(
            """
            SELECT * FROM task_tags
            WHERE COALESCE(sandbox_id, '') = ?
              AND scope = ?
              AND owner_operator_id = ?
              AND name = ? COLLATE NOCASE
            ORDER BY created_at ASC, id ASC
            LIMIT 1
            """,
            (sandbox_id, normalized_scope, owner_id, normalized_name),
        ).fetchone()
        if existing is not None:
            conn.execute(
                """
                UPDATE task_tags
                SET color = ?, archived_at = NULL, updated_at = ?,
                    organization_id = CASE
                        WHEN ? != '' THEN ? ELSE organization_id END
                WHERE id = ? AND COALESCE(sandbox_id, '') = ?
                """,
                (
                    resolved_color,
                    now,
                    organization_id,
                    organization_id,
                    str(existing["id"]),
                    sandbox_id,
                ),
            )
            refreshed = _load_scoped_tag(
                conn, tag_id=str(existing["id"]), sandbox_id=sandbox_id
            )
            assert refreshed is not None
            return _row_dict(refreshed)

        tag_id = new_id("tag")
        conn.execute(
            """
            INSERT INTO task_tags(
                id, sandbox_id, organization_id, name, scope, color,
                owner_operator_id, created_by, created_at, updated_at, archived_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                tag_id,
                sandbox_id,
                organization_id,
                normalized_name,
                normalized_scope,
                resolved_color,
                owner_id,
                str(created_by or actor_id),
                now,
                now,
            ),
        )
        created = _load_scoped_tag(conn, tag_id=tag_id, sandbox_id=sandbox_id)
        assert created is not None
        return _row_dict(created)

    return dict(db.run_in_transaction(_apply, mode="IMMEDIATE"))


def update_task_tag(
    db: _Database,
    *,
    scope: TaskTagScope,
    actor: TaskTagActor,
    tag_id: str,
    name: str,
    tag_scope: str,
    color: str | None,
    archived: bool | None,
    now: str,
) -> dict[str, Any]:
    actor_id = _require_actor(actor)
    sandbox_id, organization_id = _require_scope(scope)
    normalized_scope = str(tag_scope or "org").strip()
    if normalized_scope not in {"org", "self"}:
        raise TaskTagCommandError(400, "标签范围无效。")
    normalized_name = _normalized_name(name)

    def _apply(conn):
        row = _load_scoped_tag(conn, tag_id=tag_id, sandbox_id=sandbox_id)
        if row is None:
            raise TaskTagCommandError(404, "标签不存在。")
        _require_tag_manager(row, actor, actor_id)
        if normalized_scope == "org":
            _require_public_manager(actor)
            next_owner_id = ""
        else:
            # 管理员把公共标签改为个人标签时，个人归属明确落到当前管理员；
            # 普通成员只能继续维护自己的个人标签。
            next_owner_id = actor_id

        conflict = conn.execute(
            """
            SELECT id FROM task_tags
            WHERE COALESCE(sandbox_id, '') = ?
              AND scope = ? AND owner_operator_id = ?
              AND name = ? COLLATE NOCASE AND id != ?
            LIMIT 1
            """,
            (sandbox_id, normalized_scope, next_owner_id, normalized_name, tag_id),
        ).fetchone()
        if conflict is not None:
            raise TaskTagCommandError(409, "当前范围已经存在同名标签。")
        archived_at = now if archived is True else None
        if archived is None:
            archived_at = row["archived_at"]
        changed = conn.execute(
            """
            UPDATE task_tags
            SET name = ?, color = ?, scope = ?, owner_operator_id = ?,
                organization_id = ?, archived_at = ?, updated_at = ?
            WHERE id = ? AND COALESCE(sandbox_id, '') = ?
            """,
            (
                normalized_name,
                str(color or row["color"] or "#5B7BFE"),
                normalized_scope,
                next_owner_id,
                organization_id,
                archived_at,
                now,
                tag_id,
                sandbox_id,
            ),
        ).rowcount
        if changed != 1:
            raise TaskTagCommandError(409, "标签状态已经变化，请刷新后重试。")
        updated = _load_scoped_tag(conn, tag_id=tag_id, sandbox_id=sandbox_id)
        assert updated is not None

        # 标签改名后，任务的展示名称与权威标签同步，不保留旧名字。
        _converge_task_references(
            conn,
            sandbox_id=sandbox_id,
            changed_tag_id=tag_id,
            delete_tag=False,
            now=now,
        )
        return _row_dict(updated)

    return dict(db.run_in_transaction(_apply, mode="IMMEDIATE"))


def _parse_tag_ids(raw: Any) -> list[str]:
    try:
        parsed = json.loads(str(raw or "[]"))
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    result: list[str] = []
    for item in parsed:
        value = str(item or "").strip()
        if value and value not in result:
            result.append(value)
    return result


def _converge_task_references(
    conn,
    *,
    sandbox_id: str,
    changed_tag_id: str,
    delete_tag: bool,
    now: str,
) -> None:
    tasks = conn.execute(
        """
        SELECT id, tag_ids_json FROM tasks
        WHERE COALESCE(sandbox_id, '') = ?
        """,
        (sandbox_id,),
    ).fetchall()
    for task in tasks:
        stored_ids = _parse_tag_ids(task["tag_ids_json"])
        if changed_tag_id not in stored_ids:
            continue
        next_ids = [item for item in stored_ids if not (delete_tag and item == changed_tag_id)]
        if next_ids:
            placeholders = ",".join("?" for _ in next_ids)
            rows = conn.execute(
                f"""
                SELECT id, name FROM task_tags
                WHERE COALESCE(sandbox_id, '') = ?
                  AND id IN ({placeholders})
                """,
                (sandbox_id, *next_ids),
            ).fetchall()
            by_id = {str(row["id"]): str(row["name"] or "") for row in rows}
            next_ids = [item for item in next_ids if item in by_id]
            next_names = [by_id[item] for item in next_ids]
        else:
            next_names = []
        conn.execute(
            """
            UPDATE tasks
            SET tag_ids_json = ?, tags_json = ?, updated_at = ?
            WHERE id = ? AND COALESCE(sandbox_id, '') = ?
            """,
            (
                json.dumps(next_ids, ensure_ascii=False),
                json.dumps(next_names, ensure_ascii=False),
                now,
                str(task["id"]),
                sandbox_id,
            ),
        )


def delete_task_tag(
    db: _Database,
    *,
    scope: TaskTagScope,
    actor: TaskTagActor,
    tag_id: str,
    now: str,
) -> None:
    actor_id = _require_actor(actor)
    sandbox_id, _ = _require_scope(scope)

    def _apply(conn):
        row = _load_scoped_tag(conn, tag_id=tag_id, sandbox_id=sandbox_id)
        if row is None:
            raise TaskTagCommandError(404, "标签不存在。")
        _require_tag_manager(row, actor, actor_id)
        _converge_task_references(
            conn,
            sandbox_id=sandbox_id,
            changed_tag_id=tag_id,
            delete_tag=True,
            now=now,
        )
        changed = conn.execute(
            """
            DELETE FROM task_tags
            WHERE id = ? AND COALESCE(sandbox_id, '') = ?
            """,
            (tag_id, sandbox_id),
        ).rowcount
        if changed != 1:
            raise TaskTagCommandError(409, "标签状态已经变化，请刷新后重试。")

    db.run_in_transaction(_apply, mode="IMMEDIATE")


def resolve_reachable_task_tags(
    db: _Database,
    *,
    scope: TaskTagScope,
    actor: TaskTagActor,
    tag_ids: list[str] | None,
    legacy_names: list[str] | None = None,
) -> list[dict[str, Any]]:
    """按前台顺序解析任务标签；任何不可达 ID 都整次拒绝，绝不静默丢标签。"""

    actor_id = _require_actor(actor)
    sandbox_id, _ = _require_scope(scope)
    requested: list[str] = []
    for item in tag_ids or []:
        value = str(item or "").strip()
        if value and value not in requested:
            requested.append(value)
    requested_names: list[str] = []
    for item in legacy_names or []:
        value = " ".join(str(item or "").strip().split())
        if value and value.casefold() not in {name.casefold() for name in requested_names}:
            requested_names.append(value)
    if not requested and not requested_names:
        return []

    def _apply(conn):
        if requested:
            placeholders = ",".join("?" for _ in requested)
            rows = conn.execute(
                f"""
                SELECT * FROM task_tags
                WHERE COALESCE(sandbox_id, '') = ?
                  AND id IN ({placeholders})
                  AND (scope = 'org' OR (scope = 'self' AND owner_operator_id = ?))
                  AND (archived_at IS NULL OR archived_at = '')
                """,
                (sandbox_id, *requested, actor_id),
            ).fetchall()
        else:
            rows = []
        by_id = {str(row["id"]): row for row in rows}
        missing = [item for item in requested if item not in by_id]
        if missing:
            raise TaskTagCommandError(422, "所选标签已经失效或不属于当前工作区，请刷新后重试。")
        result = [_row_dict(by_id[item]) for item in requested]
        if requested_names:
            visible_rows = conn.execute(
                """
                SELECT * FROM task_tags
                WHERE COALESCE(sandbox_id, '') = ?
                  AND (scope = 'org' OR (scope = 'self' AND owner_operator_id = ?))
                  AND (archived_at IS NULL OR archived_at = '')
                ORDER BY CASE scope WHEN 'self' THEN 0 ELSE 1 END, id ASC
                """,
                (sandbox_id, actor_id),
            ).fetchall()
            by_name: dict[str, Any] = {}
            for row in visible_rows:
                by_name.setdefault(str(row["name"] or "").casefold(), row)
            unresolved = [name for name in requested_names if name.casefold() not in by_name]
            if unresolved:
                raise TaskTagCommandError(422, "旧版标签名称没有对应当前标签，请先在标签库中确认。")
            seen_ids = {str(item["id"]) for item in result}
            for name in requested_names:
                row = by_name[name.casefold()]
                if str(row["id"]) not in seen_ids:
                    result.append(_row_dict(row))
                    seen_ids.add(str(row["id"]))
        return result

    return list(db.run_in_transaction(_apply, mode="IMMEDIATE"))
