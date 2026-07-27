"""生成型业务资料进入数据中心时使用的持久化结算回执。

为什么需要它：业务表写入、数据库投影和文件落盘无法天然组成一个原子事务。如果
页面在业务表保存后立即显示“已发布”，而文件或知识投影随后失败，用户就会看到一次
虚假成功。本模块把业务对象与一条待结算意图放在同一数据库事务中；只有结算状态到达
``completed``，调用方才可以宣称该版本已经可检索、可引用。

这里记录的是运输与结算状态，不是第二套业务真值。重试必须复用同一个来源版本；
完成回执不可被不同载荷覆盖；租约中断必须可恢复；校验必须使用提交时冻结的版本、
人物、项目、时间、组织和沙箱，不得回头读取后来已变化的“当前行”冒充历史输入。

当前实现只认证 ``weekly_review_publish``（周复盘发布）这一种结算任务，不是所有业务
写入都已接入的通用设施。其他功能只有在声明自己的任务类型、冻结载荷、成功定义、
死信/人工处理规则和合同测试后才能复用；不能仅仅往本表插入一行就宣称已完成结算。

长期导航见 ``docs/益语智库数据库高速公路-中文维护导航.md``。
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from uuid import uuid4

from app.services.runtime_schema_contracts import (
    DATA_CENTER_INGEST_OUTBOX_SCHEMA,
    require_runtime_schema_contract,
)


WEEKLY_REVIEW_JOB = "weekly_review_publish"

# 一次后端启动只生成一个实例编号。数据库中的五分钟租约负责防止正常并发重复处理；
# 进程实例、主机和 PID 则负责区分“仍在工作的持有者”和“已经崩溃的旧持有者”。
# 只有能在本机证明旧进程已死亡时才提前接管，否则仍等待租约，避免多进程互相抢占。
_PROCESS_INSTANCE_ID = f"process_{uuid4().hex}"
_PROCESS_HOST = socket.gethostname()
_PROCESS_PID = os.getpid()


class DataCenterSettlementError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class DataCenterSettlementClaim:
    outbox_id: str
    claim_token: str
    job_type: str
    source_id: str
    source_version_id: str
    sandbox_id: str
    organization_id: str
    payload: dict[str, Any]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_data_center_ingest_outbox_schema(db: Any) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS data_center_ingest_outbox (
            outbox_id TEXT PRIMARY KEY,
            job_type TEXT NOT NULL,
            source_id TEXT NOT NULL,
            source_version_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            organization_id TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            state TEXT NOT NULL CHECK(state IN (
                'pending', 'processing', 'retry', 'completed'
            )),
            claim_token TEXT NOT NULL DEFAULT '',
            claim_owner_id TEXT NOT NULL DEFAULT '',
            claim_owner_host TEXT NOT NULL DEFAULT '',
            claim_owner_pid INTEGER,
            lease_expires_at TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            result_json TEXT NOT NULL DEFAULT '{}',
            last_error_code TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE(job_type, source_id, source_version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_data_center_ingest_outbox_ready
            ON data_center_ingest_outbox(state, updated_at);
        CREATE INDEX IF NOT EXISTS idx_data_center_ingest_outbox_scope
            ON data_center_ingest_outbox(sandbox_id, organization_id, job_type, state);
        """
    )
    columns = {
        str(row["name"])
        for row in db.fetchall("PRAGMA table_info(data_center_ingest_outbox)")
    }
    if "lease_expires_at" not in columns:
        db.execute(
            "ALTER TABLE data_center_ingest_outbox ADD COLUMN lease_expires_at TEXT"
        )
    for column_name, definition in (
        ("claim_owner_id", "TEXT NOT NULL DEFAULT ''"),
        ("claim_owner_host", "TEXT NOT NULL DEFAULT ''"),
        ("claim_owner_pid", "INTEGER"),
    ):
        if column_name not in columns:
            db.execute(
                f"ALTER TABLE data_center_ingest_outbox ADD COLUMN {column_name} {definition}"
            )
    require_data_center_ingest_outbox_schema(db)


def require_data_center_ingest_outbox_schema(db: Any) -> None:
    """Validate the frozen settlement schema without attempting any repair."""

    require_runtime_schema_contract(db, DATA_CENTER_INGEST_OUTBOX_SCHEMA)


def _pid_is_alive(pid: int) -> bool:
    """只判断本机进程是否仍存在；权限不足时宁可保守地认为它仍存活。"""

    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def recover_interrupted_data_center_ingest_outbox(
    db: Any,
    *,
    process_instance_id: str | None = None,
    process_host: str | None = None,
    process_pid: int | None = None,
    pid_is_alive: Callable[[int], bool] | None = None,
) -> int:
    """把已经中断的结算显式转回可重试状态。

    正常并发仍服从租约；只有新进程能在同一主机证明旧 PID 已死亡（或 PID 已被当前
    新实例复用）时，才不等待五分钟直接恢复。可注入参数只用于隔离测试，生产调用
    使用本次启动自动生成的进程身份。
    """

    require_data_center_ingest_outbox_schema(db)
    timestamp = _now()
    current_instance = str(process_instance_id or _PROCESS_INSTANCE_ID)
    current_host = str(process_host or _PROCESS_HOST)
    current_pid = int(process_pid or _PROCESS_PID)
    is_alive = pid_is_alive or _pid_is_alive

    def _recover(conn: Any) -> int:
        rows = conn.execute(
            """
            SELECT outbox_id, claim_token, claim_owner_id, claim_owner_host,
                   claim_owner_pid, lease_expires_at
              FROM data_center_ingest_outbox
             WHERE state='processing'
            """
        ).fetchall()
        recovered = 0
        for row in rows:
            lease_expires_at = str(row["lease_expires_at"] or "")
            expired = not lease_expires_at or lease_expires_at <= timestamp
            owner_id = str(row["claim_owner_id"] or "")
            owner_host = str(row["claim_owner_host"] or "")
            owner_pid = int(row["claim_owner_pid"] or 0)
            proven_dead = False
            if owner_id and owner_id != current_instance and owner_host == current_host:
                # 同一个 PID 不可能同时属于两个活着的本机进程；实例编号不同意味着
                # PID 已被重启后的新进程复用。其他 PID 只有确认不存在时才可接管。
                proven_dead = owner_pid == current_pid or (owner_pid > 0 and not is_alive(owner_pid))
            if not expired and not proven_dead:
                continue
            cursor = conn.execute(
                """
                UPDATE data_center_ingest_outbox
                   SET state='retry', claim_token='', claim_owner_id='',
                       claim_owner_host='', claim_owner_pid=NULL, lease_expires_at=NULL,
                       last_error_code='settlement_process_interrupted',
                       last_error='上一次资料高速公路结算被进程中断，可安全续接',
                       updated_at=?
                 WHERE outbox_id=? AND state='processing' AND claim_token=?
                """,
                (timestamp, str(row["outbox_id"]), str(row["claim_token"] or "")),
            )
            recovered += int(cursor.rowcount or 0)
        return recovered

    return int(db.run_in_transaction(_recover) or 0)


def register_data_center_ingest_outbox_in_transaction(
    conn: Any,
    *,
    job_type: str,
    source_id: str,
    source_version_id: str,
    sandbox_id: str,
    organization_id: str,
    payload: dict[str, Any],
) -> str:
    require_data_center_ingest_outbox_schema(conn)
    normalized_job = str(job_type or "").strip()
    normalized_source = str(source_id or "").strip()
    normalized_version = str(source_version_id or "").strip()
    normalized_sandbox = str(sandbox_id or "").strip()
    normalized_org = str(organization_id or "").strip()
    if not all((normalized_job, normalized_source, normalized_version, normalized_sandbox)):
        raise DataCenterSettlementError(
            "settlement_identity_missing",
            "资料高速公路结算缺少稳定版本或工作空间身份",
        )
    frozen_payload = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    stable_key = "\x1f".join((normalized_job, normalized_source, normalized_version))
    outbox_id = f"dcio_{hashlib.sha256(stable_key.encode('utf-8')).hexdigest()[:24]}"
    timestamp = _now()
    existing = conn.execute(
        """
        SELECT outbox_id, sandbox_id, organization_id, payload_json
          FROM data_center_ingest_outbox
         WHERE job_type=? AND source_id=? AND source_version_id=?
        """,
        (normalized_job, normalized_source, normalized_version),
    ).fetchone()
    if existing is not None:
        existing_scope = (
            str(existing["sandbox_id"] or ""),
            str(existing["organization_id"] or ""),
        )
        if existing_scope != (normalized_sandbox, normalized_org):
            raise DataCenterSettlementError(
                "settlement_scope_mismatch",
                "资料高速公路结算工作空间不一致",
            )
        if str(existing["payload_json"] or "") != frozen_payload:
            raise DataCenterSettlementError(
                "settlement_identity_conflict",
                "同一资料版本对应了不同的冻结内容，已拒绝改写既有结算任务",
            )
        return str(existing["outbox_id"])

    conn.execute(
        """
        INSERT INTO data_center_ingest_outbox(
            outbox_id, job_type, source_id, source_version_id,
            sandbox_id, organization_id, payload_json, state,
            created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
        """,
        (
            outbox_id,
            normalized_job,
            normalized_source,
            normalized_version,
            normalized_sandbox,
            normalized_org,
            frozen_payload,
            timestamp,
            timestamp,
        ),
    )
    row = conn.execute(
        """
        SELECT outbox_id, sandbox_id, organization_id, payload_json
          FROM data_center_ingest_outbox
         WHERE job_type=? AND source_id=? AND source_version_id=?
        """,
        (normalized_job, normalized_source, normalized_version),
    ).fetchone()
    if row is None:
        raise DataCenterSettlementError("settlement_intent_missing", "资料高速公路结算任务登记失败")
    if str(row["sandbox_id"] or "") != normalized_sandbox or str(row["organization_id"] or "") != normalized_org:
        raise DataCenterSettlementError("settlement_scope_mismatch", "资料高速公路结算工作空间不一致")
    if str(row["payload_json"] or "") != frozen_payload:
        raise DataCenterSettlementError(
            "settlement_identity_conflict",
            "同一资料版本对应了不同的冻结内容，已拒绝改写既有结算任务",
        )
    return str(row["outbox_id"])


def _claim(db: Any, outbox_id: str) -> DataCenterSettlementClaim | None:
    token = f"claim_{uuid4().hex}"
    timestamp = _now()
    lease_expires_at = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()

    def _claim_in_transaction(conn: Any) -> DataCenterSettlementClaim | None:
        row = conn.execute(
            "SELECT * FROM data_center_ingest_outbox WHERE outbox_id=?",
            (str(outbox_id or "").strip(),),
        ).fetchone()
        if row is None:
            raise DataCenterSettlementError("settlement_intent_missing", "资料高速公路结算任务不存在")
        state = str(row["state"] or "")
        if state == "completed":
            return None
        if state == "processing":
            current_lease = str(row["lease_expires_at"] or "")
            if current_lease and current_lease > timestamp:
                raise DataCenterSettlementError(
                    "settlement_already_processing",
                    "资料高速公路正在结算，请稍后重试",
                )
            conn.execute(
                """
                UPDATE data_center_ingest_outbox
                   SET state='retry', claim_token='', claim_owner_id='',
                       claim_owner_host='', claim_owner_pid=NULL, lease_expires_at=NULL,
                       last_error_code='settlement_lease_expired',
                       last_error='上一次结算租约已过期，本次请求将安全续接',
                       updated_at=?
                 WHERE outbox_id=? AND state='processing'
                """,
                (timestamp, str(outbox_id or "").strip()),
            )
            state = "retry"
        if state not in {"pending", "retry"}:
            raise DataCenterSettlementError("settlement_state_invalid", "资料高速公路结算状态异常")
        cursor = conn.execute(
            """
            UPDATE data_center_ingest_outbox
               SET state='processing', claim_token=?, claim_owner_id=?,
                   claim_owner_host=?, claim_owner_pid=?, lease_expires_at=?,
                   attempt_count=attempt_count+1,
                   started_at=COALESCE(started_at, ?), updated_at=?,
                   last_error_code='', last_error=''
             WHERE outbox_id=? AND state IN ('pending','retry')
            """,
            (
                token,
                _PROCESS_INSTANCE_ID,
                _PROCESS_HOST,
                _PROCESS_PID,
                lease_expires_at,
                timestamp,
                timestamp,
                str(outbox_id or "").strip(),
            ),
        )
        if int(cursor.rowcount or 0) != 1:
            raise DataCenterSettlementError("settlement_claim_lost", "资料高速公路结算任务已被其他请求接管")
        payload = json.loads(str(row["payload_json"] or "{}"))
        if not isinstance(payload, dict):
            payload = {}
        return DataCenterSettlementClaim(
            outbox_id=str(row["outbox_id"]),
            claim_token=token,
            job_type=str(row["job_type"]),
            source_id=str(row["source_id"]),
            source_version_id=str(row["source_version_id"]),
            sandbox_id=str(row["sandbox_id"]),
            organization_id=str(row["organization_id"]),
            payload=payload,
        )

    return db.run_in_transaction(_claim_in_transaction)


def _mark_retry(db: Any, claim: DataCenterSettlementClaim, error: Exception) -> None:
    timestamp = _now()
    code = str(getattr(error, "code", "") or "settlement_processing_failed")

    def _write(conn: Any) -> None:
        conn.execute(
            """
            UPDATE data_center_ingest_outbox
               SET state='retry', claim_token='', claim_owner_id='',
                   claim_owner_host='', claim_owner_pid=NULL, lease_expires_at=NULL,
                   last_error_code=?, last_error=?, updated_at=?
             WHERE outbox_id=? AND state='processing' AND claim_token=?
            """,
            (code, str(error)[:1200], timestamp, claim.outbox_id, claim.claim_token),
        )

    db.run_in_transaction(_write)


def _mark_completed(db: Any, claim: DataCenterSettlementClaim, result: dict[str, Any]) -> None:
    timestamp = _now()
    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def _write(conn: Any) -> None:
        cursor = conn.execute(
            """
            UPDATE data_center_ingest_outbox
               SET state='completed', claim_token='', claim_owner_id='',
                   claim_owner_host='', claim_owner_pid=NULL, lease_expires_at=NULL, result_json=?,
                   completed_at=?, updated_at=?, last_error_code='', last_error=''
             WHERE outbox_id=? AND state='processing' AND claim_token=?
            """,
            (encoded, timestamp, timestamp, claim.outbox_id, claim.claim_token),
        )
        if int(cursor.rowcount or 0) != 1:
            raise DataCenterSettlementError("settlement_completion_fence_lost", "资料高速公路结算完成凭证已失效")

    db.run_in_transaction(_write)


def _validate_ingest_event(
    db: Any,
    *,
    event_id: str,
    source_type: str,
    source_id: str,
    sandbox_id: str,
    organization_id: str,
    expected_status: str,
    require_queryable_document: bool,
    expected_source_version: str = "",
    memory_scope: tuple[str, str] | None = None,
) -> dict[str, Any]:
    row = db.fetchone(
        """
        SELECT * FROM data_center_ingest_events
         WHERE id=? AND source_type=? AND source_id=? AND lifecycle_status='active'
         LIMIT 1
        """,
        (event_id, source_type, source_id),
    )
    if row is None:
        raise DataCenterSettlementError("settlement_ingest_receipt_missing", "资料高速公路没有找到对应入路回执")
    if str(row["status"] or "") != expected_status or str(row["error_message"] or ""):
        raise DataCenterSettlementError("settlement_ingest_not_ready", "资料高速公路入路尚未完成")
    if str(row["sandbox_id"] or "") != sandbox_id or str(row["organization_id"] or "") != organization_id:
        raise DataCenterSettlementError("settlement_ingest_scope_mismatch", "资料高速公路入路回执越过了工作空间边界")
    if expected_source_version and str(row["source_version"] or "") != expected_source_version:
        raise DataCenterSettlementError(
            "settlement_ingest_version_mismatch",
            "资料高速公路入路回执不是本次冻结版本",
        )
    document_id = str(row["document_id"] or "").strip()
    if require_queryable_document and not document_id and memory_scope is None:
        raise DataCenterSettlementError(
            "settlement_document_missing",
            "资料高速公路没有生成权威正文，不能报告发布成功",
        )
    if document_id:
        table_exists = db.fetchone(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='document_materialization_receipts'"
        )
        receipt = None
        if table_exists is not None:
            receipt = db.fetchone(
                """
                SELECT receipt_id
                  FROM document_materialization_receipts
                 WHERE document_id=? AND sandbox_id=? AND organization_id=? AND state='committed'
                 ORDER BY committed_at DESC
                 LIMIT 1
                """,
                (document_id, sandbox_id, organization_id),
            )
        if receipt is None:
            raise DataCenterSettlementError(
                "settlement_materialization_receipt_missing",
                "资料正文虽然生成，但没有取得可查询发布回执",
            )
        try:
            from app.services.active_queryable_authority import (
                require_active_queryable_document,
            )

            require_active_queryable_document(
                db,
                actor_scope={
                    # 统一可查询裁决必须知道“谁、在哪个工作空间、为哪个客户”读取；
                    # 不能只凭 document_id 猜权限。owner_user_id 和 client_id 均来自
                    # 已冻结后写入的服务器回执，不接受前台临时补值。
                    "actor_id": str(row["owner_user_id"] or ""),
                    "sandbox_id": sandbox_id,
                    "organization_id": organization_id,
                    "client_id": str(row["client_id"] or ""),
                },
                client_id=str(row["client_id"] or ""),
                document_id=document_id,
                require_semantic=False,
                require_files_published=True,
            )
        except Exception as error:
            raise DataCenterSettlementError(
                "settlement_document_not_queryable",
                f"资料正文尚未取得统一可查询资格：{error}",
            ) from error
    elif memory_scope is not None:
        scope_type, scope_id = memory_scope
        fact_source_id = f"{source_id}:{str(row['content_hash'] or '')[:12]}"
        fact = db.fetchone(
            """
            SELECT id
              FROM memory_facts
             WHERE scope_type=? AND scope_id=?
               AND source_type=? AND source_id=?
               AND sandbox_id=? AND organization_id=?
               AND lifecycle_status='active'
               AND COALESCE(valid_to, '')=''
               AND COALESCE(fact_value, '')!=''
             LIMIT 1
            """,
            (
                scope_type,
                scope_id,
                source_type,
                fact_source_id,
                sandbox_id,
                organization_id,
            ),
        )
        if fact is None:
            raise DataCenterSettlementError(
                "settlement_memory_projection_missing",
                "资料正文已经保存，但对应的高速公路记忆索引尚未完成",
            )
    return dict(row)


def _validate_weekly_review_result(
    db: Any,
    *,
    claim: DataCenterSettlementClaim,
    result: dict[str, Any],
) -> dict[str, Any]:
    if claim.job_type != WEEKLY_REVIEW_JOB or claim.source_id != str(claim.payload.get("reviewId") or ""):
        raise DataCenterSettlementError("settlement_payload_mismatch", "周复盘结算身份与冻结任务不一致")
    if not isinstance(result, dict):
        raise DataCenterSettlementError("settlement_result_missing", "周复盘没有返回资料入路结果")
    status = str(result.get("status") or "")
    event_id = str(result.get("ingestEventId") or "")
    if status != "ready" or not event_id or str(result.get("errorMessage") or ""):
        raise DataCenterSettlementError("settlement_result_not_ready", "周复盘尚未完整进入资料高速公路")
    _validate_ingest_event(
        db,
        event_id=event_id,
        source_type="weekly_review",
        source_id=claim.source_id,
        sandbox_id=claim.sandbox_id,
        organization_id=claim.organization_id,
        expected_status="ready",
        require_queryable_document=True,
        expected_source_version=claim.source_version_id,
        memory_scope=(
            "organization",
            claim.organization_id or f"sandbox:{claim.sandbox_id}",
        ),
    )

    review_row = db.fetchone(
        """
        SELECT COALESCE(sandbox_id, '') AS sandbox_id,
               COALESCE(organization_id, '') AS organization_id,
               COALESCE(summary, '') AS summary,
               COALESCE(work_progress, '') AS work_progress,
               COALESCE(work_blocker, '') AS work_blocker,
               COALESCE(work_direction, '') AS work_direction,
               COALESCE(next_week_focus, '') AS next_week_focus,
               COALESCE(support_needed, '') AS support_needed,
               COALESCE(work_free_note, '') AS work_free_note,
               COALESCE(personal_growth_note, '') AS personal_growth_note,
               COALESCE(personal_private_note, '') AS personal_private_note
          FROM weekly_reviews
         WHERE id=?
         LIMIT 1
        """,
        (claim.source_id,),
    )
    if review_row is None:
        raise DataCenterSettlementError("settlement_review_missing", "周复盘正文权威不存在")
    if (
        str(review_row["sandbox_id"] or "") != claim.sandbox_id
        or str(review_row["organization_id"] or "") != claim.organization_id
    ):
        raise DataCenterSettlementError("settlement_review_scope_mismatch", "周复盘正文权威超出冻结工作空间")
    version_row = db.fetchone(
        """
        SELECT id, source_snapshot_json
          FROM weekly_review_versions
         WHERE id=? AND review_id=? AND sandbox_id=? AND organization_id=?
           AND COALESCE(source_snapshot_json, '')!=''
         LIMIT 1
        """,
        (
            claim.source_version_id,
            claim.source_id,
            claim.sandbox_id,
            claim.organization_id,
        ),
    )
    if version_row is None:
        raise DataCenterSettlementError(
            "settlement_review_version_missing",
            "周复盘不可变版本权威不存在",
        )
    try:
        version_snapshot = json.loads(str(version_row["source_snapshot_json"] or "{}"))
    except json.JSONDecodeError as error:
        raise DataCenterSettlementError(
            "settlement_review_version_invalid",
            "周复盘不可变版本无法读取",
        ) from error
    if not isinstance(version_snapshot, dict):
        raise DataCenterSettlementError("settlement_review_version_invalid", "周复盘不可变版本格式错误")
    frozen_review = version_snapshot.get("review")
    frozen_entries = version_snapshot.get("taskEntries")
    if not isinstance(frozen_review, dict) or not isinstance(frozen_entries, list):
        raise DataCenterSettlementError("settlement_review_version_invalid", "周复盘不可变版本内容不完整")
    if not any(
        str(frozen_review.get(key) or "").strip()
        for key in ("summary", "workFreeNote")
    ):
        raise DataCenterSettlementError(
            "settlement_public_review_empty",
            "周复盘没有可进入组织资料高速公路的公开正文",
        )
    expects_private = bool(
        str(frozen_review.get("personalGrowthNote") or "").strip()
        or str(frozen_review.get("personalPrivateNote") or "").strip()
    )
    private_result = result.get("privateResult")
    if expects_private:
        if not isinstance(private_result, dict):
            raise DataCenterSettlementError(
                "settlement_private_receipt_missing",
                "个人复盘没有取得私有范围入路回执",
            )
        private_status = str(private_result.get("status") or "")
        private_event_id = str(private_result.get("ingestEventId") or "")
        if private_status != "private_stored" or not private_event_id:
            raise DataCenterSettlementError(
                "settlement_private_not_ready",
                "个人复盘尚未在私有范围完成入路",
            )
        _validate_ingest_event(
            db,
            event_id=private_event_id,
            source_type="weekly_review",
            source_id=f"{claim.source_id}:personal_private",
            sandbox_id=claim.sandbox_id,
            organization_id=claim.organization_id,
            expected_status="private_stored",
            require_queryable_document=False,
            expected_source_version=claim.source_version_id,
        )

    # 架构意图：结算必须核对“这一版冻结快照实际产生的回执”，不能再读取
    # weekly_review_task_entries 的当前态。否则版本 A/B 并发时，版本 B 会覆盖当前态，
    # 导致版本 A 被误判，甚至把 B 的任务关系冒充成 A 的历史事实。
    raw_entry_results = result.get("entryResults")
    if not isinstance(raw_entry_results, list):
        raw_entry_results = []
    result_event_by_source: dict[str, str] = {}
    for entry_result in raw_entry_results:
        if not isinstance(entry_result, dict):
            raise DataCenterSettlementError(
                "settlement_entry_receipt_invalid",
                "周复盘任务条目的入路回执格式错误",
            )
        result_event_id = str(entry_result.get("ingestEventId") or "")
        if not result_event_id:
            raise DataCenterSettlementError(
                "settlement_entry_receipt_missing",
                "周复盘任务条目没有取得入路回执",
            )
        event_identity = db.fetchone(
            "SELECT source_id FROM data_center_ingest_events WHERE id=? LIMIT 1",
            (result_event_id,),
        )
        result_source_id = str(event_identity["source_id"] or "") if event_identity is not None else ""
        if not result_source_id or result_source_id in result_event_by_source:
            raise DataCenterSettlementError(
                "settlement_entry_receipt_invalid",
                "周复盘任务条目的入路回执身份不唯一",
            )
        result_event_by_source[result_source_id] = result_event_id

    entry_event_ids: list[str] = []
    expected_entry_sources: set[str] = set()
    for frozen_entry in frozen_entries:
        if not isinstance(frozen_entry, dict):
            raise DataCenterSettlementError(
                "settlement_review_version_invalid",
                "周复盘不可变版本中的任务条目格式错误",
            )
        task_id = str(frozen_entry.get("taskId") or "")
        if not task_id:
            raise DataCenterSettlementError(
                "settlement_entry_task_missing",
                "周复盘不可变版本中的任务身份缺失",
            )
        task = db.fetchone(
            """
            SELECT COALESCE(sandbox_id, '') AS sandbox_id,
                   COALESCE(organization_id, '') AS organization_id,
                   COALESCE(scope_mode, 'COLLAB_SHARED') AS scope_mode
              FROM tasks
             WHERE id=?
             LIMIT 1
            """,
            (task_id,),
        )
        if task is None:
            raise DataCenterSettlementError(
                "settlement_entry_task_missing",
                f"周复盘任务 {task_id} 的权威记录不存在",
            )
        if str(task["scope_mode"] or "").upper() == "PERSONAL_ONLY":
            continue
        if (
            str(task["sandbox_id"] or "") != claim.sandbox_id
            or str(task["organization_id"] or "") != claim.organization_id
            or (
                "taskSandboxId" in frozen_entry
                and str(frozen_entry.get("taskSandboxId") or "") != claim.sandbox_id
            )
            or (
                "taskOrganizationId" in frozen_entry
                and str(frozen_entry.get("taskOrganizationId") or "") != claim.organization_id
            )
        ):
            raise DataCenterSettlementError(
                "settlement_entry_scope_mismatch",
                f"周复盘任务 {task_id} 超出冻结工作空间",
            )
        entry_id = str(frozen_entry.get("entryId") or "")
        if not entry_id:
            legacy_entry = db.fetchone(
                "SELECT id FROM weekly_review_task_entries WHERE review_id=? AND task_id=? LIMIT 1",
                (claim.source_id, task_id),
            )
            entry_id = str(legacy_entry["id"] or "") if legacy_entry is not None else ""
        if not entry_id:
            entry_id = f"{claim.source_id}:{task_id}"
        expected_entry_sources.add(entry_id)
        entry_event_id = result_event_by_source.get(entry_id, "")
        if not entry_event_id:
            raise DataCenterSettlementError(
                "settlement_entry_receipt_missing",
                f"周复盘任务条目 {entry_id} 没有进入资料高速公路",
            )
        entry_event = _validate_ingest_event(
            db,
            event_id=entry_event_id,
            source_type="weekly_review_entry",
            source_id=entry_id,
            sandbox_id=claim.sandbox_id,
            organization_id=claim.organization_id,
            expected_status="ready",
            require_queryable_document=True,
            expected_source_version=claim.source_version_id,
            memory_scope=("task", task_id),
        )
        entry_event_ids.append(str(entry_event["id"]))
    if set(result_event_by_source) != expected_entry_sources:
        raise DataCenterSettlementError(
            "settlement_entry_receipt_scope_mismatch",
            "周复盘任务条目回执与冻结版本不完全一致",
        )
    return {
        "reviewId": claim.source_id,
        "reviewVersionId": claim.source_version_id,
        "ingestEventId": event_id,
        "entryIngestEventIds": entry_event_ids,
        "status": "completed",
    }


def process_weekly_review_settlement(
    db: Any,
    *,
    outbox_id: str,
    ingest_callback: Callable[[], dict[str, Any] | None],
) -> dict[str, Any]:
    require_data_center_ingest_outbox_schema(db)
    claim = _claim(db, outbox_id)
    if claim is None:
        row = db.fetchone(
            "SELECT result_json FROM data_center_ingest_outbox WHERE outbox_id=? AND state='completed'",
            (outbox_id,),
        )
        result = json.loads(str(row["result_json"] or "{}")) if row is not None else {}
        return result if isinstance(result, dict) else {}
    try:
        raw_result = ingest_callback()
        validated = _validate_weekly_review_result(
            db,
            claim=claim,
            result=raw_result if isinstance(raw_result, dict) else {},
        )
        _mark_completed(db, claim, validated)
        return validated
    except Exception as error:
        _mark_retry(db, claim, error)
        raise
