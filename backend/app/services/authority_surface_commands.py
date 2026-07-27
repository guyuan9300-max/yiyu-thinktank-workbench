"""术语和事实权威面的领域命令门。

这些入口不是普通 CRUD。它们会改变后续问答、叙事和任务执行所采用的
"当前真相"，所以每次写入都必须在同一个 ``BEGIN IMMEDIATE`` 事务里重新
验证工作区、客户、执行者、对象归属、来源状态和终态。调用者提供的
``verifiedBy`` 等展示字段永远不参与授权，也不会成为审计执行者。

本模块只服务三个明确领域命令：采纳术语属性、处理字典漂移、裁决事实矛盾。
它不创建万能业务表，也不改变现有 schema。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from app.services.business_command_gate import build_revision_token, normalize_expected_revision


class _Database(Protocol):
    def run_in_transaction(self, callback, mode: str = "IMMEDIATE") -> Any: ...


class AuthorityCapability(str, Enum):
    GLOSSARY_VERIFY = "glossary_verify"
    GLOSSARY_DRIFT_RESOLVE = "glossary_drift_resolve"
    CONTRADICTION_REVIEW = "contradiction_review"


@dataclass(frozen=True)
class AuthorityActor:
    user_id: str
    role: str
    account_active: bool
    membership_active: bool
    capabilities: frozenset[AuthorityCapability] = field(default_factory=frozenset)


@dataclass(frozen=True)
class AuthorityScope:
    sandbox_id: str
    organization_id: str


class AuthorityCommandError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


_ADJUDICATOR_ROLES = frozenset(
    {"local_owner", "ceo", "admin", "owner", "manager", "employee", "member"}
)


def authority_capabilities_for_role(role: str) -> frozenset[AuthorityCapability]:
    if str(role or "").strip().lower() in _ADJUDICATOR_ROLES:
        return frozenset(AuthorityCapability)
    return frozenset()


def _require_actor(actor: AuthorityActor, capability: AuthorityCapability) -> str:
    actor_id = str(actor.user_id or "").strip()
    if not actor_id:
        raise AuthorityCommandError(401, "当前组织身份未验证。")
    if not actor.account_active or not actor.membership_active:
        raise AuthorityCommandError(403, "当前成员身份已失效。")
    if capability not in actor.capabilities:
        raise AuthorityCommandError(403, "当前成员没有事实裁决权限。")
    return actor_id


def require_authority_capability(
    actor: AuthorityActor,
    capability: AuthorityCapability,
) -> str:
    """Public preflight for endpoints whose service performs a bounded bulk command."""

    return _require_actor(actor, capability)


def _require_client_scope(conn, client_id: str, scope: AuthorityScope) -> None:
    row = conn.execute(
        """
        SELECT c.id, c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
        FROM clients c
        JOIN sandboxes s ON s.id = c.sandbox_id
        WHERE c.id = ?
        LIMIT 1
        """,
        (client_id,),
    ).fetchone()
    if row is None:
        raise AuthorityCommandError(404, "客户不存在。")
    if str(row["sandbox_id"] or "") != str(scope.sandbox_id or ""):
        raise AuthorityCommandError(404, "业务对象不在当前工作区。")
    expected_org = str(scope.organization_id or "").strip()
    if expected_org and str(row["organization_id"] or "") != expected_org:
        raise AuthorityCommandError(404, "业务对象不在当前组织。")


def glossary_attribute_revision(row: Any) -> str:
    return build_revision_token(
        namespace="glossary-attribute-authority-v1",
        values=(
            row["id"],
            row["client_id"],
            row["term_id"],
            row["attribute_name"],
            row["value_text"],
            row["value_unit"],
            row["scope"],
            row["as_of_date"],
            row["verification_status"],
            row["updated_at"],
        ),
    )


def _require_glossary_revision(row: Any, expected_revision: object) -> None:
    normalized = normalize_expected_revision(
        str(expected_revision) if expected_revision is not None else None
    )
    if not normalized:
        # 兼容尚未发送 revision 的旧前台仍然是安全的：命令只允许 pending ->
        # verified 的单向终态转换，且事务内重验。旧页面不能再次覆盖终态。
        return
    if normalized == glossary_attribute_revision(row):
        return
    # 短兼容窗口：旧前台把从未修改过的初始候选标成 revision=1。只在
    # created_at == updated_at 且仍为 pending 时接受，任何中途改写都会失效。
    if (
        normalized == "1"
        and str(row["verification_status"] or "") == "pending"
        and str(row["created_at"] or "") == str(row["updated_at"] or "")
    ):
        return
    raise AuthorityCommandError(409, "术语候选版本已经变化，请刷新后重试。")


def verify_glossary_attribute(
    db: _Database,
    *,
    scope: AuthorityScope,
    actor: AuthorityActor,
    client_id: str,
    attribute_id: str,
    changes: dict[str, object],
    expected_revision: object = None,
    now: str,
) -> dict[str, object]:
    """单向采纳一条候选，并在同一事务内完成受限任务联动。"""

    actor_id = _require_actor(actor, AuthorityCapability.GLOSSARY_VERIFY)

    def _apply(conn):
        _require_client_scope(conn, client_id, scope)
        row = conn.execute(
            "SELECT * FROM glossary_attributes WHERE id=? AND client_id=? LIMIT 1",
            (attribute_id, client_id),
        ).fetchone()
        if row is None:
            raise AuthorityCommandError(404, "术语属性不存在或不属于当前客户。")
        if str(row["verification_status"] or "") != "pending":
            raise AuthorityCommandError(409, "术语属性已经裁决，请刷新后重试。")
        _require_glossary_revision(row, expected_revision)

        allowed_columns = {
            "termId": "term_id",
            "attributeName": "attribute_name",
            "valueText": "value_text",
            "valueUnit": "value_unit",
            "scope": "scope",
            "asOfDate": "as_of_date",
        }
        if "termId" in changes and changes["termId"] is not None:
            term_id = str(changes["termId"] or "").strip()
            term = conn.execute(
                "SELECT id FROM client_glossary WHERE id=? AND client_id=? LIMIT 1",
                (term_id, client_id),
            ).fetchone()
            if term is None:
                raise AuthorityCommandError(409, "所选术语不属于当前客户。")

        sets: list[str] = []
        params: list[object] = []
        for key, column in allowed_columns.items():
            if key not in changes or changes[key] is None:
                continue
            value = str(changes[key]) if changes[key] != "" else None
            sets.append(f"{column}=?")
            params.append(value)
        sets.extend(
            [
                "verification_status='verified'",
                "verified_by=?",
                "verified_at=?",
                "updated_at=?",
            ]
        )
        params.extend([actor_id, now, now, attribute_id, client_id])
        changed = conn.execute(
            f"UPDATE glossary_attributes SET {', '.join(sets)} "
            "WHERE id=? AND client_id=? AND verification_status='pending'",
            tuple(params),
        ).rowcount
        if changed != 1:
            raise AuthorityCommandError(409, "术语属性已经被其他审阅者处理。")

        adopted = conn.execute(
            "SELECT * FROM glossary_attributes WHERE id=? AND client_id=?",
            (attribute_id, client_id),
        ).fetchone()
        linked_tasks: list[str] = []
        if adopted and str(adopted["value_category"] or "") == "date" and "已完成" in str(
            adopted["value_text"] or ""
        ):
            attribute_name = str(adopted["attribute_name"] or "")
            stopwords = (
                "完成时间",
                "完成日期",
                "完成情况",
                "已完成",
                "完成",
                "deadline",
                "截止",
                "到期",
                "日期",
                "时间",
                "已",
            )
            normalized = attribute_name
            for token in stopwords:
                normalized = normalized.replace(token, " ")
            terms = [
                token.strip()
                for token in re.split(r"[\s,，、/｜|:：;；_\-]+", normalized)
                if len(token.strip()) > 2 and token.strip() not in stopwords
            ]
            if terms:
                tasks = conn.execute(
                    "SELECT id, title FROM tasks "
                    "WHERE client_id=? AND progress_status='todo'",
                    (client_id,),
                ).fetchall()
                for task in tasks:
                    if any(term in str(task["title"] or "") for term in terms):
                        conn.execute(
                            "UPDATE tasks SET status='done', progress_status='done', "
                            "completed_at=COALESCE(completed_at, ?), updated_at=? "
                            "WHERE id=? AND client_id=? AND progress_status='todo'",
                            (now, now, str(task["id"]), client_id),
                        )
                        linked_tasks.append(str(task["id"]))

        return {
            "linked_tasks": linked_tasks,
            "revision": glossary_attribute_revision(adopted),
        }

    return dict(db.run_in_transaction(_apply, mode="IMMEDIATE"))


def reject_glossary_attribute(
    db: _Database,
    *,
    scope: AuthorityScope,
    actor: AuthorityActor,
    client_id: str,
    attribute_id: str,
    note: str,
    expected_revision: object = None,
    now: str,
) -> dict[str, object]:
    """单向驳回一条候选；对象归属、版本与终态在同一事务内重验。"""

    actor_id = _require_actor(actor, AuthorityCapability.GLOSSARY_VERIFY)

    def _apply(conn):
        _require_client_scope(conn, client_id, scope)
        row = conn.execute(
            "SELECT * FROM glossary_attributes WHERE id=? AND client_id=? LIMIT 1",
            (attribute_id, client_id),
        ).fetchone()
        if row is None:
            raise AuthorityCommandError(404, "术语属性不存在或不属于当前客户。")
        if str(row["verification_status"] or "") != "pending":
            raise AuthorityCommandError(409, "术语属性已经裁决，请刷新后重试。")
        _require_glossary_revision(row, expected_revision)

        changed = conn.execute(
            "UPDATE glossary_attributes SET verification_status='rejected', "
            "rejection_note=?, verified_by=?, verified_at=?, updated_at=? "
            "WHERE id=? AND client_id=? AND verification_status='pending'",
            (note, actor_id, now, now, attribute_id, client_id),
        ).rowcount
        if changed != 1:
            raise AuthorityCommandError(409, "术语属性已经被其他审阅者处理。")
        rejected = conn.execute(
            "SELECT * FROM glossary_attributes WHERE id=? AND client_id=?",
            (attribute_id, client_id),
        ).fetchone()
        return {"revision": glossary_attribute_revision(rejected)}

    return dict(db.run_in_transaction(_apply, mode="IMMEDIATE"))


def _atomic_fact_source_is_active(
    conn,
    *,
    fact_row: Any,
    client_id: str,
    scope: AuthorityScope,
) -> bool:
    columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(atomic_facts)").fetchall()}
    if "source_registry_id" not in columns:
        # 当前旧 schema 没有可证明的 fact -> source 外键。仅当这个客户尚未
        # 进入来源登记体系时保留旧事实的兼容审阅；一旦已有来源登记，无法指明
        # 具体来源的事实就不能跨过权威裁决门（不能靠“猜它大概来自哪份资料”）。
        registered = conn.execute(
            "SELECT 1 FROM source_registry WHERE client_id=? LIMIT 1",
            (client_id,),
        ).fetchone()
        return registered is None
    source_id = str(fact_row["source_registry_id"] or "").strip()
    if not source_id:
        registered = conn.execute(
            "SELECT 1 FROM source_registry WHERE client_id=? LIMIT 1",
            (client_id,),
        ).fetchone()
        return registered is None
    source = conn.execute(
        """
        SELECT status, client_id, sandbox_id, COALESCE(org_id, '') AS org_id
        FROM source_registry WHERE source_id=? LIMIT 1
        """,
        (source_id,),
    ).fetchone()
    if source is None or str(source["status"] or "") != "active":
        return False
    if str(source["client_id"] or "") != client_id:
        return False
    if str(source["sandbox_id"] or "") != str(scope.sandbox_id or ""):
        return False
    expected_org = str(scope.organization_id or "").strip()
    return not expected_org or str(source["org_id"] or "") == expected_org


def resolve_glossary_drift(
    db: _Database,
    *,
    scope: AuthorityScope,
    actor: AuthorityActor,
    client_id: str,
    alert_id: str,
    action: str,
    note: str,
    now: str,
) -> None:
    actor_id = _require_actor(actor, AuthorityCapability.GLOSSARY_DRIFT_RESOLVE)
    if action not in {"update_glossary", "dismiss"}:
        raise AuthorityCommandError(400, "未知的字典漂移处理动作。")

    def _apply(conn):
        _require_client_scope(conn, client_id, scope)
        fact_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(atomic_facts)").fetchall()}
        source_column = "af.source_registry_id" if "source_registry_id" in fact_columns else "NULL"
        row = conn.execute(
            f"""
            SELECT gda.*, ga.client_id AS attribute_client_id,
                   ga.value_text AS current_value_text,
                   ga.verification_status AS attribute_status,
                   af.client_id AS fact_client_id, af.value_text AS fact_value_text,
                   af.status AS fact_status, {source_column} AS source_registry_id
            FROM glossary_drift_alerts gda
            JOIN glossary_attributes ga ON ga.id=gda.glossary_attribute_id
            JOIN atomic_facts af ON af.id=gda.new_fact_id
            WHERE gda.id=? AND gda.client_id=?
            LIMIT 1
            """,
            (alert_id, client_id),
        ).fetchone()
        if row is None:
            raise AuthorityCommandError(404, "字典漂移告警不存在。")
        if (
            str(row["attribute_client_id"] or "") != client_id
            or str(row["fact_client_id"] or "") != client_id
        ):
            raise AuthorityCommandError(409, "告警、术语属性和事实归属不一致。")
        if str(row["review_status"] or "") != "pending":
            raise AuthorityCommandError(409, "字典漂移告警已经裁决。")
        if str(row["attribute_status"] or "") != "verified":
            raise AuthorityCommandError(409, "被挑战的术语值已不再是当前权威值。")
        if str(row["current_value_text"] or "") != str(row["verified_value_text"] or ""):
            raise AuthorityCommandError(409, "术语权威值已经变化，请刷新后重试。")

        if action == "update_glossary":
            if str(row["fact_status"] or "") != "active":
                raise AuthorityCommandError(409, "候选事实已经失效。")
            if str(row["fact_value_text"] or "") != str(row["new_value_text"] or ""):
                raise AuthorityCommandError(409, "告警快照与候选事实已经不一致。")
            if not _atomic_fact_source_is_active(
                conn, fact_row=row, client_id=client_id, scope=scope
            ):
                raise AuthorityCommandError(409, "候选事实来源已经撤权或不属于当前工作区。")
            changed = conn.execute(
                "UPDATE glossary_attributes SET value_text=?, updated_at=? "
                "WHERE id=? AND client_id=? AND verification_status='verified' AND value_text=?",
                (
                    str(row["new_value_text"]),
                    now,
                    str(row["glossary_attribute_id"]),
                    client_id,
                    str(row["verified_value_text"]),
                ),
            ).rowcount
            if changed != 1:
                raise AuthorityCommandError(409, "术语权威值已经被其他审阅者修改。")

        terminal = "resolved" if action == "update_glossary" else "dismissed"
        changed = conn.execute(
            "UPDATE glossary_drift_alerts SET review_status=?, review_note=?, "
            "reviewed_at=?, reviewed_by=? "
            "WHERE id=? AND client_id=? AND review_status='pending'",
            (terminal, note, now, actor_id, alert_id, client_id),
        ).rowcount
        if changed != 1:
            raise AuthorityCommandError(409, "字典漂移告警已经被其他审阅者处理。")

    db.run_in_transaction(_apply, mode="IMMEDIATE")


def review_fact_contradiction(
    db: _Database,
    *,
    scope: AuthorityScope,
    actor: AuthorityActor,
    contradiction_id: str,
    review_status: str,
    accepted_fact_id: str | None,
    resolution_note: str | None,
    now: str,
) -> None:
    actor_id = _require_actor(actor, AuthorityCapability.CONTRADICTION_REVIEW)
    if review_status not in {"resolved", "dismissed"}:
        raise AuthorityCommandError(400, "未知的矛盾裁决状态。")

    def _apply(conn):
        fact_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(atomic_facts)").fetchall()}
        source_a = "fa.source_registry_id" if "source_registry_id" in fact_columns else "NULL"
        source_b = "fb.source_registry_id" if "source_registry_id" in fact_columns else "NULL"
        row = conn.execute(
            f"""
            SELECT fc.*, fa.client_id AS fact_a_client_id, fa.status AS fact_a_status,
                   {source_a} AS fact_a_source_registry_id,
                   fb.client_id AS fact_b_client_id, fb.status AS fact_b_status,
                   {source_b} AS fact_b_source_registry_id
            FROM fact_contradictions fc
            JOIN atomic_facts fa ON fa.id=fc.fact_a_id
            JOIN atomic_facts fb ON fb.id=fc.fact_b_id
            WHERE fc.id=? LIMIT 1
            """,
            (contradiction_id,),
        ).fetchone()
        if row is None:
            raise AuthorityCommandError(404, "事实矛盾不存在。")
        client_id = str(row["client_id"] or "")
        _require_client_scope(conn, client_id, scope)
        if (
            str(row["fact_a_client_id"] or "") != client_id
            or str(row["fact_b_client_id"] or "") != client_id
        ):
            raise AuthorityCommandError(409, "矛盾与两侧事实的客户归属不一致。")
        if str(row["review_status"] or "") != "pending":
            raise AuthorityCommandError(409, "事实矛盾已经裁决，请刷新后重试。")

        fact_a_id = str(row["fact_a_id"])
        fact_b_id = str(row["fact_b_id"])
        if review_status == "resolved":
            accepted = str(accepted_fact_id or "").strip()
            if accepted not in {fact_a_id, fact_b_id}:
                raise AuthorityCommandError(400, "采纳事实不属于这条矛盾。")
            winning_prefix = "fact_a" if accepted == fact_a_id else "fact_b"
            winning = {
                "source_registry_id": row[f"{winning_prefix}_source_registry_id"],
            }
            if str(row[f"{winning_prefix}_status"] or "") != "active":
                raise AuthorityCommandError(409, "拟采纳事实已经失效。")
            if not _atomic_fact_source_is_active(
                conn, fact_row=winning, client_id=client_id, scope=scope
            ):
                raise AuthorityCommandError(409, "拟采纳事实来源已经撤权或不属于当前工作区。")
            losing = fact_b_id if accepted == fact_a_id else fact_a_id
            conn.execute(
                "UPDATE atomic_facts SET status='superseded', updated_at=? "
                "WHERE id=? AND client_id=?",
                (now, losing, client_id),
            )
            conn.execute(
                "UPDATE atomic_facts SET status='active', updated_at=? "
                "WHERE id=? AND client_id=?",
                (now, accepted, client_id),
            )
        elif accepted_fact_id:
            raise AuthorityCommandError(400, "忽略矛盾时不能指定采纳事实。")

        changed = conn.execute(
            "UPDATE fact_contradictions SET review_status=?, resolution_note=?, "
            "reviewed_at=?, reviewed_by=? WHERE id=? AND review_status='pending'",
            (
                review_status,
                resolution_note,
                now,
                actor_id,
                contradiction_id,
            ),
        ).rowcount
        if changed != 1:
            raise AuthorityCommandError(409, "事实矛盾已经被其他审阅者处理。")

    db.run_in_transaction(_apply, mode="IMMEDIATE")


__all__ = [
    "AuthorityActor",
    "AuthorityCapability",
    "AuthorityCommandError",
    "AuthorityScope",
    "authority_capabilities_for_role",
    "glossary_attribute_revision",
    "reject_glossary_attribute",
    "require_authority_capability",
    "resolve_glossary_drift",
    "review_fact_contradiction",
    "verify_glossary_attribute",
]
