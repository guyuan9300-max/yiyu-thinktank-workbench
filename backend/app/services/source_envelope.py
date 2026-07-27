"""来源信封闸门。

任何会进入可检索事实层或文档层的数据，都必须先取得一张仍然有效、
且归属当前业务范围的 ``source_registry`` 回执。调用方不得把登记失败
降级成 ``source_registry_id=NULL`` 后继续写入。

这是第一批统一入口，只覆盖已经接入它的写入路径；其余直接写入者仍是
待收口的架构债务，不能因为本模块存在就宣称全局入口已经完成。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, TypeVar
import uuid


_T = TypeVar("_T")


class SourceEnvelopeError(RuntimeError):
    """来源信封无法建立或登记回执不可信。"""


@dataclass(frozen=True)
class SourceEnvelope:
    source_type: str
    source_channel: str
    client_id: str
    content: str
    source_owner: str | None = None
    project_id: str | None = None
    user_id: str | None = None
    org_id: str | None = None
    sandbox_id: str | None = None
    cloud_instance_id: str | None = None
    source_time: str | None = None
    visibility_scope: str = "org"
    source_role: str | None = None
    raw_reference: str | None = None
    prev_version_id: str | None = None
    version_id: str = "v1"
    lifecycle_status: str = "active"


def _value(row: Any, key: str) -> str:
    try:
        return str(row[key] or "").strip()
    except (KeyError, IndexError, TypeError):
        return ""


def register_source_envelope(db: Any, envelope: SourceEnvelope) -> str:
    """登记并核验来源回执；失败时只允许抛错，不提供降级路径。"""

    client_id = str(envelope.client_id or "").strip()
    if not client_id:
        raise SourceEnvelopeError("source envelope requires client_id")
    raw_reference = str(envelope.raw_reference or "").strip()
    if (
        str(envelope.source_type or "").strip() == "file_import"
        and str(envelope.source_channel or "").strip() == "local_workspace"
        and raw_reference.startswith("v2doc_")
    ):
        try:
            existing_rows = db.fetchall(
                """
                SELECT source_id, content_hash, org_id, sandbox_id, cloud_instance_id
                  FROM source_registry
                 WHERE client_id = ?
                   AND source_type = 'file_import'
                   AND source_channel = 'local_workspace'
                   AND raw_reference = ?
                   AND status = ?
                 ORDER BY capture_time DESC, source_id DESC
                """,
                (client_id, raw_reference, str(envelope.lifecycle_status or "active").strip()),
            )
        except Exception as exc:
            raise SourceEnvelopeError("source registry duplicate check failed") from exc
        if len(existing_rows) > 1:
            raise SourceEnvelopeError("source registry has ambiguous active file receipts")
        if existing_rows:
            row = existing_rows[0]
            for field, expected in (
                ("org_id", envelope.org_id),
                ("sandbox_id", envelope.sandbox_id),
                ("cloud_instance_id", envelope.cloud_instance_id),
            ):
                expected_value = str(expected or "").strip()
                if expected_value and _value(row, field) != expected_value:
                    raise SourceEnvelopeError(
                        f"existing source registry receipt has mismatched {field}"
                    )
            if envelope.prev_version_id:
                # A stable document id may publish a new content version under
                # the same v2 raw_reference.  That is legal only when the
                # caller explicitly binds the successor to the one current
                # receipt found above.  The surrounding materialization
                # transaction must supersede that exact predecessor before
                # commit; any ambiguity continues to fail closed.
                if _value(row, "source_id") != str(envelope.prev_version_id).strip():
                    raise SourceEnvelopeError(
                        "file import successor does not match the active source receipt"
                    )
                existing_rows = []
            else:
                try:
                    from app.services.source_registry_store import _compute_content_hash

                    expected_hash = _compute_content_hash(envelope.content)
                except Exception:
                    expected_hash = ""
                if expected_hash and _value(row, "content_hash") != expected_hash:
                    raise SourceEnvelopeError("file import target already has a different active source receipt")
                return _value(row, "source_id")

    try:
        from app.services.source_registry_store import register_source

        source_id = str(
            register_source(
                db,
                source_type=envelope.source_type,
                source_channel=envelope.source_channel,
                source_owner=envelope.source_owner,
                client_id=client_id,
                project_id=envelope.project_id,
                user_id=envelope.user_id,
                org_id=envelope.org_id,
                sandbox_id=envelope.sandbox_id,
                cloud_instance_id=envelope.cloud_instance_id,
                source_time=envelope.source_time,
                visibility_scope=envelope.visibility_scope,
                content=envelope.content,
                source_role=envelope.source_role,
                raw_reference=envelope.raw_reference,
                prev_version_id=envelope.prev_version_id,
                version_id=envelope.version_id,
                strict_4_required=False,
                initial_status=envelope.lifecycle_status,
            )
            or ""
        ).strip()
    except Exception as exc:
        raise SourceEnvelopeError("source registry registration failed") from exc

    if not source_id:
        raise SourceEnvelopeError("source registry returned an empty receipt")

    try:
        row = db.fetchone(
            """
            SELECT source_id, client_id, project_id, user_id, org_id,
                   sandbox_id, cloud_instance_id, status
              FROM source_registry
             WHERE source_id = ?
            """,
            (source_id,),
        )
    except Exception as exc:
        raise SourceEnvelopeError("source registry receipt cannot be verified") from exc

    expected_status = str(envelope.lifecycle_status or "active").strip()
    if row is None or _value(row, "status") != expected_status:
        raise SourceEnvelopeError("source registry receipt has an unexpected lifecycle state")
    if _value(row, "client_id") != client_id:
        raise SourceEnvelopeError("source registry receipt belongs to another client")

    for field, expected in (
        ("project_id", envelope.project_id),
        ("user_id", envelope.user_id),
        ("org_id", envelope.org_id),
        ("sandbox_id", envelope.sandbox_id),
        ("cloud_instance_id", envelope.cloud_instance_id),
    ):
        expected_value = str(expected or "").strip()
        if expected_value and _value(row, field) != expected_value:
            raise SourceEnvelopeError(
                f"source registry receipt has mismatched {field}"
            )

    return source_id


def register_source_envelope_with_write(
    db: Any,
    envelope: SourceEnvelope,
    write: Callable[[str], _T],
) -> tuple[str, _T]:
    """在同一 SQLite 事务中登记来源并完成它的首个权威引用。

    ``write`` 必须只做数据库写入，且必须让新 ``source_id`` 被权威记录引用。
    Database 使用它自己的事务锁；仅拿到裸 sqlite 适配器的旧路径使用 SAVEPOINT，
    因而既能嵌入调用方事务，也不会提前提交。
    """

    def operation(_conn: Any = None) -> tuple[str, _T]:
        source_id = register_source_envelope(db, envelope)
        return source_id, write(source_id)

    runner = getattr(db, "run_in_transaction", None)
    if callable(runner):
        return runner(operation)

    conn = getattr(db, "conn", None) or getattr(db, "_c", None)
    if conn is None:
        raise SourceEnvelopeError("source envelope atomic write requires transaction support")

    savepoint = f"source_envelope_{uuid.uuid4().hex}"
    conn.execute(f"SAVEPOINT {savepoint}")
    try:
        result = operation(conn)
        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        return result
    except BaseException:
        conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def discard_unreferenced_source_envelope(db: Any, source_id: str) -> bool:
    """补偿尚未进入事实层的来源回执；已有事实引用时拒绝删除。"""

    source_id = str(source_id or "").strip()
    if not source_id:
        return False

    def discard(_conn: Any = None) -> bool:
        before = db.fetchone(
            "SELECT source_id FROM source_registry WHERE source_id = ?",
            (source_id,),
        )
        fact_columns = {
            str(row["name"] if hasattr(row, "keys") else row[1])
            for row in db.fetchall("PRAGMA table_info(atomic_facts)")
        }
        if "source_registry_id" in fact_columns and db.fetchone(
            "SELECT id FROM atomic_facts WHERE source_registry_id = ? LIMIT 1",
            (source_id,),
        ) is not None:
            return False
        table = db.fetchone(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='team_sync_state'"
        )
        if table is not None:
            db.execute("DELETE FROM team_sync_state WHERE source_id = ?", (source_id,))
        db.execute(
            "DELETE FROM source_registry WHERE source_id = ?",
            (source_id,),
        )
        after = db.fetchone(
            "SELECT source_id FROM source_registry WHERE source_id = ?",
            (source_id,),
        )
        return before is not None and after is None

    runner = getattr(db, "run_in_transaction", None)
    if callable(runner):
        return bool(runner(discard))
    return discard()
