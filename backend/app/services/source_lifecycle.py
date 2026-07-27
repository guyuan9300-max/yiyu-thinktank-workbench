"""统一来源生命周期主干服务。

这个模块刻意不接路由，也不启动后台执行器。它只负责四件事：

1. 在组织、沙箱和客户范围内，把一个文档解析成精确的 ``source_id`` 集合；
2. 用幂等命令在一个 SQLite 事务内撤销/恢复来源及其权威读投影；
3. 把文件移动记录为可重试副作用，副作用失败不得改变撤销结论；
4. 用单调 ``lifecycle_version`` 阻止旧同步事件复活新墓碑。

``source_registry.status`` 是来源可读性的唯一权威。FTS、向量、文件位置和
文档可搜索标记都是可以落后、重试或重建的投影，任何读取入口仍须经过
``require_authorized_active_source``。

维护入口：``docs/益语智库数据库高速公路-中文维护导航.md``。正向、恢复、ABA 与远端关闭
合同见 ``test_source_lifecycle_contract.py``、``test_source_lifecycle_bootstrap.py``、
``test_document_source_lifecycle_endpoints.py`` 和 ``test_team_sync_source_lifecycle_closure.py``。
任何新增来源消费者如果没有通过这些门，不得在蓝图中标成已接入统一撤销主线。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import shutil
from typing import Any, Mapping
import uuid

from .document_source_authority import (
    current_source_lineage_rows,
    resolve_document_ids_for_lineage_reference,
    resolve_document_lineage_references,
)
from .source_registry_store import ensure_schema as ensure_source_registry_schema


# 产品仍未冻结 30/90 天的选择。这里只给新建撤销记录一个保守的内部默认值；
# 恢复是否合法始终以每条来源已经持久化的 retention_until 为准。
DEFAULT_RETENTION_DAYS = 90

_ACTIVE = "active"
_REVOKED = "revoked"
_TERMINAL_STATUSES = {_REVOKED, "superseded", "purged"}
_REMOTE_STATUSES = {_ACTIVE, *_TERMINAL_STATUSES}
_PRESERVE_RETENTION = object()


def _has_fact_evidence_ledger(conn: Any) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='atomic_fact_source_evidence'"
    ).fetchone() is not None


def _revoke_facts_for_sources(
    conn: Any, *, source_ids: list[str], command_id: str
) -> None:
    if not source_ids:
        return
    from .fact_authority_schema import require_fact_authority_schema

    require_fact_authority_schema(conn)
    placeholders = ",".join("?" for _ in source_ids)
    if not _has_fact_evidence_ledger(conn):
        conn.execute(
            f"""
            UPDATE atomic_facts
               SET status_before_source_revoke=status,
                   status='source_revoked', source_revoked_by_command_id=?
             WHERE source_registry_id IN ({placeholders}) AND status='active'
            """,
            (command_id, *source_ids),
        )
        return
    conn.execute(
        f"""
        UPDATE atomic_facts
           SET status_before_source_revoke=status,
               status='source_revoked', source_revoked_by_command_id=?
         WHERE status='active'
           AND (
                source_registry_id IN ({placeholders})
                OR id IN (
                    SELECT fact_id FROM atomic_fact_source_evidence
                     WHERE source_registry_id IN ({placeholders})
                )
           )
           AND NOT EXISTS (
                SELECT 1
                  FROM atomic_fact_source_evidence evidence
                  JOIN source_registry source
                    ON source.source_id=evidence.source_registry_id
                 WHERE evidence.fact_id=atomic_facts.id
                   AND source.status='active'
                   AND source.client_id=atomic_facts.client_id
                   AND source.lifecycle_version=evidence.source_lifecycle_version
                   AND source.content_hash=evidence.source_content_hash
           )
        """,
        (command_id, *source_ids, *source_ids),
    )


def _restore_facts_for_sources(
    conn: Any,
    *,
    source_ids: list[str],
    command_id: str | None,
    searchable: int,
) -> None:
    if not source_ids:
        return
    from .fact_authority_schema import require_fact_authority_schema

    require_fact_authority_schema(conn)
    placeholders = ",".join("?" for _ in source_ids)
    if _has_fact_evidence_ledger(conn):
        conn.execute(
            f"""
            UPDATE atomic_fact_source_evidence
               SET source_lifecycle_version=(
                       SELECT lifecycle_version FROM source_registry
                        WHERE source_id=atomic_fact_source_evidence.source_registry_id
                   ),
                   updated_at=?
             WHERE source_registry_id IN ({placeholders})
               AND EXISTS (
                    SELECT 1 FROM source_registry
                     WHERE source_id=atomic_fact_source_evidence.source_registry_id
                       AND status='active'
                       AND content_hash=atomic_fact_source_evidence.source_content_hash
               )
            """,
            (_iso(_now()), *source_ids),
        )
        # For a multi-source fact the command which revoked the last active
        # evidence does not own the fact. Restoring any valid evidence must
        # re-evaluate the aggregate authority predicate. The legacy
        # single-source branch below still uses the exact command filter.
        conn.execute(
            f"""
            UPDATE atomic_facts
               SET status=CASE
                       WHEN ?=1 THEN COALESCE(status_before_source_revoke, 'active')
                       ELSE 'inactive'
                   END,
                   source_revoked_by_command_id=NULL,
                   status_before_source_revoke=NULL
             WHERE status='source_revoked'
               AND EXISTS (
                    SELECT 1
                      FROM atomic_fact_source_evidence evidence
                      JOIN source_registry source
                        ON source.source_id=evidence.source_registry_id
                     WHERE evidence.fact_id=atomic_facts.id
                       AND source.status='active'
                       AND source.client_id=atomic_facts.client_id
                       AND source.lifecycle_version=evidence.source_lifecycle_version
                       AND source.content_hash=evidence.source_content_hash
               )
            """,
            (searchable,),
        )
    legacy_command_filter = (
        "AND source_revoked_by_command_id=?" if command_id is not None else ""
    )
    legacy_params: tuple[Any, ...] = (
        (searchable, *source_ids, command_id)
        if command_id is not None
        else (searchable, *source_ids)
    )
    conn.execute(
        f"""
        UPDATE atomic_facts
           SET status=CASE
                   WHEN ?=1 THEN COALESCE(status_before_source_revoke, 'active')
                   ELSE 'inactive'
               END,
               source_revoked_by_command_id=NULL,
               status_before_source_revoke=NULL
         WHERE source_registry_id IN ({placeholders})
           AND status='source_revoked'
           {legacy_command_filter}
        """,
        legacy_params,
    )


class SourceLifecycleError(RuntimeError):
    """带稳定 HTTP 语义、可由未来路由层直接翻译的领域错误。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.http_status = int(status_code)
        self.code = code
        self.detail = {
            "status_code": int(status_code),
            "code": code,
            "message": message,
        }


@dataclass(frozen=True)
class ResolvedSourceTarget:
    source_id: str
    lifecycle_version: int
    status: str
    raw_reference: str


@dataclass(frozen=True)
class SourceLifecyclePreflight:
    command_id: str
    command_type: str
    state: str
    organization_id: str
    sandbox_id: str
    client_id: str
    target_kind: str
    target_id: str
    source_ids: tuple[str, ...]


@dataclass(frozen=True)
class SourceLifecycleReceipt:
    command_id: str
    command_type: str
    state: str
    source_ids: tuple[str, ...]
    lifecycle_versions: Mapping[str, int]
    retention_until: str | None
    file_manifest: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class RestorePayload:
    effect_id: str
    staging_path: str
    original_path: str
    recycle_path: str
    checksum_sha256: str


@dataclass(frozen=True)
class RestorePayloadStage:
    command_id: str
    payloads: tuple[RestorePayload, ...]


@dataclass(frozen=True)
class SourceLifecycleEffectReceipt:
    effect_id: str
    command_id: str
    state: str


@dataclass(frozen=True)
class AuthorizedActiveSource:
    source_id: str
    lifecycle_version: int
    status: str
    client_id: str
    organization_id: str
    sandbox_id: str


@dataclass(frozen=True)
class RemoteLifecycleEventReceipt:
    event_id: str
    source_id: str
    applied: bool
    lifecycle_version: int
    status: str
    reason: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_time(value: str | None) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SourceLifecycleError(
            409, "invalid_retention_time", "来源保留期限格式无效，不能安全恢复"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _required_text(value: Any, name: str) -> str:
    text = str(_value(value, name, "") or "").strip()
    if not text:
        raise SourceLifecycleError(400, "missing_scope", f"缺少必需范围：{name}")
    return text


def _actor_scope(actor_scope: Any) -> dict[str, str]:
    return {
        "actor_id": _required_text(actor_scope, "actor_id"),
        "organization_id": str(
            _value(actor_scope, "organization_id", "") or ""
        ).strip(),
        "sandbox_id": _required_text(actor_scope, "sandbox_id"),
        "client_id": _required_text(actor_scope, "client_id"),
    }


def _validated_actor_scope(db: Any, actor_scope: Any) -> dict[str, str]:
    """Bind the actor to the authoritative client/sandbox ownership model.

    Local sandboxes deliberately have no organization id.  Organization
    sandboxes must carry the exact organization id registered on the sandbox;
    accepting a caller-supplied empty value there would weaken tenant isolation.
    """

    scope = _actor_scope(actor_scope)
    workspace = db.fetchone(
        """
        SELECT s.kind, COALESCE(s.organization_id, '') AS organization_id
          FROM sandboxes s
          JOIN clients c ON c.sandbox_id = s.id
         WHERE s.id = ? AND c.id = ? AND s.status = 'active'
        """,
        (scope["sandbox_id"], scope["client_id"]),
    )
    if workspace is None:
        raise SourceLifecycleError(
            404, "actor_workspace_not_found", "客户或沙箱不存在或不可访问"
        )
    sandbox_kind = str(workspace["kind"] or "").strip()
    expected_organization = str(workspace["organization_id"] or "").strip()
    supplied_organization = scope["organization_id"]
    if sandbox_kind == "local":
        if expected_organization or supplied_organization:
            raise SourceLifecycleError(
                403, "local_scope_must_not_have_organization", "本地沙箱不能携带组织范围"
            )
        return scope
    if sandbox_kind != "organization" or not expected_organization:
        raise SourceLifecycleError(
            403, "invalid_sandbox_ownership", "沙箱所有权配置无效"
        )
    if not supplied_organization:
        raise SourceLifecycleError(
            403, "organization_scope_required", "组织沙箱必须提供组织范围"
        )
    if supplied_organization != expected_organization:
        raise SourceLifecycleError(
            403, "organization_scope_mismatch", "组织范围与沙箱所有权不匹配"
        )
    return scope


def _canonical_hash(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _table_exists(db: Any, table_name: str) -> bool:
    return (
        db.fetchone(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        is not None
    )


def _column_exists(db: Any, table_name: str, column_name: str) -> bool:
    return any(
        str(row["name"] or "").strip() == column_name
        for row in db.fetchall(f"PRAGMA table_info({table_name})")
    )


def ensure_lifecycle_version_schema(db: Any) -> None:
    """Idempotently initialize only the monotonic source generation column.

    This entrypoint is intentionally safe to call during application startup,
    before any business transaction.  It does not create lifecycle command or
    effect tables and never touches source rows beyond SQLite's constant
    default backfill for the new non-null column.
    """

    if not _table_exists(db, "source_registry"):
        raise SourceLifecycleError(
            503,
            "source_registry_schema_missing",
            "来源登记主表尚未初始化，不能建立生命周期代次",
        )
    db.ensure_column(
        "source_registry", "lifecycle_version", "INTEGER NOT NULL DEFAULT 1"
    )


def ensure_schema(db: Any) -> None:
    """幂等确保生命周期所需 Schema；必须在业务事务之外调用。"""

    ensure_source_registry_schema(db)
    ensure_lifecycle_version_schema(db)
    # Remote-scoped lifecycle transitions and their close messages are one
    # durability unit.  Create the outbox before any business transaction so a
    # transition can never commit without an enqueue record.
    from .team_sync_executor import ensure_team_sync_schema

    ensure_team_sync_schema(db)

    for column, definition in (
        ("revoked_at", "TEXT"),
        ("revoked_by", "TEXT"),
        ("revoke_reason", "TEXT"),
        ("retention_until", "TEXT"),
        ("restored_at", "TEXT"),
        ("purged_at", "TEXT"),
        ("last_lifecycle_command_id", "TEXT"),
    ):
        db.ensure_column("source_registry", column, definition)

    for table_name in ("documents", "v2_documents"):
        if _table_exists(db, table_name):
            eligibility_was_missing = not _column_exists(
                db, table_name, "content_search_eligible"
            )
            db.ensure_column(
                table_name, "lifecycle_status", "TEXT NOT NULL DEFAULT 'active'"
            )
            db.ensure_column(
                table_name, "is_searchable", "INTEGER NOT NULL DEFAULT 1"
            )
            db.ensure_column(
                table_name, "searchable_before_source_revoke", "INTEGER"
            )
            db.ensure_column(
                table_name, "content_search_eligible", "INTEGER NOT NULL DEFAULT 0"
            )
            db.ensure_column(
                table_name,
                "content_search_reason",
                "TEXT NOT NULL DEFAULT 'awaiting_content_assessment'",
            )
            if eligibility_was_missing:
                db.execute(
                    f"""
                    UPDATE {table_name}
                       SET content_search_eligible=CASE
                               WHEN lifecycle_status='active' AND COALESCE(is_searchable, 0)=1
                               THEN 1 ELSE 0 END,
                           content_search_reason=CASE
                               WHEN lifecycle_status='active' AND COALESCE(is_searchable, 0)=1
                               THEN 'legacy_effective_state_preserved'
                               ELSE 'legacy_effective_state_closed' END
                    """
                )

    if _table_exists(db, "atomic_facts"):
        db.ensure_column("atomic_facts", "source_registry_id", "TEXT")
        db.ensure_column("atomic_facts", "source_revoked_by_command_id", "TEXT")
        db.ensure_column("atomic_facts", "status_before_source_revoke", "TEXT")

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS source_lifecycle_commands (
            command_id TEXT PRIMARY KEY,
            command_type TEXT NOT NULL,
            target_kind TEXT NOT NULL,
            target_id TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL,
            receipt_json TEXT NOT NULL DEFAULT '{}',
            error_code TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT,
            UNIQUE(sandbox_id, idempotency_key)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS source_lifecycle_command_targets (
            command_id TEXT NOT NULL,
            source_id TEXT NOT NULL,
            target_kind TEXT NOT NULL,
            target_id TEXT NOT NULL,
            expected_lifecycle_version INTEGER NOT NULL,
            prior_status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(command_id, source_id),
            FOREIGN KEY(command_id) REFERENCES source_lifecycle_commands(command_id),
            FOREIGN KEY(source_id) REFERENCES source_registry(source_id)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS source_lifecycle_effects (
            effect_id TEXT PRIMARY KEY,
            command_id TEXT NOT NULL,
            effect_type TEXT NOT NULL,
            effect_key TEXT NOT NULL,
            state TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            detail_json TEXT NOT NULL,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT,
            UNIQUE(command_id, effect_type, effect_key),
            FOREIGN KEY(command_id) REFERENCES source_lifecycle_commands(command_id)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS source_lifecycle_remote_events (
            event_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            incoming_status TEXT NOT NULL,
            incoming_lifecycle_version INTEGER NOT NULL,
            occurred_at TEXT NOT NULL,
            applied INTEGER NOT NULL,
            reason TEXT NOT NULL,
            result_status TEXT NOT NULL DEFAULT '',
            result_lifecycle_version INTEGER NOT NULL DEFAULT 0,
            recorded_at TEXT NOT NULL
        )
        """
    )
    db.ensure_column(
        "source_lifecycle_remote_events", "result_status", "TEXT NOT NULL DEFAULT ''"
    )
    db.ensure_column(
        "source_lifecycle_remote_events",
        "result_lifecycle_version",
        "INTEGER NOT NULL DEFAULT 0",
    )
    for sql in (
        "CREATE INDEX IF NOT EXISTS idx_source_lifecycle_commands_scope "
        "ON source_lifecycle_commands(organization_id, sandbox_id, client_id, state)",
        "CREATE INDEX IF NOT EXISTS idx_source_lifecycle_targets_source "
        "ON source_lifecycle_command_targets(source_id, command_id)",
        "CREATE INDEX IF NOT EXISTS idx_source_lifecycle_effects_state "
        "ON source_lifecycle_effects(state, effect_type, updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_source_lifecycle_remote_source "
        "ON source_lifecycle_remote_events(source_id, incoming_lifecycle_version)",
        "CREATE INDEX IF NOT EXISTS idx_source_registry_lifecycle_scope "
        "ON source_registry(org_id, sandbox_id, client_id, status, lifecycle_version)",
    ):
        db.execute(sql)

    # Bootstrap is not complete until the frozen runtime contract can be read
    # back from SQLite.  Runtime commands call ``require_schema`` instead.
    require_schema(db)


def require_schema(db: Any) -> None:
    """Verify lifecycle authority without creating or repairing anything."""

    from .runtime_schema_contracts import (
        SOURCE_LIFECYCLE_SCHEMA,
        require_runtime_schema_contract,
    )

    require_runtime_schema_contract(db, SOURCE_LIFECYCLE_SCHEMA)


def _document_scope_row(db: Any, document_id: str) -> Any:
    return db.fetchone(
        """
        SELECT d.id, d.client_id, c.sandbox_id,
               COALESCE(s.organization_id, '') AS organization_id
          FROM documents d
          JOIN clients c ON c.id = d.client_id
          JOIN sandboxes s ON s.id = c.sandbox_id
         WHERE d.id = ?
        """,
        (document_id,),
    )


def _assert_document_scope(db: Any, scope: Mapping[str, str], document_id: str) -> None:
    row = _document_scope_row(db, document_id)
    if row is None:
        raise SourceLifecycleError(404, "document_not_found", "文档不存在或不可访问")
    if (
        str(row["client_id"]) != scope["client_id"]
        or str(row["sandbox_id"]) != scope["sandbox_id"]
        or str(row["organization_id"]) != scope["organization_id"]
    ):
        # 不向另一组织泄露目标是否真实存在。
        raise SourceLifecycleError(404, "document_not_found", "文档不存在或不可访问")


def resolve_document_source_targets(
    db: Any, *, actor_scope: Any, document_id: str
) -> tuple[ResolvedSourceTarget, ...]:
    """在冻结的业务范围内，把文档解析成全部精确来源编号。"""

    require_schema(db)
    return resolve_document_source_targets_in_transaction(
        db,
        actor_scope=actor_scope,
        document_id=document_id,
    )


def resolve_document_source_targets_in_transaction(
    db: Any, *, actor_scope: Any, document_id: str
) -> tuple[ResolvedSourceTarget, ...]:
    """事务内只读解析来源；调用方必须已在事务外完成 Schema 初始化。

    这个入口刻意不调用 ``ensure_schema``。生命周期解析经常处于版本链、
    来源授权和成功计数的同一业务事务中；若此时再执行 DDL/ensure_column，
    SQLite 包装层会提交尚未完成的业务写入，外层随后即使报错也无法回滚。
    缺少必需列时必须 fail-closed，而不是在事务里临时修表。
    """

    required_columns = (
        ("source_registry", "lifecycle_version"),
        ("source_registry", "status"),
        ("source_registry", "raw_reference"),
        ("documents", "lifecycle_status"),
    )
    if any(not _column_exists(db, table_name, column_name) for table_name, column_name in required_columns):
        raise SourceLifecycleError(
            503,
            "source_lifecycle_schema_missing",
            "来源生命周期结构尚未初始化，不能在业务事务内临时修复",
        )
    scope = _validated_actor_scope(db, actor_scope)
    document_id = str(document_id or "").strip()
    if not document_id:
        raise SourceLifecycleError(400, "missing_document_id", "缺少文档编号")
    _assert_document_scope(db, scope, document_id)

    references = resolve_document_lineage_references(
        db, document_id=document_id, client_id=scope["client_id"]
    )
    if not references:
        raise SourceLifecycleError(
            409,
            "source_lineage_incomplete",
            "文档资料链无法解析，不能执行不可逆生命周期操作",
        )
    placeholders = ",".join("?" for _ in references)
    all_rows = db.fetchall(
        f"""
        SELECT source_id, lifecycle_version, status, raw_reference, prev_version_id,
               client_id, org_id, sandbox_id
          FROM source_registry
         WHERE raw_reference IN ({placeholders})
         ORDER BY source_id
        """,
        references,
    )
    if not all_rows:
        raise SourceLifecycleError(
            409,
            "source_lineage_incomplete",
            "文档尚未登记规范来源，不能执行不可逆生命周期操作",
        )

    normalized_rows: list[dict[str, Any]] = []
    for row in all_rows:
        if (
            str(row["client_id"] or "") != scope["client_id"]
            or str(row["org_id"] or "") != scope["organization_id"]
            or str(row["sandbox_id"] or "") != scope["sandbox_id"]
        ):
            raise SourceLifecycleError(
                409,
                "source_lineage_cross_scope",
                "文档来源链存在跨组织或跨沙箱连接，已拒绝执行",
            )
        normalized_rows.append(dict(row))

    resolved: list[ResolvedSourceTarget] = []
    for row in current_source_lineage_rows(normalized_rows):
        resolved.append(
            ResolvedSourceTarget(
                source_id=str(row["source_id"]),
                lifecycle_version=int(row["lifecycle_version"]),
                status=str(row["status"]),
                raw_reference=str(row["raw_reference"] or ""),
            )
        )
    return tuple(resolved)


def _preflight_from_command(db: Any, row: Any) -> SourceLifecyclePreflight:
    targets = db.fetchall(
        """
        SELECT source_id FROM source_lifecycle_command_targets
         WHERE command_id=? ORDER BY source_id
        """,
        (str(row["command_id"]),),
    )
    return SourceLifecyclePreflight(
        command_id=str(row["command_id"]),
        command_type=str(row["command_type"]),
        state=str(row["state"]),
        organization_id=str(row["organization_id"]),
        sandbox_id=str(row["sandbox_id"]),
        client_id=str(row["client_id"]),
        target_kind=str(row["target_kind"]),
        target_id=str(row["target_id"]),
        source_ids=tuple(str(target["source_id"]) for target in targets),
    )


def preflight_source_lifecycle(
    db: Any,
    *,
    actor_scope: Any,
    command_type: str,
    target: Any,
    idempotency_key: str,
    reason: str,
) -> SourceLifecyclePreflight:
    """冻结命令和精确来源集合；重复同请求返回原命令。"""

    require_schema(db)
    scope = _validated_actor_scope(db, actor_scope)
    command_type = str(command_type or "").strip().lower()
    target_kind = str(_value(target, "kind", "") or "").strip().lower()
    target_id = str(_value(target, "target_id", "") or "").strip()
    idempotency_key = str(idempotency_key or "").strip()
    reason = str(reason or "").strip()
    if command_type != "revoke" or target_kind != "document":
        raise SourceLifecycleError(
            400, "unsupported_lifecycle_command", "当前合同只接受文档来源撤销命令"
        )
    if not target_id or not idempotency_key:
        raise SourceLifecycleError(400, "missing_command_input", "目标和幂等键不能为空")

    request_hash = _canonical_hash(
        {
            "command_type": command_type,
            "target_kind": target_kind,
            "target_id": target_id,
            "actor_scope": scope,
            "reason": reason,
        }
    )
    existing = db.fetchone(
        """
        SELECT * FROM source_lifecycle_commands
         WHERE sandbox_id=? AND idempotency_key=?
        """,
        (scope["sandbox_id"], idempotency_key),
    )
    if existing is not None:
        if str(existing["request_hash"]) != request_hash:
            raise SourceLifecycleError(
                409,
                "idempotency_conflict",
                "同一个幂等键已用于不同生命周期请求",
            )
        return _preflight_from_command(db, existing)

    resolved = resolve_document_source_targets(
        db, actor_scope=actor_scope, document_id=target_id
    )
    inactive = [item.source_id for item in resolved if item.status != _ACTIVE]
    if inactive:
        raise SourceLifecycleError(
            409, "source_not_active", "目标中包含已撤销或已失效的来源"
        )

    command_id = f"slc_{uuid.uuid4().hex}"
    created_at = _iso(_now())

    def create(conn: Any) -> Any:
        concurrent = conn.execute(
            """
            SELECT * FROM source_lifecycle_commands
             WHERE sandbox_id=? AND idempotency_key=?
            """,
            (scope["sandbox_id"], idempotency_key),
        ).fetchone()
        if concurrent is not None:
            if str(concurrent["request_hash"]) != request_hash:
                raise SourceLifecycleError(
                    409, "idempotency_conflict", "同一个幂等键已用于不同请求"
                )
            return concurrent
        conn.execute(
            """
            INSERT INTO source_lifecycle_commands(
                command_id, command_type, target_kind, target_id,
                actor_id, organization_id, sandbox_id, client_id,
                idempotency_key, request_hash, reason, state,
                created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'prepared', ?, ?)
            """,
            (
                command_id,
                command_type,
                target_kind,
                target_id,
                scope["actor_id"],
                scope["organization_id"],
                scope["sandbox_id"],
                scope["client_id"],
                idempotency_key,
                request_hash,
                reason,
                created_at,
                created_at,
            ),
        )
        conn.executemany(
            """
            INSERT INTO source_lifecycle_command_targets(
                command_id, source_id, target_kind, target_id,
                expected_lifecycle_version, prior_status, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    command_id,
                    item.source_id,
                    target_kind,
                    target_id,
                    item.lifecycle_version,
                    item.status,
                    created_at,
                )
                for item in resolved
            ],
        )
        return conn.execute(
            "SELECT * FROM source_lifecycle_commands WHERE command_id=?",
            (command_id,),
        ).fetchone()

    row = db.run_in_transaction(create, mode="IMMEDIATE")
    return _preflight_from_command(db, row)


def _effect_manifest(conn: Any, command_id: str) -> tuple[Mapping[str, Any], ...]:
    rows = conn.execute(
        """
        SELECT effect_id, detail_json FROM source_lifecycle_effects
         WHERE command_id=? AND effect_type='file_move'
         ORDER BY effect_id
        """,
        (command_id,),
    ).fetchall()
    result: list[Mapping[str, Any]] = []
    for row in rows:
        detail = json.loads(str(row["detail_json"] or "{}"))
        result.append({"effect_id": str(row["effect_id"]), **detail})
    return tuple(result)


def _receipt_payload(receipt: SourceLifecycleReceipt) -> dict[str, Any]:
    return {
        "command_id": receipt.command_id,
        "command_type": receipt.command_type,
        "state": receipt.state,
        "source_ids": list(receipt.source_ids),
        "lifecycle_versions": dict(receipt.lifecycle_versions),
        "retention_until": receipt.retention_until,
        "file_manifest": [dict(item) for item in receipt.file_manifest],
    }


def _frozen_receipt(command: Any) -> SourceLifecycleReceipt | None:
    try:
        payload = json.loads(str(command["receipt_json"] or "{}"))
    except (TypeError, ValueError):
        return None
    if not payload.get("command_id") or not payload.get("source_ids"):
        return None
    return SourceLifecycleReceipt(
        command_id=str(payload["command_id"]),
        command_type=str(payload.get("command_type") or command["command_type"]),
        state=str(payload.get("state") or command["state"]),
        source_ids=tuple(str(item) for item in payload["source_ids"]),
        lifecycle_versions={
            str(key): int(value)
            for key, value in dict(payload.get("lifecycle_versions") or {}).items()
        },
        retention_until=(
            str(payload["retention_until"])
            if payload.get("retention_until") is not None
            else None
        ),
        file_manifest=tuple(
            dict(item) for item in tuple(payload.get("file_manifest") or ())
        ),
    )


def _receipt_from_command(conn: Any, command: Any) -> SourceLifecycleReceipt:
    frozen = _frozen_receipt(command)
    if frozen is not None:
        # ``receipt_json`` freezes the exact source set, versions, retention and
        # file manifest produced by the business transaction.  Command state is
        # different: file-effect reconciliation advances it after that receipt
        # was written.  Returning the frozen ``effects_pending`` value after the
        # effect has completed makes an idempotent HTTP retry lie about durable
        # completion, so overlay only the live command state here.
        return SourceLifecycleReceipt(
            command_id=frozen.command_id,
            command_type=frozen.command_type,
            state=str(command["state"] or frozen.state),
            source_ids=frozen.source_ids,
            lifecycle_versions=frozen.lifecycle_versions,
            retention_until=frozen.retention_until,
            file_manifest=frozen.file_manifest,
        )
    command_id = str(command["command_id"])
    target_rows = conn.execute(
        """
        SELECT t.source_id, s.lifecycle_version, s.retention_until
          FROM source_lifecycle_command_targets t
          JOIN source_registry s ON s.source_id=t.source_id
         WHERE t.command_id=? ORDER BY t.source_id
        """,
        (command_id,),
    ).fetchall()
    retention_values = [
        str(row["retention_until"])
        for row in target_rows
        if row["retention_until"] is not None
    ]
    return SourceLifecycleReceipt(
        command_id=command_id,
        command_type=str(command["command_type"]),
        state=str(command["state"]),
        source_ids=tuple(str(row["source_id"]) for row in target_rows),
        lifecycle_versions={
            str(row["source_id"]): int(row["lifecycle_version"])
            for row in target_rows
        },
        retention_until=min(retention_values) if retention_values else None,
        file_manifest=_effect_manifest(conn, command_id),
    )


def revoke_active_source_in_transaction(
    conn: Any,
    *,
    source_id: str,
    expected_lifecycle_version: int,
    revoked_at: str,
    revoked_by: str,
    revoke_reason: str,
    command_id: str,
    retention_until: str | None | object = _PRESERVE_RETENTION,
    expected_status: str = "active",
) -> int:
    """在调用方事务内执行受版本保护的来源→revoked 单调切换。

    调用方负责授权、范围筛选、审计和事务边界；这里仅集中维护来源权威表的
    状态与生命周期元数据，避免不同业务入口各自实现一套撤销语义。正常撤销
    只允许 ``active``；导入补偿可显式传入 ``preparing``，防止失败准备态永远
    悬挂。其他状态一律拒绝。
    """

    normalized_expected_status = str(expected_status or "").strip()
    if normalized_expected_status not in {"active", "preparing"}:
        raise ValueError("source_revoke_expected_status_invalid")

    schema_rows = conn.execute("PRAGMA table_info(source_registry)").fetchall()
    columns = {
        str(row["name"] if hasattr(row, "keys") else row[1])
        for row in schema_rows
    }
    assignments = [
        "status='revoked'",
        "lifecycle_version=lifecycle_version+1",
    ]
    params: list[Any] = []
    for column, value in (
        ("revoked_at", revoked_at),
        ("revoked_by", revoked_by),
        ("revoke_reason", revoke_reason),
        ("last_lifecycle_command_id", command_id),
    ):
        if column in columns:
            assignments.append(f"{column}=?")
            params.append(value)
    if retention_until is not _PRESERVE_RETENTION and "retention_until" in columns:
        assignments.append("retention_until=?")
        params.append(retention_until)
    if "restored_at" in columns:
        assignments.append("restored_at=NULL")
    assignments.append("updated_at=?")
    params.extend(
        (
            revoked_at,
            source_id,
            normalized_expected_status,
            int(expected_lifecycle_version),
        )
    )
    changed = int(
        conn.execute(
            f"""
            UPDATE source_registry
               SET {', '.join(assignments)}
             WHERE source_id=? AND status=? AND lifecycle_version=?
            """,
            tuple(params),
        ).rowcount
    )
    if changed:
        from .document_activation_outbox import cancel_source_outbox_in_transaction

        cancel_source_outbox_in_transaction(
            conn,
            source_registry_id=source_id,
            reason=f"source_revoked:{command_id}",
        )
        from .data_center_broadcast_jobs import (
            cancel_checkpoint_source_jobs_in_transaction,
        )

        cancel_checkpoint_source_jobs_in_transaction(
            conn,
            source_registry_id=source_id,
            reason=f"source_revoked:{command_id}",
        )
        from .team_sync_executor import stage_source_lifecycle_sync_in_transaction

        stage_source_lifecycle_sync_in_transaction(conn, source_ids=[source_id])
    return changed


def execute_revoke_source(
    db: Any, *, preflight: Any
) -> SourceLifecycleReceipt:
    """执行已冻结撤销，权威来源、文档和事实同事务切换。"""

    require_schema(db)
    command_id = str(_value(preflight, "command_id", "") or "").strip()
    if not command_id:
        raise SourceLifecycleError(400, "missing_command_id", "缺少生命周期命令编号")

    def execute(conn: Any) -> SourceLifecycleReceipt:
        command = conn.execute(
            "SELECT * FROM source_lifecycle_commands WHERE command_id=?",
            (command_id,),
        ).fetchone()
        if command is None:
            raise SourceLifecycleError(404, "command_not_found", "生命周期命令不存在")
        if str(command["command_type"]) != "revoke":
            raise SourceLifecycleError(409, "wrong_command_type", "命令不是来源撤销")
        if str(command["state"]) != "prepared":
            return _receipt_from_command(conn, command)

        target_rows = conn.execute(
            """
            SELECT * FROM source_lifecycle_command_targets
             WHERE command_id=? ORDER BY source_id
            """,
            (command_id,),
        ).fetchall()
        if not target_rows:
            raise SourceLifecycleError(409, "empty_command", "撤销命令没有冻结来源")

        now = _now()
        now_text = _iso(now)
        retention_until = _iso(now + timedelta(days=DEFAULT_RETENTION_DAYS))
        for target in target_rows:
            source_id = str(target["source_id"])
            source = conn.execute(
                """
                SELECT status, lifecycle_version FROM source_registry
                 WHERE source_id=? AND org_id=? AND sandbox_id=? AND client_id=?
                """,
                (
                    source_id,
                    str(command["organization_id"]),
                    str(command["sandbox_id"]),
                    str(command["client_id"]),
                ),
            ).fetchone()
            if source is None:
                raise SourceLifecycleError(
                    404, "source_not_found", "来源不存在或不在命令授权范围"
                )
            if (
                str(source["status"]) != _ACTIVE
                or int(source["lifecycle_version"])
                != int(target["expected_lifecycle_version"])
            ):
                raise SourceLifecycleError(
                    409, "source_version_conflict", "来源状态或版本已变化，请重新预检"
                )
            changed = revoke_active_source_in_transaction(
                conn,
                source_id=source_id,
                expected_lifecycle_version=int(
                    target["expected_lifecycle_version"]
                ),
                revoked_at=now_text,
                revoked_by=str(command["actor_id"]),
                revoke_reason=str(command["reason"]),
                retention_until=retention_until,
                command_id=command_id,
            )
            if changed != 1:
                raise SourceLifecycleError(
                    409, "source_cas_failed", "来源并发更新，撤销未执行"
                )

        document_id = str(command["target_id"])
        document = conn.execute(
            "SELECT id, path, original_source_path FROM documents WHERE id=? AND client_id=?",
            (document_id, str(command["client_id"])),
        ).fetchone()
        if document is None:
            raise SourceLifecycleError(409, "document_disappeared", "预检后的文档已不存在")
        conn.execute(
            """
            UPDATE documents
               SET searchable_before_source_revoke=is_searchable,
                   lifecycle_status='revoked', is_searchable=0
             WHERE id=? AND client_id=?
            """,
            (document_id, str(command["client_id"])),
        )
        v2_rows = conn.execute(
            "SELECT id FROM v2_documents WHERE document_id=? AND client_id=?",
            (document_id, str(command["client_id"])),
        ).fetchall()
        if not v2_rows:
            raise SourceLifecycleError(409, "v2_document_disappeared", "文档资料链已断开")
        conn.execute(
            """
            UPDATE v2_documents
               SET searchable_before_source_revoke=is_searchable,
                   lifecycle_status='revoked', is_searchable=0
             WHERE document_id=? AND client_id=?
            """,
            (document_id, str(command["client_id"])),
        )

        source_ids = [str(row["source_id"]) for row in target_rows]
        _revoke_facts_for_sources(
            conn, source_ids=source_ids, command_id=command_id
        )

        source_path_text = str(
            document["path"] or document["original_source_path"] or ""
        ).strip()
        if source_path_text:
            source_path = Path(source_path_text)
            recycle_path = (
                source_path.parent
                / ".yiyu_recycle"
                / "source_lifecycle"
                / command_id
                / source_path.name
            )
            checksum = _file_sha256(source_path) if source_path.is_file() else ""
            effect_id = f"sle_{uuid.uuid4().hex}"
            detail = {
                "document_id": document_id,
                "source_path": str(source_path),
                "original_path": str(source_path),
                "recycle_path": str(recycle_path),
                "checksum_sha256": checksum,
            }
            conn.execute(
                """
                INSERT INTO source_lifecycle_effects(
                    effect_id, command_id, effect_type, effect_key,
                    state, detail_json, created_at, updated_at
                ) VALUES(?, ?, 'file_move', ?, 'pending', ?, ?, ?)
                """,
                (
                    effect_id,
                    command_id,
                    document_id,
                    json.dumps(detail, ensure_ascii=False, sort_keys=True),
                    now_text,
                    now_text,
                ),
            )

        pending_effects = int(
            conn.execute(
                "SELECT COUNT(*) FROM source_lifecycle_effects WHERE command_id=?",
                (command_id,),
            ).fetchone()[0]
        )
        new_state = "effects_pending" if pending_effects else "completed"
        conn.execute(
            """
            UPDATE source_lifecycle_commands
               SET state=?, updated_at=?, completed_at=?
             WHERE command_id=?
            """,
            (
                new_state,
                now_text,
                now_text if new_state == "completed" else None,
                command_id,
            ),
        )
        command = conn.execute(
            "SELECT * FROM source_lifecycle_commands WHERE command_id=?",
            (command_id,),
        ).fetchone()
        receipt = _receipt_from_command(conn, command)
        conn.execute(
            "UPDATE source_lifecycle_commands SET receipt_json=? WHERE command_id=?",
            (
                json.dumps(
                    _receipt_payload(receipt),
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                command_id,
            ),
        )
        return receipt

    return db.run_in_transaction(execute, mode="IMMEDIATE")


def load_authorized_active_source_versions(
    db: Any, *, actor_scope: Any, source_ids: Any
) -> dict[str, int]:
    """Read exact active lifecycle versions without changing schema or data.

    This is the transaction-safe batch primitive for consumers that must bind
    a persisted derivative to the exact source generation it observed.  The
    caller is responsible for initializing the lifecycle schema before opening
    its business transaction; a missing ``lifecycle_version`` column therefore
    fails closed instead of performing DDL or committing a caller transaction.
    """

    scope = _validated_actor_scope(db, actor_scope)
    if not _column_exists(db, "source_registry", "lifecycle_version"):
        raise SourceLifecycleError(
            503,
            "source_lifecycle_schema_missing",
            "来源生命周期代次尚未初始化，派生结果必须停止读取或写入",
        )
    identifiers = tuple(
        sorted(
            {
                str(value or "").strip()
                for value in source_ids
                if str(value or "").strip()
            }
        )
    )
    if not identifiers:
        return {}
    versions: dict[str, int] = {}
    for offset in range(0, len(identifiers), 800):
        batch = identifiers[offset:offset + 800]
        placeholders = ",".join("?" for _ in batch)
        rows = db.fetchall(
            f"""
            SELECT source_id, status, lifecycle_version, raw_reference
              FROM source_registry
             WHERE source_id IN ({placeholders})
               AND client_id=? AND org_id=? AND sandbox_id=?
            """,
            (
                *batch,
                scope["client_id"],
                scope["organization_id"],
                scope["sandbox_id"],
            ),
        )
        active_reference_owners: dict[str, str] = {}
        for row in rows:
            source_id = str(row["source_id"] or "").strip()
            if str(row["status"] or "") != _ACTIVE:
                raise SourceLifecycleError(
                    410, "source_not_active", "来源已撤销或失效"
                )
            raw_reference = str(row["raw_reference"] or "").strip()
            if raw_reference.startswith("v2doc_"):
                existing_owner = active_reference_owners.get(raw_reference)
                if existing_owner and existing_owner != source_id:
                    raise SourceLifecycleError(
                        409,
                        "source_lineage_ambiguous",
                        "同一资料来源存在多张有效通行证，必须先完成来源收敛",
                    )
                active_reference_owners[raw_reference] = source_id
            versions[source_id] = int(row["lifecycle_version"])
    if set(versions) != set(identifiers):
        raise SourceLifecycleError(404, "source_not_found", "来源不存在或不可访问")
    return versions


def require_authorized_active_source(
    db: Any, *, actor_scope: Any, source_id: str
) -> AuthorizedActiveSource:
    """所有资料、搜索、向量和 AI 读取路径可复用的最终权威门。"""

    require_schema(db)
    scope = _validated_actor_scope(db, actor_scope)
    source_id = str(source_id or "").strip()
    row = db.fetchone(
        """
        SELECT source_id, status, lifecycle_version, client_id, org_id, sandbox_id
          FROM source_registry
         WHERE source_id=? AND client_id=? AND org_id=? AND sandbox_id=?
        """,
        (
            source_id,
            scope["client_id"],
            scope["organization_id"],
            scope["sandbox_id"],
        ),
    )
    if row is None:
        raise SourceLifecycleError(404, "source_not_found", "来源不存在或不可访问")
    status = str(row["status"])
    if status != _ACTIVE:
        raise SourceLifecycleError(410, "source_not_active", "来源已撤销或失效")
    return AuthorizedActiveSource(
        source_id=str(row["source_id"]),
        lifecycle_version=int(row["lifecycle_version"]),
        status=status,
        client_id=str(row["client_id"]),
        organization_id=str(row["org_id"]),
        sandbox_id=str(row["sandbox_id"]),
    )


def reconcile_source_lifecycle_effect(
    db: Any, *, effect_id: str
) -> SourceLifecycleEffectReceipt:
    """幂等执行一个外部副作用；失败先落可重试状态再抛出。"""

    require_schema(db)
    effect_id = str(effect_id or "").strip()
    row = db.fetchone(
        "SELECT * FROM source_lifecycle_effects WHERE effect_id=?", (effect_id,)
    )
    if row is None:
        raise SourceLifecycleError(404, "effect_not_found", "生命周期副作用不存在")
    if str(row["state"]) == "completed":
        return SourceLifecycleEffectReceipt(
            effect_id=effect_id,
            command_id=str(row["command_id"]),
            state="completed",
        )
    if str(row["effect_type"]) != "file_move":
        raise SourceLifecycleError(409, "unsupported_effect", "未知生命周期副作用")

    started_at = _iso(_now())
    db.run_in_transaction(
        lambda conn: conn.execute(
            """
            UPDATE source_lifecycle_effects
               SET state='running', attempts=attempts+1,
                   last_error=NULL, updated_at=?
             WHERE effect_id=? AND state!='completed'
            """,
            (started_at, effect_id),
        ),
        mode="IMMEDIATE",
    )
    detail = json.loads(str(row["detail_json"] or "{}"))
    source_path = Path(str(detail.get("source_path") or ""))
    recycle_path = Path(str(detail.get("recycle_path") or ""))
    try:
        if recycle_path.is_file() and not source_path.exists():
            pass
        elif source_path.is_file():
            recycle_path.parent.mkdir(parents=True, exist_ok=True)
            source_path.replace(recycle_path)
        else:
            raise OSError("来源原件和回收原件都不存在，不能确认文件副作用")
        expected_hash = str(detail.get("checksum_sha256") or "")
        if expected_hash and _file_sha256(recycle_path) != expected_hash:
            raise OSError("回收原件校验和不一致")
    except OSError as exc:
        failed_at = _iso(_now())
        db.run_in_transaction(
            lambda conn: conn.execute(
                """
                UPDATE source_lifecycle_effects
                   SET state='failed_retryable', last_error=?, updated_at=?
                 WHERE effect_id=?
                """,
                (str(exc), failed_at, effect_id),
            ),
            mode="IMMEDIATE",
        )
        raise

    completed_at = _iso(_now())

    def complete(conn: Any) -> None:
        conn.execute(
            """
            UPDATE source_lifecycle_effects
               SET state='completed', last_error=NULL,
                   updated_at=?, completed_at=?
             WHERE effect_id=?
            """,
            (completed_at, completed_at, effect_id),
        )
        remaining = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM source_lifecycle_effects
                 WHERE command_id=? AND state!='completed'
                """,
                (str(row["command_id"]),),
            ).fetchone()[0]
        )
        if remaining == 0:
            conn.execute(
                """
                UPDATE source_lifecycle_commands
                   SET state='completed', updated_at=?, completed_at=?
                 WHERE command_id=?
                """,
                (completed_at, completed_at, str(row["command_id"])),
            )

    db.run_in_transaction(complete, mode="IMMEDIATE")
    return SourceLifecycleEffectReceipt(
        effect_id=effect_id,
        command_id=str(row["command_id"]),
        state="completed",
    )


def stage_restore_payloads(
    *, receipt: Any, data_dir: str | Path
) -> RestorePayloadStage:
    """把回收原件复制到隔离暂存区；不改变数据库和权威状态。"""

    command_id = str(_value(receipt, "command_id", "") or "").strip()
    manifest = tuple(_value(receipt, "file_manifest", ()) or ())
    if not command_id or not manifest:
        raise SourceLifecycleError(409, "restore_manifest_missing", "撤销回执没有原件清单")
    stage_root = Path(data_dir) / ".yiyu_restore_stage" / command_id
    stage_root.mkdir(parents=True, exist_ok=True)
    payloads: list[RestorePayload] = []
    for index, item in enumerate(manifest):
        recycle_path = Path(str(_value(item, "recycle_path", "") or ""))
        original_path = Path(str(_value(item, "original_path", "") or ""))
        effect_id = str(_value(item, "effect_id", "") or "")
        expected_hash = str(_value(item, "checksum_sha256", "") or "")
        if not recycle_path.is_file():
            raise SourceLifecycleError(409, "recycle_payload_missing", "回收原件不存在")
        actual_hash = _file_sha256(recycle_path)
        if expected_hash and actual_hash != expected_hash:
            raise SourceLifecycleError(409, "recycle_payload_changed", "回收原件校验失败")
        staging_path = stage_root / f"{index:04d}-{original_path.name}"
        shutil.copy2(recycle_path, staging_path)
        payloads.append(
            RestorePayload(
                effect_id=effect_id,
                staging_path=str(staging_path),
                original_path=str(original_path),
                recycle_path=str(recycle_path),
                checksum_sha256=actual_hash,
            )
        )
    return RestorePayloadStage(command_id=command_id, payloads=tuple(payloads))


def _restore_request_hash(scope: Mapping[str, str], revoke_command_id: str) -> str:
    return _canonical_hash(
        {
            "command_type": "restore",
            "revoke_command_id": revoke_command_id,
            "actor_scope": scope,
        }
    )


def _validate_restore_payload_manifest(
    db: Any, *, revoke_command_id: str, payloads: tuple[Any, ...]
) -> None:
    """证明每个暂存原件都来自该撤销命令，拒绝替换路径或漏文件。"""

    effect_rows = db.fetchall(
        """
        SELECT effect_id, detail_json FROM source_lifecycle_effects
         WHERE command_id=? AND effect_type='file_move' AND state='completed'
         ORDER BY effect_id
        """,
        (revoke_command_id,),
    )
    expected: dict[str, Mapping[str, Any]] = {
        str(row["effect_id"]): json.loads(str(row["detail_json"] or "{}"))
        for row in effect_rows
    }
    received_ids = [str(_value(item, "effect_id", "") or "") for item in payloads]
    if not expected or len(received_ids) != len(set(received_ids)):
        raise SourceLifecycleError(409, "restore_manifest_invalid", "恢复原件清单为空或重复")
    if set(received_ids) != set(expected):
        raise SourceLifecycleError(
            409, "restore_manifest_mismatch", "恢复原件清单与原撤销清单不一致"
        )
    for payload in payloads:
        effect_id = str(_value(payload, "effect_id", "") or "")
        detail = expected[effect_id]
        for field in ("original_path", "recycle_path", "checksum_sha256"):
            actual = str(_value(payload, field, "") or "")
            authoritative = str(detail.get(field) or "")
            if actual != authoritative:
                raise SourceLifecycleError(
                    409,
                    "restore_manifest_changed",
                    "恢复原件清单中的路径或校验值已被改变",
                )


def _validate_restore_sources(
    conn: Any,
    *,
    revoke_command: Any,
    revoke_command_id: str,
    now: datetime,
) -> list[Any]:
    rows = conn.execute(
        """
        SELECT t.source_id, s.status, s.lifecycle_version, s.retention_until
          FROM source_lifecycle_command_targets t
          JOIN source_registry s ON s.source_id=t.source_id
         WHERE t.command_id=?
           AND s.org_id=? AND s.sandbox_id=? AND s.client_id=?
         ORDER BY t.source_id
        """,
        (
            revoke_command_id,
            str(revoke_command["organization_id"]),
            str(revoke_command["sandbox_id"]),
            str(revoke_command["client_id"]),
        ),
    ).fetchall()
    expected_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM source_lifecycle_command_targets WHERE command_id=?",
            (revoke_command_id,),
        ).fetchone()[0]
    )
    if not rows or len(rows) != expected_count:
        raise SourceLifecycleError(404, "restore_sources_missing", "撤销来源集合不完整")
    for row in rows:
        if str(row["status"]) == "purged":
            raise SourceLifecycleError(410, "source_purged", "来源已永久清除，不能恢复")
        retention = _parse_time(row["retention_until"])
        if retention is None or retention <= now:
            raise SourceLifecycleError(410, "retention_expired", "来源保留期已结束")
        if str(row["status"]) != _REVOKED:
            raise SourceLifecycleError(409, "source_not_revoked", "来源当前不是可恢复状态")
    return rows


def _validate_frozen_restore_sources(
    conn: Any,
    *,
    restore_command_id: str,
    revoke_command: Any,
) -> list[Any]:
    """按已冻结版本复核资格；保留期以命令成功准备的时点为准。"""

    rows = conn.execute(
        """
        SELECT t.source_id, t.expected_lifecycle_version,
               s.status, s.lifecycle_version
          FROM source_lifecycle_command_targets t
          JOIN source_registry s ON s.source_id=t.source_id
         WHERE t.command_id=?
           AND s.org_id=? AND s.sandbox_id=? AND s.client_id=?
         ORDER BY t.source_id
        """,
        (
            restore_command_id,
            str(revoke_command["organization_id"]),
            str(revoke_command["sandbox_id"]),
            str(revoke_command["client_id"]),
        ),
    ).fetchall()
    expected_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM source_lifecycle_command_targets WHERE command_id=?",
            (restore_command_id,),
        ).fetchone()[0]
    )
    if not rows or len(rows) != expected_count:
        raise SourceLifecycleError(404, "restore_sources_missing", "恢复来源集合不完整")
    for row in rows:
        if str(row["status"]) != _REVOKED:
            raise SourceLifecycleError(409, "source_not_revoked", "来源当前不是可恢复状态")
        if int(row["lifecycle_version"]) != int(row["expected_lifecycle_version"]):
            raise SourceLifecycleError(409, "restore_version_conflict", "来源版本已变化")
    return rows


def _validate_restore_document_chain(
    conn: Any, *, document_id: str, client_id: str
) -> None:
    document_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM documents WHERE id=? AND client_id=?",
            (document_id, client_id),
        ).fetchone()[0]
    )
    v2_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM v2_documents WHERE document_id=? AND client_id=?",
            (document_id, client_id),
        ).fetchone()[0]
    )
    if document_count != 1:
        raise SourceLifecycleError(409, "restore_document_missing", "恢复时文档已不存在")
    if v2_count < 1:
        raise SourceLifecycleError(409, "restore_v2_missing", "恢复时资料链已断开")


def _restore_effect_detail(payload: Any) -> dict[str, str]:
    return {
        "revoke_effect_id": str(_value(payload, "effect_id", "") or ""),
        "staging_path": str(_value(payload, "staging_path", "") or ""),
        "original_path": str(_value(payload, "original_path", "") or ""),
        "recycle_path": str(_value(payload, "recycle_path", "") or ""),
        "checksum_sha256": str(_value(payload, "checksum_sha256", "") or ""),
    }


def _validate_restore_file_candidate(payload: Any) -> None:
    detail = _restore_effect_detail(payload)
    expected_hash = detail["checksum_sha256"]
    candidates = (
        Path(detail["staging_path"]),
        Path(detail["original_path"]),
        Path(detail["recycle_path"]),
    )
    for candidate in candidates:
        if candidate.is_file():
            if expected_hash and _file_sha256(candidate) != expected_hash:
                raise SourceLifecycleError(409, "restore_payload_changed", "恢复原件校验失败")
            return
    raise SourceLifecycleError(409, "restore_payload_missing", "恢复暂存原件不存在")


def _reconcile_restore_file_effect(db: Any, effect_id: str) -> None:
    """使单个恢复文件效果幂等收敛；进度先落库，再触碰文件。"""

    started_at = _iso(_now())

    def start(conn: Any) -> Any:
        row = conn.execute(
            "SELECT * FROM source_lifecycle_effects WHERE effect_id=?",
            (effect_id,),
        ).fetchone()
        if row is None or str(row["effect_type"]) != "restore_file_move":
            raise SourceLifecycleError(404, "restore_effect_missing", "恢复文件效果不存在")
        if str(row["state"]) == "completed":
            return row
        conn.execute(
            """
            UPDATE source_lifecycle_effects
               SET state='processing', attempts=attempts+1,
                   last_error=NULL, updated_at=?
             WHERE effect_id=?
            """,
            (started_at, effect_id),
        )
        return conn.execute(
            "SELECT * FROM source_lifecycle_effects WHERE effect_id=?",
            (effect_id,),
        ).fetchone()

    row = db.run_in_transaction(start, mode="IMMEDIATE")
    if str(row["state"]) == "completed":
        return
    detail = json.loads(str(row["detail_json"] or "{}"))
    staging_path = Path(str(detail.get("staging_path") or ""))
    original_path = Path(str(detail.get("original_path") or ""))
    recycle_path = Path(str(detail.get("recycle_path") or ""))
    expected_hash = str(detail.get("checksum_sha256") or "")
    try:
        if original_path.is_file():
            if expected_hash and _file_sha256(original_path) != expected_hash:
                raise OSError("已恢复原件校验失败")
        else:
            if not staging_path.is_file():
                if not recycle_path.is_file():
                    raise OSError("恢复暂存原件和回收原件都不存在")
                if expected_hash and _file_sha256(recycle_path) != expected_hash:
                    raise OSError("回收原件校验失败")
                staging_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(recycle_path, staging_path)
            if expected_hash and _file_sha256(staging_path) != expected_hash:
                raise OSError("恢复暂存原件校验失败")
            original_path.parent.mkdir(parents=True, exist_ok=True)
            staging_path.replace(original_path)
    except OSError as exc:
        failed_at = _iso(_now())
        db.run_in_transaction(
            lambda conn: conn.execute(
                """
                UPDATE source_lifecycle_effects
                   SET state='failed_retryable', last_error=?, updated_at=?
                 WHERE effect_id=?
                """,
                (str(exc), failed_at, effect_id),
            ),
            mode="IMMEDIATE",
        )
        raise

    completed_at = _iso(_now())
    db.run_in_transaction(
        lambda conn: conn.execute(
            """
            UPDATE source_lifecycle_effects
               SET state='completed', last_error=NULL, updated_at=?, completed_at=?
             WHERE effect_id=?
            """,
            (completed_at, completed_at, effect_id),
        ),
        mode="IMMEDIATE",
    )


def _compensate_restore_file_effects(
    db: Any, *, restore_command_id: str, error: Exception
) -> None:
    """DB 激活失败时把已搬回原路径的原件退回隔离暂存区。"""

    rows = db.fetchall(
        """
        SELECT effect_id, detail_json FROM source_lifecycle_effects
         WHERE command_id=? AND effect_type='restore_file_move'
        """,
        (restore_command_id,),
    )
    for row in rows:
        detail = json.loads(str(row["detail_json"] or "{}"))
        original_path = Path(str(detail.get("original_path") or ""))
        staging_path = Path(str(detail.get("staging_path") or ""))
        expected_hash = str(detail.get("checksum_sha256") or "")
        state = "compensated"
        last_error = str(error)
        try:
            if original_path.is_file():
                if expected_hash and _file_sha256(original_path) != expected_hash:
                    raise OSError("补偿时原路径文件校验失败")
                staging_path.parent.mkdir(parents=True, exist_ok=True)
                original_path.replace(staging_path)
        except OSError as compensation_error:
            state = "failed_retryable"
            last_error = f"{error}; compensation: {compensation_error}"
        updated_at = _iso(_now())
        db.run_in_transaction(
            lambda conn, effect_id=str(row["effect_id"]), effect_state=state,
            effect_error=last_error: conn.execute(
                """
                UPDATE source_lifecycle_effects
                   SET state=?, last_error=?, updated_at=?, completed_at=NULL
                 WHERE effect_id=?
                """,
                (effect_state, effect_error, updated_at, effect_id),
            ),
            mode="IMMEDIATE",
        )


def execute_restore_source(
    db: Any,
    *,
    actor_scope: Any,
    command_id: str,
    idempotency_key: str,
    staged_payloads: Any,
) -> SourceLifecycleReceipt:
    """校验保留期后，以原稳定编号恢复来源、文档、事实和原件。"""

    require_schema(db)
    scope = _validated_actor_scope(db, actor_scope)
    revoke_command_id = str(command_id or "").strip()
    idempotency_key = str(idempotency_key or "").strip()
    if not revoke_command_id or not idempotency_key:
        raise SourceLifecycleError(400, "missing_restore_input", "恢复命令和幂等键不能为空")
    if str(_value(staged_payloads, "command_id", "")) != revoke_command_id:
        raise SourceLifecycleError(409, "restore_stage_mismatch", "恢复暂存包不属于该撤销命令")

    revoke_command = db.fetchone(
        "SELECT * FROM source_lifecycle_commands WHERE command_id=?",
        (revoke_command_id,),
    )
    if revoke_command is None or str(revoke_command["command_type"]) != "revoke":
        raise SourceLifecycleError(404, "revoke_command_not_found", "撤销命令不存在")
    if (
        str(revoke_command["organization_id"]) != scope["organization_id"]
        or str(revoke_command["sandbox_id"]) != scope["sandbox_id"]
        or str(revoke_command["client_id"]) != scope["client_id"]
    ):
        raise SourceLifecycleError(404, "revoke_command_not_found", "撤销命令不存在")

    request_hash = _restore_request_hash(scope, revoke_command_id)
    existing = db.fetchone(
        """
        SELECT * FROM source_lifecycle_commands
         WHERE sandbox_id=? AND idempotency_key=?
        """,
        (scope["sandbox_id"], idempotency_key),
    )
    if existing is not None:
        if str(existing["request_hash"]) != request_hash:
            raise SourceLifecycleError(409, "idempotency_conflict", "恢复幂等键已用于不同请求")
        if str(existing["state"]) == "completed":
            return db.run_in_transaction(
                lambda conn: _receipt_from_command(conn, existing), mode="DEFERRED"
            )

    restore_command_id = (
        str(existing["command_id"]) if existing is not None else f"slc_{uuid.uuid4().hex}"
    )
    payloads = tuple(_value(staged_payloads, "payloads", ()) or ())
    if not payloads:
        raise SourceLifecycleError(409, "restore_payload_missing", "恢复暂存包为空")
    _validate_restore_payload_manifest(
        db, revoke_command_id=revoke_command_id, payloads=payloads
    )
    for payload in payloads:
        _validate_restore_file_candidate(payload)
    prepared_at = _iso(_now())

    def prepare(conn: Any) -> None:
        current = conn.execute(
            """
            SELECT * FROM source_lifecycle_commands
             WHERE sandbox_id=? AND idempotency_key=?
            """,
            (scope["sandbox_id"], idempotency_key),
        ).fetchone()
        if current is not None:
            if str(current["request_hash"]) != request_hash:
                raise SourceLifecycleError(409, "idempotency_conflict", "恢复幂等键冲突")
            # 保留期资格已在首次 prepared 事务冻结；重试只允许同一来源版本继续。
            _validate_frozen_restore_sources(
                conn,
                restore_command_id=restore_command_id,
                revoke_command=revoke_command,
            )
        else:
            current_sources = _validate_restore_sources(
                conn,
                revoke_command=revoke_command,
                revoke_command_id=revoke_command_id,
                now=_now(),
            )
            _validate_restore_document_chain(
                conn,
                document_id=str(revoke_command["target_id"]),
                client_id=scope["client_id"],
            )
            conn.execute(
                """
                INSERT INTO source_lifecycle_commands(
                    command_id, command_type, target_kind, target_id,
                    actor_id, organization_id, sandbox_id, client_id,
                    idempotency_key, request_hash, reason, state,
                    created_at, updated_at
                ) VALUES(?, 'restore', 'revoke_command', ?, ?, ?, ?, ?, ?, ?,
                         '恢复已撤销来源', 'prepared', ?, ?)
                """,
                (
                    restore_command_id,
                    revoke_command_id,
                    scope["actor_id"],
                    scope["organization_id"],
                    scope["sandbox_id"],
                    scope["client_id"],
                    idempotency_key,
                    request_hash,
                    prepared_at,
                    prepared_at,
                ),
            )
            conn.executemany(
                """
                INSERT INTO source_lifecycle_command_targets(
                    command_id, source_id, target_kind, target_id,
                    expected_lifecycle_version, prior_status, created_at
                ) VALUES(?, ?, 'revoke_command', ?, ?, ?, ?)
                """,
                [
                    (
                        restore_command_id,
                        str(row["source_id"]),
                        revoke_command_id,
                        int(row["lifecycle_version"]),
                        str(row["status"]),
                        prepared_at,
                    )
                    for row in current_sources
                ],
            )

        _validate_restore_document_chain(
            conn,
            document_id=str(revoke_command["target_id"]),
            client_id=scope["client_id"],
        )
        for payload in payloads:
            detail = _restore_effect_detail(payload)
            effect_key = detail["revoke_effect_id"]
            effect_id = "slfx_" + hashlib.sha256(
                f"{restore_command_id}:restore_file_move:{effect_key}".encode("utf-8")
            ).hexdigest()[:24]
            conn.execute(
                """
                INSERT OR IGNORE INTO source_lifecycle_effects(
                    effect_id, command_id, effect_type, effect_key, state,
                    detail_json, created_at, updated_at
                ) VALUES(?, ?, 'restore_file_move', ?, 'pending', ?, ?, ?)
                """,
                (
                    effect_id,
                    restore_command_id,
                    effect_key,
                    json.dumps(detail, ensure_ascii=False, sort_keys=True),
                    prepared_at,
                    prepared_at,
                ),
            )

    db.run_in_transaction(prepare, mode="IMMEDIATE")

    def validate_before_file_move(conn: Any) -> None:
        _validate_frozen_restore_sources(
            conn,
            restore_command_id=restore_command_id,
            revoke_command=revoke_command,
        )
        _validate_restore_document_chain(
            conn,
            document_id=str(revoke_command["target_id"]),
            client_id=scope["client_id"],
        )
        effect_count = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM source_lifecycle_effects
                 WHERE command_id=? AND effect_type='restore_file_move'
                """,
                (restore_command_id,),
            ).fetchone()[0]
        )
        if effect_count != len(payloads):
            raise SourceLifecycleError(409, "restore_effects_incomplete", "恢复文件效果集合不完整")

    db.run_in_transaction(validate_before_file_move, mode="IMMEDIATE")
    restore_effects = db.fetchall(
        """
        SELECT effect_id FROM source_lifecycle_effects
         WHERE command_id=? AND effect_type='restore_file_move'
         ORDER BY effect_id
        """,
        (restore_command_id,),
    )
    restored_at = _iso(_now())

    def activate(conn: Any) -> SourceLifecycleReceipt:
        restore_command = conn.execute(
            "SELECT * FROM source_lifecycle_commands WHERE command_id=?",
            (restore_command_id,),
        ).fetchone()
        if restore_command is None:
            raise SourceLifecycleError(404, "restore_command_missing", "恢复命令不存在")
        if str(restore_command["state"]) == "completed":
            return _receipt_from_command(conn, restore_command)
        current_sources = _validate_frozen_restore_sources(
            conn,
            restore_command_id=restore_command_id,
            revoke_command=revoke_command,
        )
        document_id = str(revoke_command["target_id"])
        _validate_restore_document_chain(
            conn, document_id=document_id, client_id=scope["client_id"]
        )
        incomplete_effects = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM source_lifecycle_effects
                 WHERE command_id=? AND effect_type='restore_file_move'
                   AND state!='completed'
                """,
                (restore_command_id,),
            ).fetchone()[0]
        )
        if incomplete_effects:
            raise SourceLifecycleError(409, "restore_effects_incomplete", "恢复文件效果尚未完成")
        for row in current_sources:
            source_id = str(row["source_id"])
            changed = conn.execute(
                """
                UPDATE source_registry
                   SET status='active', lifecycle_version=lifecycle_version+1,
                       restored_at=?, retention_until=NULL,
                       revoked_at=NULL, revoked_by=NULL, revoke_reason=NULL,
                       last_lifecycle_command_id=?, updated_at=?
                 WHERE source_id=? AND status='revoked' AND lifecycle_version=?
                """,
                (
                    restored_at,
                    restore_command_id,
                    restored_at,
                    source_id,
                    int(row["expected_lifecycle_version"]),
                ),
            ).rowcount
            if changed != 1:
                raise SourceLifecycleError(409, "restore_cas_failed", "来源并发变化")

        # Revocation-time searchability is historical audit data, not current
        # authority.  A restore may reopen reads only when the present
        # document/v2/knowledge/chunk/import projections still form a complete
        # queryable chain.  Otherwise an incomplete legacy row could regain
        # search access merely because it was searchable before revocation.
        searchable = 1 if _content_queryable_after_authorization(
            conn,
            document_id=document_id,
            client_id=str(scope["client_id"]),
        ) else 0
        document_changed = conn.execute(
            """
            UPDATE documents
               SET lifecycle_status='active', is_searchable=?,
                   searchable_before_source_revoke=NULL
             WHERE id=? AND client_id=?
            """,
            (searchable, document_id, scope["client_id"]),
        ).rowcount
        if document_changed != 1:
            raise SourceLifecycleError(409, "restore_document_missing", "恢复时文档已不存在")
        v2_changed = conn.execute(
            """
            UPDATE v2_documents
               SET lifecycle_status='active', is_searchable=?,
                   searchable_before_source_revoke=NULL
             WHERE document_id=? AND client_id=?
            """,
            (searchable, document_id, scope["client_id"]),
        ).rowcount
        if v2_changed < 1:
            raise SourceLifecycleError(409, "restore_v2_missing", "恢复时资料链已断开")
        source_ids = [str(row["source_id"]) for row in current_sources]
        from .team_sync_executor import stage_source_lifecycle_sync_in_transaction

        stage_source_lifecycle_sync_in_transaction(conn, source_ids=source_ids)
        _restore_facts_for_sources(
            conn,
            source_ids=source_ids,
            command_id=revoke_command_id,
            searchable=searchable,
        )
        conn.execute(
            """
            UPDATE source_lifecycle_commands
               SET state='completed', updated_at=?, completed_at=?
             WHERE command_id=?
            """,
            (restored_at, restored_at, restore_command_id),
        )
        restore_command = conn.execute(
            "SELECT * FROM source_lifecycle_commands WHERE command_id=?",
            (restore_command_id,),
        ).fetchone()
        receipt = _receipt_from_command(conn, restore_command)
        conn.execute(
            "UPDATE source_lifecycle_commands SET receipt_json=? WHERE command_id=?",
            (
                json.dumps(
                    _receipt_payload(receipt), ensure_ascii=False, sort_keys=True
                ),
                restore_command_id,
            ),
        )
        return receipt

    try:
        for effect in restore_effects:
            _reconcile_restore_file_effect(db, str(effect["effect_id"]))
        return db.run_in_transaction(activate, mode="IMMEDIATE")
    except Exception as exc:
        _compensate_restore_file_effects(
            db, restore_command_id=restore_command_id, error=exc
        )
        raise


def _remote_transition_allowed(current_status: str, incoming_status: str) -> bool:
    """远端事件只可保持或收紧墓碑；恢复必须走本地权威命令。"""

    if current_status == "purged":
        return incoming_status == "purged"
    if current_status == "superseded":
        return incoming_status in {"superseded", "purged"}
    if current_status == _REVOKED:
        return incoming_status in {_REVOKED, "superseded", "purged"}
    if incoming_status == _ACTIVE:
        # A remote event may confirm an already-active receipt, but it must
        # never promote an uncommitted local ``preparing`` source or reopen a
        # terminal source.  Activation/restore require their local authority
        # transactions.
        return current_status == _ACTIVE
    return True


def _content_queryable_after_authorization(
    conn: Any,
    *,
    document_id: str,
    client_id: str,
) -> bool:
    """Evaluate content/parse/version/commit facts without granting authority.

    Source authorization is deliberately evaluated by the caller.  This helper
    answers only whether restoring that authorization may reopen the read
    projection.  A latest import ledger row, when present, must be committed.
    """

    has_attempt_ledger = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='import_activation_attempts'"
    ).fetchone() is not None
    attempt_projection = (
        """
        (
            SELECT a.state
              FROM import_activation_attempts a
             WHERE a.client_id=d.client_id AND a.document_id=d.id
             ORDER BY a.generation DESC, a.created_at DESC
             LIMIT 1
        ) AS latest_attempt_state
        """
        if has_attempt_ledger
        else "NULL AS latest_attempt_state"
    )
    row = conn.execute(
        f"""
        SELECT COALESCE(d.content_search_eligible, 0) AS document_eligible,
               COALESCE(vd.content_search_eligible, 0) AS v2_eligible,
               vd.parse_status,
               COALESCE(vd.section_count, 0) AS declared_section_count,
               COALESCE(vd.chunk_count, 0) AS declared_chunk_count,
               (SELECT COUNT(1) FROM v2_sections s WHERE s.v2_document_id=vd.id) AS actual_section_count,
               (SELECT COUNT(1) FROM v2_chunks c WHERE c.v2_document_id=vd.id) AS actual_chunk_count,
               kd.lifecycle_status AS knowledge_status,
               kd.vector_status,
               COALESCE(kd.version_chain_id, '') AS version_chain_id,
               COALESCE(kd.version_number, 0) AS version_number,
               {attempt_projection}
          FROM documents d
          JOIN v2_documents vd
            ON vd.document_id=d.id AND vd.client_id=d.client_id
          JOIN knowledge_documents kd
            ON kd.document_id=d.id AND kd.client_id=d.client_id
         WHERE d.id=? AND d.client_id=?
        """,
        (document_id, client_id),
    ).fetchall()
    if len(row) != 1:
        return False
    projection = row[0]
    latest_attempt_state = str(projection["latest_attempt_state"] or "").strip()
    return bool(
        int(projection["document_eligible"] or 0) == 1
        and int(projection["v2_eligible"] or 0) == 1
        and str(projection["parse_status"] or "") in {"ready", "partial_ready"}
        and int(projection["actual_section_count"] or 0) > 0
        and int(projection["actual_chunk_count"] or 0) > 0
        and int(projection["declared_section_count"] or 0)
        == int(projection["actual_section_count"] or 0)
        and int(projection["declared_chunk_count"] or 0)
        == int(projection["actual_chunk_count"] or 0)
        and str(projection["knowledge_status"] or "") == "current"
        and str(projection["vector_status"] or "") == "chunk_indexed"
        and str(projection["version_chain_id"] or "").strip()
        and int(projection["version_number"] or 0) > 0
        and (not latest_attempt_state or latest_attempt_state == "committed")
    )


def _project_document_lifecycle_for_reference(
    conn: Any,
    *,
    raw_reference: str,
    client_id: str,
    organization_id: str,
    sandbox_id: str,
) -> None:
    """按整个文档的规范来源聚合读投影，并主动纠正历史漂移。"""

    raw_reference = str(raw_reference or "").strip()
    if not raw_reference:
        return
    document_ids = resolve_document_ids_for_lineage_reference(
        conn, raw_reference=raw_reference, client_id=client_id
    )
    for document_id in document_ids:
        references = resolve_document_lineage_references(
            conn, document_id=document_id, client_id=client_id
        )
        if not references:
            continue
        placeholders = ",".join("?" for _ in references)
        source_rows = conn.execute(
            f"""
            SELECT status FROM source_registry
             WHERE raw_reference IN ({placeholders})
               AND client_id=? AND org_id=? AND sandbox_id=?
            """,
            (*references, client_id, organization_id, sandbox_id),
        ).fetchall()
        if not source_rows:
            continue

        non_active = [
            str(row["status"] or "").strip().lower()
            for row in source_rows
            if str(row["status"] or "").strip().lower() != _ACTIVE
        ]
        if non_active:
            priority = {"purged": 3, "superseded": 2, _REVOKED: 1}
            projection_status = max(
                non_active, key=lambda status: priority.get(status, 0)
            )
            if projection_status not in _TERMINAL_STATUSES:
                projection_status = _REVOKED
            searchable = 0
        else:
            projection_status = _ACTIVE
            searchable = 1 if _content_queryable_after_authorization(
                conn,
                document_id=document_id,
                client_id=client_id,
            ) else 0

        conn.execute(
            """
            UPDATE v2_documents
               SET lifecycle_status=?, is_searchable=?
             WHERE document_id=? AND client_id=?
            """,
            (projection_status, searchable, document_id, client_id),
        )
        conn.execute(
            """
            UPDATE documents
               SET lifecycle_status=?, is_searchable=?
             WHERE id=? AND client_id=?
            """,
            (projection_status, searchable, document_id, client_id),
        )


def apply_remote_lifecycle_event(
    db: Any,
    *,
    source_id: str,
    incoming_status: str,
    incoming_lifecycle_version: int,
    organization_id: str,
    sandbox_id: str,
    event_id: str,
    occurred_at: str,
) -> RemoteLifecycleEventReceipt:
    """按单调版本应用同步事件；旧 active 永远不能覆盖新墓碑。"""

    require_schema(db)
    source_id = str(source_id or "").strip()
    incoming_status = str(incoming_status or "").strip().lower()
    organization_id = str(organization_id or "").strip()
    sandbox_id = str(sandbox_id or "").strip()
    event_id = str(event_id or "").strip()
    if incoming_status not in _REMOTE_STATUSES:
        raise SourceLifecycleError(400, "invalid_remote_status", "同步生命周期状态无效")
    if not source_id or not organization_id or not sandbox_id or not event_id:
        raise SourceLifecycleError(400, "missing_remote_event", "同步事件范围不完整")
    incoming_lifecycle_version = int(incoming_lifecycle_version)

    def apply(conn: Any) -> RemoteLifecycleEventReceipt:
        replay = conn.execute(
            "SELECT * FROM source_lifecycle_remote_events WHERE event_id=?",
            (event_id,),
        ).fetchone()
        if replay is not None:
            if (
                str(replay["source_id"]) != source_id
                or str(replay["organization_id"]) != organization_id
                or str(replay["sandbox_id"]) != sandbox_id
                or str(replay["incoming_status"]) != incoming_status
                or int(replay["incoming_lifecycle_version"])
                != incoming_lifecycle_version
                or str(replay["occurred_at"]) != str(occurred_at)
            ):
                raise SourceLifecycleError(
                    409,
                    "remote_event_id_conflict",
                    "同一个同步事件编号已用于不同生命周期内容",
                )
            result_status = str(replay["result_status"] or "")
            result_version = int(replay["result_lifecycle_version"] or 0)
            if not result_status or result_version <= 0:
                current = conn.execute(
                    "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
                    (source_id,),
                ).fetchone()
                if current is None:
                    raise SourceLifecycleError(404, "source_not_found", "同步来源不存在")
                result_status = str(current["status"])
                result_version = int(current["lifecycle_version"])
            return RemoteLifecycleEventReceipt(
                event_id=event_id,
                source_id=source_id,
                applied=bool(replay["applied"]),
                lifecycle_version=result_version,
                status=result_status,
                reason=str(replay["reason"]),
            )

        source = conn.execute(
            """
            SELECT * FROM source_registry
             WHERE source_id=? AND org_id=? AND sandbox_id=?
            """,
            (source_id, organization_id, sandbox_id),
        ).fetchone()
        if source is None:
            raise SourceLifecycleError(404, "source_not_found", "同步来源不存在或越权")
        current_version = int(source["lifecycle_version"])
        current_status = str(source["status"])
        applied = False
        reason = "stale_or_duplicate_version"
        if incoming_lifecycle_version > current_version:
            if not _remote_transition_allowed(current_status, incoming_status):
                reason = "terminal_transition_requires_authoritative_command"
            else:
                changed = conn.execute(
                    """
                    UPDATE source_registry
                       SET status=?, lifecycle_version=?, updated_at=?
                     WHERE source_id=? AND status=? AND lifecycle_version=?
                    """,
                    (
                        incoming_status,
                        incoming_lifecycle_version,
                        occurred_at,
                        source_id,
                        current_status,
                        current_version,
                    ),
                ).rowcount
                if changed == 1:
                    applied = True
                    reason = "applied"
                    unavailable = incoming_status != _ACTIVE
                    raw_reference = str(source["raw_reference"] or "")
                    _project_document_lifecycle_for_reference(
                        conn,
                        raw_reference=raw_reference,
                        client_id=str(source["client_id"]),
                        organization_id=organization_id,
                        sandbox_id=sandbox_id,
                    )
                else:
                    reason = "concurrent_source_change"
                if changed == 1 and unavailable:
                    _revoke_facts_for_sources(
                        conn,
                        source_ids=[source_id],
                        command_id=f"remote:{event_id}",
                    )
                elif changed == 1:
                    _restore_facts_for_sources(
                        conn,
                        source_ids=[source_id],
                        command_id=None,
                        searchable=1,
                    )

        current = conn.execute(
            "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
            (source_id,),
        ).fetchone()
        recorded_at = _iso(_now())
        conn.execute(
            """
            INSERT INTO source_lifecycle_remote_events(
                event_id, source_id, organization_id, sandbox_id,
                incoming_status, incoming_lifecycle_version, occurred_at,
                applied, reason, result_status, result_lifecycle_version, recorded_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                source_id,
                organization_id,
                sandbox_id,
                incoming_status,
                incoming_lifecycle_version,
                occurred_at,
                1 if applied else 0,
                reason,
                str(current["status"]),
                int(current["lifecycle_version"]),
                recorded_at,
            ),
        )
        return RemoteLifecycleEventReceipt(
            event_id=event_id,
            source_id=source_id,
            applied=applied,
            lifecycle_version=int(current["lifecycle_version"]),
            status=str(current["status"]),
            reason=reason,
        )

    return db.run_in_transaction(apply, mode="IMMEDIATE")


__all__ = [
    "AuthorizedActiveSource",
    "RemoteLifecycleEventReceipt",
    "ResolvedSourceTarget",
    "RestorePayload",
    "RestorePayloadStage",
    "SourceLifecycleEffectReceipt",
    "SourceLifecycleError",
    "SourceLifecyclePreflight",
    "SourceLifecycleReceipt",
    "apply_remote_lifecycle_event",
    "ensure_lifecycle_version_schema",
    "ensure_schema",
    "execute_restore_source",
    "execute_revoke_source",
    "preflight_source_lifecycle",
    "reconcile_source_lifecycle_effect",
    "revoke_active_source_in_transaction",
    "load_authorized_active_source_versions",
    "require_authorized_active_source",
    "resolve_document_source_targets",
    "stage_restore_payloads",
]
