"""[A] V2.3 阶段 1 P0 · Source Registry · 数据中心第 1 层 来源登记

服务: docs/V2.3_DATA_CENTER_MASTER_PLAN.md § 七 第 1 层 + 顾源源 5/22 22:30 钦定

定位:
  所有数据进入数据中心**先到 source_registry**登记,然后才能进入第 2-7 层.
  没有 source_registry record 的数据不允许写入 atomic_facts / fact_clusters 等.

蓝图 § 七 14 字段:
  source_id / source_type / source_channel / source_owner
  client_id / project_id / user_id / org_id
  source_time / capture_time
  visibility_scope / content_hash / version_id
  source_role / initial_confidence / raw_reference

A 视角扩字段(蓝图 § 末尾 A 补充):
  prev_version_id (版本链)
  status (preparing/active/revoked/superseded/purged)

维护警告:
  source_registry 只负责“来源是谁、版本如何连接、授权生命周期如何变化”，不能单独证明
  当前查看者有权使用，也不能单独证明下游文档/分块已经可查询。最终读取仍须经过
  active/queryable 与查看者范围回执。状态字典不得退回早期 archived/dismissed 说法。

跟 atomic_facts 关系:
  · atomic_facts.source_registry_id → source_registry.source_id (N:1)
  · 一条 source 可抽出多条 atomic_facts (1 docx → 30 facts)
  · 一条 source 也可不抽 (附件 / 仅引用)

维护导航见 ``docs/益语智库数据库高速公路-中文维护导航.md``；核心失败关闭合同见
``test_source_registry_fail_closed_gate.py``。修改字段或状态前必须同步检查文档谱系、
active/queryable 和来源生命周期测试，不能只验证来源登记本身。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Protocol

from app.services.lab_runtime_authority import authority_id


# ─── 类型 ──────────────────────────────────────────────


SourceType = Literal[
    # 顾源源蓝图 4 大主路径 + 系统
    "workbench_file",       # 路径 2: 工作台上传文件 / 智能文件导入
    "task_review",          # 路径 1: 任务 / 复盘 / 承诺 / 会议
    "internet_crawl",       # 路径 3: 爬虫 / 资讯情报
    "oral_claim",           # 路径 4: 用户口述 / 对话 / 手机 AI 聊天
    # 子源
    "user_correction",      # 工作台 / 战略陪伴 用户纠错(高置信)
    "user_verification",    # 战略陪伴 用户采纳 / 修正 / 忽略
    "ai_extracted",         # LLM 从其他源抽出的结构化(派生)
    "ai_inference",         # AI 主动研判 (战略陪伴思考研判)
    "system_log",           # broadcast / 自校验 / reaper (技术性)
    "external_intel",       # 外部情报 (公开舆情 / 政策)
    "method_card",          # 成长中心方法卡 (有限域置信)
    "plan_item",            # 组织计划工坊计划项
    "feishu_sync",          # 飞书同步资料 (有显式绑定)
]

SourceChannel = Literal[
    # workbench_file 子 channel
    "smart_file_import",
    "workbench_upload",
    "link_material_import",
    # task_review 子 channel
    "task_create",
    "weekly_review",
    "meeting_action_item",
    "decision_record",
    # internet_crawl 子 channel
    "intelligence_radar",
    "intelligence_brand_audit",
    "website_audit",
    # oral_claim 子 channel
    "workspace_chat",       # 工作台对话框
    "smart_import_narration",  # 智能导入讲述框
    "mobile_ai_chat",       # 手机 AI 朋友式聊天 (未启动)
    # user_correction 子 channel
    "narrative_clarification",  # 战略陪伴澄清面板
    "glossary_attribute_verify",  # 字典属性 verify
    "fact_edit_inline",         # 就地编辑 ✏️
    # ai_* 子 channel
    "document_llm_extractor",
    "narrative_generator",
    "ai_self_verify",       # L3 自校验
    "strategic_thought_generator",  # 战略思考研判
    # 兜底
    "unknown",
]

# 蓝图 § 三智能导入: 文件角色
SourceRole = Literal[
    "client_official",      # 客户合同/章程/正式方案 — 最高
    "client_internal",      # 客户内部讨论/草稿
    "partner_submission",   # 合作方提交方案
    "yiyu_advisory",        # 益语顾问产出 — 我方判断
    "external_reference",   # 外部对标
    "policy_industry",      # 行业政策
    "media_observation",    # 外部媒体观察 (L2)
    "ugc_signal",          # UGC 信号 (L3)
    "user_oral",           # 用户口述
    "ai_derived",          # AI 派生
    "system_internal",     # 系统内部
    "unknown",
]

VisibilityScope = Literal[
    "org",                  # 组织内全员可见
    "client",               # 该客户协作者可见
    "user",                 # 仅 owner 可见
    "public",               # 公开 (低敏感外部信号)
]

# 蓝图 § 四机制一: 来源置信度先验
CONFIDENCE_PRIOR_BY_SOURCE_TYPE: dict[str, float] = {
    "workbench_file": 0.90,       # 客户官方文件(细分按 role 调)
    "task_review": 0.85,
    "user_correction": 0.95,      # 用户纠错最高
    "user_verification": 1.00,    # 用户裁决权威
    "internet_crawl": 0.60,       # 中等(细分按 role L1/L2/L3 调)
    "oral_claim": 0.70,
    "ai_extracted": 0.50,         # 派生需要原 source 支撑
    "ai_inference": 0.40,         # 研判更需要佐证
    "system_log": 0.95,           # 技术真,业务弱
    "external_intel": 0.55,
    "method_card": 0.85,          # 高但限域
    "plan_item": 0.85,
    "feishu_sync": 0.80,
}

CONFIDENCE_PRIOR_BY_SOURCE_ROLE: dict[str, float] = {
    "client_official": 0.95,
    "client_internal": 0.80,
    "partner_submission": 0.75,
    "yiyu_advisory": 0.70,
    "external_reference": 0.55,
    "policy_industry": 0.90,
    "media_observation": 0.60,    # L2
    "ugc_signal": 0.30,           # L3
    "user_oral": 0.70,
    "ai_derived": 0.50,
    "system_internal": 0.95,
    "unknown": 0.50,
}


# ─── DB Protocol ───────────────────────────────────────


class _DbLike(Protocol):
    def execute(self, sql: str, params: tuple = ...) -> Any: ...
    def fetchone(self, sql: str, params: tuple = ...) -> Any: ...
    def fetchall(self, sql: str, params: tuple = ...) -> Any: ...
    def run_in_transaction(self, callback: Any, mode: str = "IMMEDIATE") -> Any: ...


# ─── Schema ──────────────────────────────────────────


def ensure_schema(db: _DbLike) -> None:
    """创建 source_registry 表 (idempotent)."""
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS source_registry (
            -- 主键
            source_id TEXT PRIMARY KEY,

            -- 谁说的(蓝图 § 一 核心问题 2)
            source_type TEXT NOT NULL,
            source_channel TEXT NOT NULL,
            source_owner TEXT,

            -- 属于谁(4 必填, IngestPipeline 强校验)
            client_id TEXT,
            project_id TEXT,
            user_id TEXT,
            org_id TEXT,
            sandbox_id TEXT NOT NULL DEFAULT '',
            cloud_instance_id TEXT NOT NULL DEFAULT '',

            -- 时间
            source_time TEXT,           -- 事件发生时间
            capture_time TEXT NOT NULL, -- 系统捕获时间

            -- 权限 + 追溯
            visibility_scope TEXT NOT NULL DEFAULT 'org',
            content_hash TEXT NOT NULL,  -- 去重 key
            version_id TEXT,             -- 版本号 (e.g. 'v1')
            prev_version_id TEXT,        -- 上一版 source_id (版本链)

            -- 角色 + 置信度
            source_role TEXT,
            initial_confidence REAL,

            -- 原文引用
            raw_reference TEXT,          -- file_path / chunk_id / msg_id / url 等

            -- 系统
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    # 老库兼容：列迁移必须幂等，且只按已有 client -> sandbox 归属回填；
    # 不能仅凭 organization_id 猜 sandbox（同组织可能连接多个云实例）。
    _ensure_column(db, "source_registry", "sandbox_id", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(db, "source_registry", "cloud_instance_id", "TEXT NOT NULL DEFAULT ''")
    try:
        db.execute(
            """
            UPDATE source_registry
               SET sandbox_id = COALESCE((
                       SELECT c.sandbox_id FROM clients c
                        WHERE c.id = source_registry.client_id
                   ), '')
             WHERE COALESCE(sandbox_id, '') = ''
               AND EXISTS (
                   SELECT 1 FROM clients c
                    WHERE c.id = source_registry.client_id
                      AND COALESCE(c.sandbox_id, '') != ''
               )
            """
        )
        db.execute(
            """
            UPDATE source_registry
               SET cloud_instance_id = COALESCE((
                       SELECT s.cloud_instance_id FROM sandboxes s
                        WHERE s.id = source_registry.sandbox_id
                   ), '')
             WHERE COALESCE(cloud_instance_id, '') = ''
               AND COALESCE(sandbox_id, '') != ''
            """
        )
        db.execute(
            """
            UPDATE source_registry
               SET org_id = COALESCE((
                       SELECT s.organization_id FROM sandboxes s
                        WHERE s.id = source_registry.sandbox_id
                   ), '')
             WHERE COALESCE(org_id, '') = ''
               AND COALESCE(sandbox_id, '') != ''
            """
        )
    except Exception:
        # 独立/早期迁移库可能尚无 clients 或 sandboxes；保持空 scope，后续绝不入云队列。
        pass
    # 关键索引
    for sql in [
        "CREATE INDEX IF NOT EXISTS idx_source_registry_client ON source_registry (client_id)",
        "CREATE INDEX IF NOT EXISTS idx_source_registry_project ON source_registry (project_id)",
        "CREATE INDEX IF NOT EXISTS idx_source_registry_type ON source_registry (source_type)",
        "CREATE INDEX IF NOT EXISTS idx_source_registry_channel ON source_registry (source_channel)",
        "CREATE INDEX IF NOT EXISTS idx_source_registry_hash ON source_registry (content_hash)",
        "CREATE INDEX IF NOT EXISTS idx_source_registry_capture_time ON source_registry (capture_time DESC)",
        "CREATE INDEX IF NOT EXISTS idx_source_registry_prev ON source_registry (prev_version_id)",
        "CREATE INDEX IF NOT EXISTS idx_source_registry_cloud_scope ON source_registry "
        "(sandbox_id, cloud_instance_id, org_id, status)",
    ]:
        db.execute(sql)


def _row_value(row: Any, key: str, index: int) -> Any:
    if isinstance(row, (dict, sqlite3.Row)):
        return row[key]
    return row[index]


def _ensure_column(db: _DbLike, table: str, column: str, ddl: str) -> None:
    try:
        rows = db.fetchall(f"PRAGMA table_info({table})")
    except Exception:
        return
    try:
        names = {str(_row_value(row, "name", 1)) for row in rows}
    except (KeyError, IndexError, TypeError):
        return
    if column not in names:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _has_column(db: _DbLike, table: str, column: str) -> bool:
    try:
        rows = db.fetchall(f"PRAGMA table_info({table})")
    except Exception:
        return False
    try:
        return column in {str(_row_value(row, "name", 1)) for row in rows}
    except (KeyError, IndexError, TypeError):
        return False


def _resolve_source_cloud_scope(
    db: _DbLike,
    *,
    client_id: str | None,
    org_id: str | None,
    sandbox_id: str | None,
    cloud_instance_id: str | None,
) -> tuple[str, str, str]:
    """Resolve one immutable source owner without guessing from organization alone."""
    requested_org = str(org_id or "").strip()
    requested_sandbox = str(sandbox_id or "").strip()
    requested_cloud = str(cloud_instance_id or "").strip()
    derived_sandbox = ""
    derived_cloud = ""
    derived_org = ""

    if client_id:
        try:
            row = db.fetchone(
                """
                SELECT c.sandbox_id, s.cloud_instance_id, s.organization_id
                  FROM clients c
             LEFT JOIN sandboxes s ON s.id = c.sandbox_id
                 WHERE c.id = ?
                """,
                (client_id,),
            )
        except Exception:
            row = None
        if row:
            derived_sandbox = str(_row_value(row, "sandbox_id", 0) or "").strip()
            derived_cloud = str(_row_value(row, "cloud_instance_id", 1) or "").strip()
            derived_org = str(_row_value(row, "organization_id", 2) or "").strip()

    resolved_sandbox = requested_sandbox or derived_sandbox
    if requested_sandbox and derived_sandbox and requested_sandbox != derived_sandbox:
        raise ValueError("source sandbox_id does not match client ownership")

    if resolved_sandbox and (not derived_sandbox or resolved_sandbox != derived_sandbox):
        try:
            row = db.fetchone(
                "SELECT id, cloud_instance_id, organization_id FROM sandboxes WHERE id = ?",
                (resolved_sandbox,),
            )
        except Exception:
            row = None
        if row:
            derived_cloud = str(_row_value(row, "cloud_instance_id", 1) or "").strip()
            derived_org = str(_row_value(row, "organization_id", 2) or "").strip()

    if requested_cloud and derived_cloud and requested_cloud != derived_cloud:
        raise ValueError("source cloud_instance_id does not match sandbox ownership")
    if requested_org and derived_org and requested_org != derived_org:
        raise ValueError("source org_id does not match sandbox ownership")

    return (
        resolved_sandbox,
        requested_cloud or derived_cloud,
        requested_org or derived_org,
    )


# ─── Utility ────────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _compute_content_hash(content: str) -> str:
    """SHA-256 前 16 字符作 content_hash (去重 key)."""
    if not content:
        content = ""
    return hashlib.sha256(content.encode("utf-8", errors="ignore")).hexdigest()[:16]


def initial_confidence_for(source_type: str, source_role: str | None) -> float:
    """蓝图 § 四 机制一: 按 source_type + source_role 算初始置信度."""
    type_prior = CONFIDENCE_PRIOR_BY_SOURCE_TYPE.get(source_type, 0.50)
    if source_role:
        role_prior = CONFIDENCE_PRIOR_BY_SOURCE_ROLE.get(source_role, 0.50)
        # 加权平均 (role 影响 60%)
        return round(0.4 * type_prior + 0.6 * role_prior, 2)
    return type_prior


# ─── Main API ────────────────────────────────────────


def register_source(
    db: _DbLike,
    *,
    source_type: str,
    source_channel: str,
    source_owner: str | None = None,
    client_id: str | None = None,
    project_id: str | None = None,
    user_id: str | None = None,
    org_id: str | None = None,
    sandbox_id: str | None = None,
    cloud_instance_id: str | None = None,
    source_time: str | None = None,
    visibility_scope: str = "org",
    content: str = "",
    source_role: str | None = None,
    raw_reference: str | None = None,
    prev_version_id: str | None = None,
    version_id: str = "v1",
    initial_status: str = "active",
    # 遗留参数名：当前实现只保证四种业务归属至少一项存在，并不等于组织/沙箱合同完整。
    # 调用方必须在进入这里之前验证具体业务所要求的客户、组织、用户和项目组合；未来
    # 冻结范围合同后应改成显式 scope receipt，不能继续把 strict_4_required 当作强授权门。
    strict_4_required: bool = True,
) -> str:
    """登记一条 source 到 source_registry. 返回 source_id.

    蓝图 § 八 步骤 1: 进入前先分型.

    Args:
        source_type: 蓝图 4 大主路径 + 子源 (SourceType enum)
        source_channel: 具体来源通道 (SourceChannel enum)
        source_owner: actor_id (谁产生, 可空但建议有)
        client_id / project_id / user_id / org_id: 遗留四类业务归属字段
        content: 用于 content_hash 计算 (去重)
        source_role: 蓝图 § 三 智能导入文件角色 (SourceRole enum)
        strict_4_required: 遗留名称；True 时当前只要求四项至少一项非空。它不是权限证明，
                           也不能替代调用方的组织/沙箱/查看者范围校验。

    Raises:
        ValueError: strict_4_required 且四类归属全部为空时
    """
    # 最低可追溯门，不是完整范围权威门。
    if strict_4_required:
        filled = [x for x in (client_id, project_id, user_id, org_id) if x]
        if not filled:
            raise ValueError(
                "V2.3 P2 强校验: client_id / project_id / user_id / org_id "
                "至少必须填一个 (建议 client_id 必填)"
            )

    normalized_initial_status = str(initial_status or "").strip().lower()
    if normalized_initial_status not in {"active", "preparing"}:
        raise ValueError("source initial_status must be active or preparing")

    now = _now_iso()
    content_hash = _compute_content_hash(content)
    initial_conf = initial_confidence_for(source_type, source_role)
    source_id = authority_id("src", random_length=24)
    resolved_sandbox_id, resolved_cloud_instance_id, resolved_org_id = _resolve_source_cloud_scope(
        db,
        client_id=client_id,
        org_id=org_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    if raw_reference and not str(prev_version_id or "").strip():
        order_by = (
            "lifecycle_version DESC, capture_time ASC, source_id ASC"
            if _has_column(db, "source_registry", "lifecycle_version")
            else "capture_time ASC, source_id ASC"
        )
        existing = db.fetchone(
            f"""
            SELECT source_id
              FROM source_registry
             WHERE status = ?
               AND source_type = ?
               AND source_channel = ?
               AND COALESCE(client_id, '') = COALESCE(?, '')
               AND COALESCE(project_id, '') = COALESCE(?, '')
               AND COALESCE(user_id, '') = COALESCE(?, '')
               AND COALESCE(org_id, '') = COALESCE(?, '')
               AND COALESCE(sandbox_id, '') = COALESCE(?, '')
               AND COALESCE(cloud_instance_id, '') = COALESCE(?, '')
               AND COALESCE(raw_reference, '') = COALESCE(?, '')
               AND content_hash = ?
               AND COALESCE(version_id, '') = COALESCE(?, '')
               AND COALESCE(prev_version_id, '') = ''
             ORDER BY {order_by}
             LIMIT 1
            """,
            (
                normalized_initial_status,
                source_type,
                source_channel,
                client_id,
                project_id,
                user_id,
                resolved_org_id,
                resolved_sandbox_id,
                resolved_cloud_instance_id,
                raw_reference,
                content_hash,
                version_id,
            ),
        )
        if existing is not None:
            return str(existing["source_id"] if hasattr(existing, "keys") else existing[0])

    db.execute(
        """
        INSERT INTO source_registry (
            source_id, source_type, source_channel, source_owner,
            client_id, project_id, user_id, org_id, sandbox_id, cloud_instance_id,
            source_time, capture_time,
            visibility_scope, content_hash, version_id, prev_version_id,
            source_role, initial_confidence, raw_reference,
            status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source_id, source_type, source_channel, source_owner,
            client_id, project_id, user_id, resolved_org_id,
            resolved_sandbox_id, resolved_cloud_instance_id,
            source_time, now,
            visibility_scope, content_hash, version_id, prev_version_id,
            source_role, initial_conf, raw_reference, normalized_initial_status,
            now, now,
        ),
    )

    # ★ V2.3 PUSH 自动化 · register_source 末尾自动入队 team_sync_state
    # 让 ingest 完成的新文档/事实立即进入推送队列, 后台 team-sync-worker daemon 自动消化.
    # 对具备完整远端范围的来源，权威来源与同步 outbox 是同一原子合同：
    # 任一写入失败都必须向外抛错，由最外层事务整体回滚。不能吞错后返回一张
    # 实际上没有远端生命周期保障的“成功回执”。
    # 隔离: visibility_scope=private/personal/self 不推 (个人独享不入云)
    if (
        normalized_initial_status == "active"
        and resolved_org_id
        and resolved_sandbox_id
        and resolved_cloud_instance_id
        and visibility_scope not in {"private", "personal", "self"}
    ):
        db.execute(
            """
            INSERT OR IGNORE INTO team_sync_state(
                source_id, client_id, organization_id, sandbox_id, cloud_instance_id, content_hash,
                status, attempts, last_error, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, 'pending', 0, '', ?, ?)
            """,
            (
                source_id,
                client_id or "",
                resolved_org_id,
                resolved_sandbox_id,
                resolved_cloud_instance_id,
                content_hash,
                now,
                now,
            ),
        )

    return source_id


def enqueue_active_source_sync_in_transaction(conn: Any, *, source_id: str) -> bool:
    """Create the remote sync intent only after a staged source becomes active."""

    row = conn.execute(
        """
        SELECT source_id, client_id, org_id, sandbox_id, cloud_instance_id,
               content_hash, visibility_scope, lifecycle_version
          FROM source_registry
         WHERE source_id=? AND status='active'
        """,
        (str(source_id or "").strip(),),
    ).fetchone()
    if row is None:
        raise RuntimeError("active_source_sync_receipt_missing")
    if (
        not str(row["org_id"] or "").strip()
        or not str(row["sandbox_id"] or "").strip()
        or not str(row["cloud_instance_id"] or "").strip()
        or str(row["visibility_scope"] or "").strip() in {"private", "personal", "self"}
    ):
        return False
    conn.execute(
        """
        INSERT INTO team_sync_state(
            source_id, client_id, organization_id, sandbox_id, cloud_instance_id,
            content_hash, status, attempts, last_error,
            enqueued_lifecycle_version, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, 'pending', 0, '', ?, ?, ?)
        ON CONFLICT(source_id) DO UPDATE SET
            client_id=excluded.client_id,
            organization_id=excluded.organization_id,
            sandbox_id=excluded.sandbox_id,
            cloud_instance_id=excluded.cloud_instance_id,
            content_hash=excluded.content_hash,
            status='pending', attempts=0, last_error='', synced_at=NULL,
            enqueued_lifecycle_version=excluded.enqueued_lifecycle_version,
            updated_at=excluded.updated_at
        """,
        (
            str(row["source_id"] or ""),
            str(row["client_id"] or ""),
            str(row["org_id"] or ""),
            str(row["sandbox_id"] or ""),
            str(row["cloud_instance_id"] or ""),
            str(row["content_hash"] or ""),
            int(row["lifecycle_version"] or 1),
            _now_iso(),
            _now_iso(),
        ),
    )
    return True


def activate_preparing_source_in_transaction(
    conn: Any,
    *,
    source_id: str,
    client_id: str,
    expected_content_hash: str,
) -> int:
    """Atomically promote exactly one prepared import source to active.

    The lifecycle generation advances at the same boundary that opens the
    document projections.  A missing or already-mutated row is a hard conflict;
    callers must never repair it by guessing which source should win.
    """

    normalized_source_id = str(source_id or "").strip()
    normalized_client_id = str(client_id or "").strip()
    normalized_hash = str(expected_content_hash or "").strip()
    if not normalized_source_id or not normalized_client_id or not normalized_hash:
        raise RuntimeError("prepared_source_activation_receipt_missing")
    changed = conn.execute(
        """
        UPDATE source_registry
           SET status='active', lifecycle_version=lifecycle_version+1, updated_at=?
         WHERE source_id=? AND client_id=? AND status='preparing' AND content_hash=?
        """,
        (_now_iso(), normalized_source_id, normalized_client_id, normalized_hash),
    ).rowcount
    if changed != 1:
        raise RuntimeError("prepared_source_activation_conflict")
    row = conn.execute(
        """
        SELECT lifecycle_version
          FROM source_registry
         WHERE source_id=? AND client_id=? AND status='active' AND content_hash=?
        """,
        (normalized_source_id, normalized_client_id, normalized_hash),
    ).fetchone()
    if row is None or int(row["lifecycle_version"] or 0) <= 0:
        raise RuntimeError("prepared_source_activation_not_committed")
    return int(row["lifecycle_version"])


def find_by_content_hash(
    db: _DbLike, content_hash: str, client_id: str | None = None
) -> dict[str, Any] | None:
    """查重 — 同 content_hash 已存在 source 返回 row, 否则 None.

    用于 IngestPipeline 写入前去重判断.
    """
    if client_id:
        row = db.fetchone(
            "SELECT * FROM source_registry WHERE content_hash = ? AND client_id = ? "
            "AND status = 'active' LIMIT 1",
            (content_hash, client_id),
        )
    else:
        row = db.fetchone(
            "SELECT * FROM source_registry WHERE content_hash = ? AND status = 'active' LIMIT 1",
            (content_hash,),
        )
    if not row:
        return None
    return dict(row) if hasattr(row, "keys") else dict(zip([d[0] for d in row.description], row))


def list_sources_for_client(
    db: _DbLike, client_id: str, source_type: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    """拉某客户的 source 列表 (用于排查 / 故事网构建)."""
    if source_type:
        rows = db.fetchall(
            """SELECT * FROM source_registry
               WHERE client_id = ? AND source_type = ? AND status = 'active'
               ORDER BY capture_time DESC LIMIT ?""",
            (client_id, source_type, limit),
        )
    else:
        rows = db.fetchall(
            """SELECT * FROM source_registry
               WHERE client_id = ? AND status = 'active'
               ORDER BY capture_time DESC LIMIT ?""",
            (client_id, limit),
        )
    return [dict(r) for r in rows]


def ensure_source_versioning_schema(db: _DbLike) -> None:
    """Prepare version/sync columns before a business transaction begins."""
    from .team_sync_executor import (
        ensure_team_sync_schema,
    )

    columns = {
        str(row["name"] if hasattr(row, "keys") else row[1])
        for row in db.fetchall("PRAGMA table_info(source_registry)")
    }
    if "lifecycle_version" not in columns:
        db.execute(
            "ALTER TABLE source_registry ADD COLUMN "
            "lifecycle_version INTEGER NOT NULL DEFAULT 1"
        )
    ensure_team_sync_schema(db)
    require_source_versioning_schema(db)


def require_source_versioning_schema(db: _DbLike) -> None:
    """Read-only gate for the version/lifecycle authority used at runtime."""

    from .runtime_schema_contracts import (
        SOURCE_VERSIONING_SCHEMA,
        TEAM_SYNC_SCHEMA,
        require_runtime_schema_contract,
    )

    require_runtime_schema_contract(db, SOURCE_VERSIONING_SCHEMA)
    require_runtime_schema_contract(db, TEAM_SYNC_SCHEMA)


def supersede_version_in_transaction(
    conn: Any,
    source_id: str,
    new_source_id: str,
) -> None:
    """Atomically switch one active source lineage to its prepared successor.

    This function is deliberately DDL-free and transaction-runner-free.  The
    caller owns the surrounding final activation transaction, so a later
    receipt failure restores both the predecessor and successor automatically.
    """
    from .team_sync_executor import stage_source_lifecycle_sync_in_transaction

    now = _now_iso()
    changed = conn.execute(
        """
        UPDATE source_registry
           SET status='superseded', lifecycle_version=lifecycle_version+1,
               updated_at=?
         WHERE source_id=? AND status='active'
        """,
        (now, source_id),
    ).rowcount
    linked = conn.execute(
        """
        UPDATE source_registry SET prev_version_id=?, updated_at=?
         WHERE source_id=? AND status='active'
        """,
        (source_id, now, new_source_id),
    ).rowcount
    if changed != 1 or linked != 1:
        raise RuntimeError("source version chain changed concurrently")
    stage_source_lifecycle_sync_in_transaction(
        conn,
        source_ids=[source_id, new_source_id],
    )


def supersede_version(db: _DbLike, source_id: str, new_source_id: str) -> None:
    """版本链: 把旧 source 标 superseded, 新 source 的 prev_version_id 指向旧."""
    require_source_versioning_schema(db)

    runner = getattr(db, "run_in_transaction", None)
    if callable(runner):
        runner(
            lambda conn: supersede_version_in_transaction(
                conn,
                source_id,
                new_source_id,
            ),
            mode="IMMEDIATE",
        )
        return
    conn = getattr(db, "conn", None)
    if conn is None:
        raise RuntimeError("source version mutation requires a transaction runner")
    with conn:
        supersede_version_in_transaction(conn, source_id, new_source_id)


def get_source(db: _DbLike, source_id: str) -> dict[str, Any] | None:
    row = db.fetchone(
        "SELECT * FROM source_registry WHERE source_id = ?",
        (source_id,),
    )
    if not row:
        return None
    return dict(row) if hasattr(row, "keys") else None


class SourceRegistryPolicyError(ValueError):
    """A persisted projection no longer has an authoritative active source."""


def require_active_source_receipt(
    db: _DbLike,
    *,
    source_id: str,
    source_channel: str | None = None,
    client_id: str | None = None,
    raw_reference: str | None = None,
    user_id: str | None = None,
    org_id: str | None = None,
    sandbox_id: str | None = None,
    cloud_instance_id: str | None = None,
) -> dict[str, Any]:
    """Return an active receipt only when every supplied lineage field matches.

    ``None`` means "the caller does not constrain this field" while an empty
    string is an explicit tenant value.  Keeping this policy in the source
    registry prevents readers and promotion paths from inventing subtly
    different definitions of an active source.
    """

    normalized_source_id = str(source_id or "").strip()
    if not normalized_source_id:
        raise SourceRegistryPolicyError("source receipt id is required")
    try:
        row = db.fetchone(
            """
            SELECT source_id, source_channel, client_id, user_id, org_id,
                   sandbox_id, cloud_instance_id, raw_reference, status
              FROM source_registry
             WHERE source_id = ?
             LIMIT 1
            """,
            (normalized_source_id,),
        )
    except Exception as exc:
        raise SourceRegistryPolicyError("source registry is unavailable") from exc
    if row is None:
        raise SourceRegistryPolicyError("source receipt is missing")
    if str(row["status"] or "").strip() != "active":
        raise SourceRegistryPolicyError("source receipt is revoked or inactive")

    expected = {
        "source_channel": source_channel,
        "client_id": client_id,
        "raw_reference": raw_reference,
        "user_id": user_id,
        "org_id": org_id,
        "sandbox_id": sandbox_id,
        "cloud_instance_id": cloud_instance_id,
    }
    for field, value in expected.items():
        if value is None:
            continue
        if str(row[field] or "").strip() != str(value or "").strip():
            raise SourceRegistryPolicyError(
                f"source receipt has mismatched {field}"
            )
    return dict(row) if hasattr(row, "keys") else {"source_id": normalized_source_id}


def business_projection_source_is_readable(
    db: _DbLike,
    *,
    client_id: str,
    projection_source_type: str,
    projection_source_id: str,
    projection_metadata: Mapping[str, Any] | str | None = None,
) -> bool:
    """Keep legacy projections readable, but fail closed for governed projections.

    Historical business rows predate ``source_registry`` and use many source
    conventions.  They remain compatible.  Governed projections must retain
    an active receipt bound to the same client.  Document-ingest projections
    store the exact source-registry id; atomic-fact projections first resolve
    the fact's immutable source lineage; chat projections resolve the message
    id to the matching workspace-chat receipt.
    """

    normalized_type = str(projection_source_type or "").strip()
    normalized_source_id = str(projection_source_id or "").strip()
    normalized_client_id = str(client_id or "").strip()
    if normalized_type not in {
        "attachment",
        "chat_message",
        "document_ingest",
        "atomic_fact",
    }:
        return True
    if not normalized_source_id or not normalized_client_id:
        return False
    try:
        if normalized_type == "attachment":
            if isinstance(projection_metadata, Mapping):
                metadata = dict(projection_metadata)
            elif isinstance(projection_metadata, str) and projection_metadata.strip():
                loaded_metadata = json.loads(projection_metadata)
                if not isinstance(loaded_metadata, dict):
                    return False
                metadata = loaded_metadata
            else:
                metadata = {}

            attachment_rows = db.fetchall(
                """
                SELECT client_id, document_id
                  FROM task_attachments
                 WHERE id=? AND client_id=?
                UNION ALL
                SELECT client_id, document_id
                  FROM task_attachments_cloud
                 WHERE id=? AND client_id=?
                """,
                (
                    normalized_source_id,
                    normalized_client_id,
                    normalized_source_id,
                    normalized_client_id,
                ),
            )
            document_ids = {
                str(row["document_id"] or "").strip()
                for row in attachment_rows
                if str(row["document_id"] or "").strip()
            }
            if not attachment_rows or len(document_ids) != 1:
                return False
            document_id = next(iter(document_ids))

            metadata_client_id = str(
                metadata.get("clientId") or metadata.get("client_id") or ""
            ).strip()
            if metadata_client_id and metadata_client_id != normalized_client_id:
                return False
            metadata_document_id = str(
                metadata.get("documentId") or metadata.get("document_id") or ""
            ).strip()
            if metadata_document_id and metadata_document_id != document_id:
                return False

            client = db.fetchone(
                """
                SELECT COALESCE(c.sandbox_id, '') AS sandbox_id,
                       COALESCE(s.organization_id, '') AS organization_id
                  FROM clients c
                  JOIN sandboxes s ON s.id=c.sandbox_id AND s.status='active'
                 WHERE c.id=?
                 LIMIT 1
                """,
                (normalized_client_id,),
            )
            if client is None or not str(client["sandbox_id"] or "").strip():
                return False

            from app.services.active_queryable_authority import (
                require_active_queryable_document,
            )

            require_active_queryable_document(
                db,
                actor_scope={
                    "actor_id": "server:business-projection-read",
                    "organization_id": str(client["organization_id"] or "").strip(),
                    "sandbox_id": str(client["sandbox_id"] or "").strip(),
                    "client_id": normalized_client_id,
                },
                client_id=normalized_client_id,
                document_id=document_id,
            )
            return True
        if normalized_type == "document_ingest":
            source = db.fetchone(
                """
                SELECT sr.raw_reference, sr.org_id, sr.sandbox_id,
                       sr.user_id, sr.source_owner, vd.document_id
                  FROM source_registry sr
                  JOIN v2_documents vd
                    ON vd.id=sr.raw_reference AND vd.client_id=sr.client_id
                 WHERE sr.source_id=? AND sr.client_id=? AND sr.status='active'
                 LIMIT 1
                """,
                (normalized_source_id, normalized_client_id),
            )
            if source is None or not str(source["document_id"] or "").strip():
                return False
            # Event-line and other document-derived projections must use the
            # same full receipt as chat/search.  A restored source alone is not
            # enough to revive content whose parse, chunks, version or import
            # commit is incomplete.
            from app.services.active_queryable_authority import (
                require_active_queryable_document,
            )

            require_active_queryable_document(
                db,
                actor_scope={
                    "actor_id": str(
                        source["user_id"] or source["source_owner"] or ""
                    ),
                    "organization_id": str(source["org_id"] or ""),
                    "sandbox_id": str(source["sandbox_id"] or ""),
                    "client_id": normalized_client_id,
                },
                client_id=normalized_client_id,
                document_id=str(source["document_id"] or ""),
            )
            return True
        if normalized_type == "atomic_fact":
            fact_columns = {
                str(item["name"] or "").strip()
                for item in db.fetchall("PRAGMA table_info(atomic_facts)")
            }
            if "source_registry_id" not in fact_columns:
                return False
            fact = db.fetchone(
                """
                SELECT status, source_registry_id
                  FROM atomic_facts
                 WHERE id = ? AND client_id = ?
                 LIMIT 1
                """,
                (normalized_source_id, normalized_client_id),
            )
            if (
                fact is None
                or str(fact["status"] or "").strip() != "active"
                or not str(fact["source_registry_id"] or "").strip()
            ):
                return False
            require_active_source_receipt(
                db,
                source_id=str(fact["source_registry_id"] or "").strip(),
                client_id=normalized_client_id,
            )
            # Document-derived facts must never bypass the document's content
            # eligibility gate merely because their source receipt was restored.
            document_projection = db.fetchone(
                """
                SELECT COALESCE(d.content_search_eligible, 0) AS document_eligible,
                       COALESCE(vd.content_search_eligible, 0) AS v2_eligible,
                       d.lifecycle_status AS document_status,
                       COALESCE(d.is_searchable, 0) AS document_searchable,
                       vd.lifecycle_status AS v2_status,
                       COALESCE(vd.is_searchable, 0) AS v2_searchable
                  FROM source_registry sr
                  JOIN v2_documents vd
                    ON vd.id=sr.raw_reference AND vd.client_id=sr.client_id
                  JOIN documents d
                    ON d.id=vd.document_id AND d.client_id=vd.client_id
                 WHERE sr.source_id=? AND sr.client_id=?
                 LIMIT 1
                """,
                (str(fact["source_registry_id"] or "").strip(), normalized_client_id),
            )
            if document_projection is not None and (
                int(document_projection["document_eligible"] or 0) != 1
                or int(document_projection["v2_eligible"] or 0) != 1
                or str(document_projection["document_status"] or "") != "active"
                or int(document_projection["document_searchable"] or 0) != 1
                or str(document_projection["v2_status"] or "") != "active"
                or int(document_projection["v2_searchable"] or 0) != 1
            ):
                return False
            return True
        client = db.fetchone(
            """
            SELECT COALESCE(c.sandbox_id, '') AS sandbox_id,
                   COALESCE(s.organization_id, '') AS organization_id,
                   COALESCE(s.cloud_instance_id, '') AS cloud_instance_id
              FROM clients c
              LEFT JOIN sandboxes s ON s.id = c.sandbox_id
             WHERE c.id = ?
            """,
            (normalized_client_id,),
        )
        if client is None or not str(client["sandbox_id"] or "").strip():
            return False
        source = db.fetchone(
            """
            SELECT source_id
              FROM source_registry
             WHERE client_id = ?
               AND source_channel = 'workspace_chat'
               AND raw_reference = ?
             ORDER BY capture_time DESC
             LIMIT 1
            """,
            (
                normalized_client_id,
                normalized_source_id,
            ),
        )
        if source is None:
            return False
        require_active_source_receipt(
            db,
            source_id=str(source["source_id"] or "").strip(),
            source_channel="workspace_chat",
            client_id=normalized_client_id,
            raw_reference=normalized_source_id,
            org_id=str(client["organization_id"] or "").strip(),
            sandbox_id=str(client["sandbox_id"] or "").strip(),
            cloud_instance_id=str(client["cloud_instance_id"] or "").strip(),
        )
    except Exception:
        # This is a read authorization boundary.  A missing legacy table,
        # malformed row or unavailable registry cannot make a chat projection
        # trustworthy; ungoverned legacy rows already returned above.
        return False
    return True


def knowledge_projection_source_is_readable(
    db: _DbLike,
    *,
    client_id: str,
    knowledge_document_id: str,
) -> bool:
    """Authorize a materialized knowledge projection before any AI read.

    Master index, surrogate and raw chunks are rebuildable accelerators.  They
    never outrank the physical document, parsed document and exact source
    receipt.  Public AI reads therefore use the same full active/queryable
    receipt as chat and page context, including the persisted workspace-file
    publication receipt for managed imports.
    """

    normalized_client_id = str(client_id or "").strip()
    normalized_knowledge_id = str(knowledge_document_id or "").strip()
    if not normalized_client_id or not normalized_knowledge_id:
        return False
    try:
        row = db.fetchone(
            """
            SELECT kd.id, kd.document_id, kd.lifecycle_status AS knowledge_status,
                   kd.vector_status,
                   d.lifecycle_status AS document_status,
                   COALESCE(d.is_searchable, 0) AS document_searchable,
                   COALESCE(d.content_search_eligible, 0) AS document_eligible,
                   vd.id AS v2_document_id,
                   vd.lifecycle_status AS v2_status,
                   COALESCE(vd.is_searchable, 0) AS v2_searchable,
                   COALESCE(vd.content_search_eligible, 0) AS v2_eligible,
                   vd.parse_status
              FROM knowledge_documents kd
              JOIN documents d
                ON d.id = kd.document_id AND d.client_id = kd.client_id
              JOIN v2_documents vd
                ON vd.document_id = d.id AND vd.client_id = d.client_id
             WHERE kd.id = ? AND kd.client_id = ?
             LIMIT 1
            """,
            (normalized_knowledge_id, normalized_client_id),
        )
        if row is None:
            return False
        if (
            str(row["knowledge_status"] or "").strip() != "current"
            or str(row["vector_status"] or "").strip() != "chunk_indexed"
            or str(row["document_status"] or "").strip() != "active"
            or int(row["document_searchable"] or 0) != 1
            or int(row["document_eligible"] or 0) != 1
            or str(row["v2_status"] or "").strip() != "active"
            or int(row["v2_searchable"] or 0) != 1
            or int(row["v2_eligible"] or 0) != 1
            or str(row["parse_status"] or "").strip() not in {"ready", "partial_ready"}
        ):
            return False
        attempt_table = db.fetchone(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='import_activation_attempts'"
        )
        if attempt_table is not None:
            latest_attempt = db.fetchone(
                """
                SELECT state, v2_document_id, knowledge_document_id
                  FROM import_activation_attempts
                 WHERE client_id=? AND document_id=?
                 ORDER BY generation DESC, created_at DESC
                 LIMIT 1
                """,
                (normalized_client_id, str(row["document_id"] or "").strip()),
            )
            if latest_attempt is not None and (
                str(latest_attempt["state"] or "") != "committed"
                or str(latest_attempt["v2_document_id"] or "")
                != str(row["v2_document_id"] or "")
                or str(latest_attempt["knowledge_document_id"] or "")
                != normalized_knowledge_id
            ):
                return False
        sources = db.fetchall(
            """
            SELECT sr.source_id, sr.status
              FROM source_registry sr
             WHERE sr.client_id = ?
               AND sr.raw_reference = ?
            """,
            (normalized_client_id, str(row["v2_document_id"] or "").strip()),
        )
        if not sources or any(
            str(source["status"] or "").strip() != "active" for source in sources
        ):
            return False
        for source in sources:
            require_active_source_receipt(
                db,
                source_id=str(source["source_id"] or "").strip(),
                client_id=normalized_client_id,
            )

        client_scope = db.fetchone(
            """
            SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
              FROM clients c
              JOIN sandboxes s ON s.id=c.sandbox_id
             WHERE c.id=? AND s.status='active'
             LIMIT 1
            """,
            (normalized_client_id,),
        )
        if client_scope is None or not str(client_scope["sandbox_id"] or "").strip():
            return False

        from app.services.active_queryable_authority import (
            require_active_queryable_document,
        )

        receipt = require_active_queryable_document(
            db,
            actor_scope={
                "actor_id": "server:knowledge-projection-read",
                "organization_id": str(client_scope["organization_id"] or "").strip(),
                "sandbox_id": str(client_scope["sandbox_id"] or "").strip(),
                "client_id": normalized_client_id,
            },
            client_id=normalized_client_id,
            document_id=str(row["document_id"] or "").strip(),
            require_files_published=True,
        )
        if receipt.knowledge_document_id != normalized_knowledge_id:
            return False
    except Exception:
        return False
    return True
