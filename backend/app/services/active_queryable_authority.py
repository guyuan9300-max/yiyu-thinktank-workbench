"""所有消费客户资料功能的最终可查询权威门。

架构位置：第一层主路的“通车回执”。文件解析成功不等于获准使用；物理文档、V2 解析
投影、知识版本、真实分块、来源生命周期以及组织/沙箱范围必须一致。需要语义检索的功能
还要核验当前向量代次。返回的 ``ActiveQueryableReceipt`` 是下游检索、问答、候选生成和
引用共同消费的服务器回执，页面不能自行拼布尔条件替代它。

失败语义：本模块严格只读，不建表、不补数据、不把 ``ready/current/completed`` 当作授权。
缺少任何权威设施都失败关闭。它不负责导入是否可计数，计数成功由
``import_activation_authority.py`` 结算。维护导航见
``docs/益语智库数据库高速公路-中文维护导航.md``；合同见
``test_active_queryable_read_boundaries.py`` 与 ``test_revoked_reimport_contract.py``。

特别注意：前台“文件列表可见”只证明资料实体和原件存在，不代表 AI 可以使用；
``documentCards`` 可见才表示知识版本、正文目录、检索切块、来源授权和发布回执全部通过。
不得为了让资料卡出现而放宽本模块，否则会重现“导入显示成功、问答却拿不到正文”的事故。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Mapping

from app.services.source_read_authority import canonicalize_source_targets
from app.services.source_lifecycle import (
    SourceLifecycleError,
    load_authorized_active_source_versions,
    resolve_document_source_targets_in_transaction,
)


class ActiveQueryableError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ActiveQueryableReceipt:
    contract: str
    client_id: str
    document_id: str
    v2_document_id: str
    knowledge_document_id: str
    version_chain_id: str
    version_number: int
    section_count: int
    chunk_count: int
    source_versions: Mapping[str, int]
    activation_attempt_id: str
    activation_generation: int
    materialization_receipt_id: str
    materialization_kind: str
    semantic_ready: bool
    semantic_generation: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _reject(code: str, message: str) -> None:
    raise ActiveQueryableError(code, message)


def _scope_value(actor_scope: Any, key: str) -> str:
    if isinstance(actor_scope, Mapping):
        return str(actor_scope.get(key) or "").strip()
    return str(getattr(actor_scope, key, "") or "").strip()


def _latest_import_attempt(db: Any, *, client_id: str, document_id: str) -> Any | None:
    """读取追加式导入台账中的最新尝试。

    旧资料可能早于导入台账存在；但一旦某资料已有台账记录，读取端就不得再只凭
    ``ready/current`` 等投影标记猜测它已经激活。
    """

    table = db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='import_activation_attempts'"
    )
    if table is None:
        return None
    return db.fetchone(
        """
        SELECT *
          FROM import_activation_attempts
         WHERE client_id=? AND document_id=?
         ORDER BY generation DESC, created_at DESC
         LIMIT 1
        """,
        (str(client_id or "").strip(), str(document_id or "").strip()),
    )


def _latest_materialization_receipt(
    db: Any, *, client_id: str, document_id: str
) -> Any | None:
    if not _table_exists(db, "document_materialization_receipts"):
        return None
    return db.fetchone(
        """
        SELECT *
          FROM document_materialization_receipts
         WHERE client_id=? AND document_id=?
         ORDER BY committed_at DESC, created_at DESC, rowid DESC
         LIMIT 1
        """,
        (str(client_id or "").strip(), str(document_id or "").strip()),
    )


def _table_exists(db: Any, table_name: str) -> bool:
    return db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (str(table_name or "").strip(),),
    ) is not None


def _legacy_document_is_explicitly_allowlisted(
    db: Any, *, client_id: str, document_id: str
) -> bool:
    """Allow reconciled legacy rows, never rows that merely lack receipts."""

    if not _table_exists(db, "legacy_document_authority_allowlist"):
        return False
    return db.fetchone(
        """
        SELECT 1
          FROM legacy_document_authority_allowlist
         WHERE client_id=? AND document_id=?
           AND contract_version='legacy-active-queryable-v1'
        """,
        (str(client_id or "").strip(), str(document_id or "").strip()),
    ) is not None


def current_source_has_completed_restore_receipt(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    document_id: str,
    source_id: str,
    current_lifecycle_version: int,
) -> bool:
    """Accept a newer source generation only through its immutable restore receipt.

    The original workspace publication outbox must remain an immutable record of
    the import generation.  A revoke followed by restore advances the source
    lifecycle version, so readers prove that advance through the completed
    restore command and its durable file-move effect instead of rewriting the
    old publication receipt.
    """

    required_tables = (
        "source_lifecycle_commands",
        "source_lifecycle_command_targets",
        "source_lifecycle_effects",
        "source_registry",
    )
    if any(not _table_exists(db, table_name) for table_name in required_tables):
        return False
    row = db.fetchone(
        """
        SELECT restore.command_id
          FROM source_registry source
          JOIN source_lifecycle_commands restore
            ON restore.command_id=source.last_lifecycle_command_id
          JOIN source_lifecycle_command_targets target
            ON target.command_id=restore.command_id
           AND target.source_id=source.source_id
          JOIN source_lifecycle_commands revoke
            ON revoke.command_id=restore.target_id
         WHERE source.source_id=?
           AND source.client_id=? AND source.org_id=? AND source.sandbox_id=?
           AND source.status='active' AND source.lifecycle_version=?
           AND restore.command_type='restore'
           AND restore.target_kind='revoke_command'
           AND restore.state='completed'
           AND restore.client_id=source.client_id
           AND restore.organization_id=source.org_id
           AND restore.sandbox_id=source.sandbox_id
           AND target.expected_lifecycle_version + 1=source.lifecycle_version
           AND revoke.command_type='revoke'
           AND revoke.target_kind='document'
           AND revoke.target_id=?
           AND revoke.state='completed'
           AND revoke.client_id=source.client_id
           AND revoke.organization_id=source.org_id
           AND revoke.sandbox_id=source.sandbox_id
         LIMIT 1
        """,
        (
            str(source_id or "").strip(),
            str(client_id or "").strip(),
            _scope_value(actor_scope, "organization_id"),
            _scope_value(actor_scope, "sandbox_id"),
            int(current_lifecycle_version or 0),
            str(document_id or "").strip(),
        ),
    )
    if row is None:
        return False
    command_id = str(row["command_id"] or "")
    effect_counts = db.fetchone(
        """
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN state='completed' THEN 0 ELSE 1 END) AS incomplete
          FROM source_lifecycle_effects
         WHERE command_id=? AND effect_type='restore_file_move'
        """,
        (command_id,),
    )
    return bool(
        effect_counts is not None
        and int(effect_counts["total"] or 0) > 0
        and int(effect_counts["incomplete"] or 0) == 0
    )


# Kept as a private compatibility alias for older internal callers while all
# new authority layers share the same restore-proof contract.
_current_source_has_completed_restore_receipt = (
    current_source_has_completed_restore_receipt
)


def _semantic_receipt(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    v2_document_id: str,
    content_hash: str,
    actual_chunk_count: int,
) -> tuple[bool, int]:
    row = db.fetchone(
        """
        SELECT s.active_generation,
               s.status AS scope_status,
               r.status AS receipt_status,
               r.content_hash,
               r.expected_chunk_count,
               r.actual_chunk_count
          FROM vector_projection_scopes s
          LEFT JOIN vector_projection_receipts r
            ON r.organization_id=s.organization_id
           AND r.sandbox_id=s.sandbox_id
           AND r.client_id=s.client_id
           AND r.generation=s.active_generation
           AND r.v2_document_id=?
         WHERE s.organization_id=? AND s.sandbox_id=? AND s.client_id=?
        """,
        (
            v2_document_id,
            _scope_value(actor_scope, "organization_id"),
            _scope_value(actor_scope, "sandbox_id"),
            client_id,
        ),
    )
    if row is None:
        return False, 0
    generation = int(row["active_generation"] or 0)
    ready = (
        generation > 0
        and str(row["scope_status"] or "") in {"ready", "degraded"}
        and str(row["receipt_status"] or "") in {"ready", "degraded"}
        and str(row["content_hash"] or "") == content_hash
        and int(row["expected_chunk_count"] or 0) == actual_chunk_count
        and int(row["actual_chunk_count"] or 0) == actual_chunk_count
        and actual_chunk_count > 0
    )
    return ready, generation


def require_active_queryable_document(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    document_id: str,
    require_semantic: bool = False,
    require_files_published: bool = True,
    expected_version_number: int | None = None,
) -> ActiveQueryableReceipt:
    """Return the shared server receipt or reject the document fail-closed."""

    rows = db.fetchall(
        """
        SELECT d.id AS document_id,
               COALESCE(d.organization_id, '') AS document_organization_id,
               d.lifecycle_status AS document_status,
               COALESCE(d.is_searchable, 0) AS document_searchable,
               COALESCE(d.content_search_eligible, 0) AS document_content_eligible,
               vd.id AS v2_document_id,
               COALESCE(vd.organization_id, '') AS v2_organization_id,
               vd.lifecycle_status AS v2_status,
               COALESCE(vd.is_searchable, 0) AS v2_searchable,
               COALESCE(vd.content_search_eligible, 0) AS v2_content_eligible,
               vd.parse_status,
               COALESCE(vd.section_count, 0) AS declared_section_count,
               COALESCE(vd.chunk_count, 0) AS declared_chunk_count,
               COALESCE(vd.content_hash, '') AS content_hash,
               COALESCE(vd.managed_path, '') AS managed_path,
               COALESCE(vd.markdown_path, '') AS markdown_path,
               kd.id AS knowledge_document_id,
               COALESCE(kd.import_batch_id, '') AS import_batch_id,
               kd.lifecycle_status AS knowledge_status,
               kd.vector_status,
               COALESCE(kd.binary_hash, '') AS knowledge_binary_hash,
               COALESCE(kd.normalized_hash, '') AS knowledge_normalized_hash,
               COALESCE(kd.version_chain_id, '') AS version_chain_id,
               COALESCE(kd.version_number, 0) AS version_number,
               COALESCE(c.sandbox_id, '') AS client_sandbox_id
          FROM documents d
          JOIN clients c ON c.id=d.client_id
          JOIN v2_documents vd
            ON vd.document_id=d.id AND vd.client_id=d.client_id
          JOIN knowledge_documents kd
            ON kd.document_id=d.id AND kd.client_id=d.client_id
         WHERE d.id=? AND d.client_id=?
        """,
        (str(document_id or "").strip(), str(client_id or "").strip()),
    )
    if len(rows) != 1:
        _reject(
            "active_queryable_projection_ambiguous",
            "资料缺少唯一的正文索引或知识版本，已停止读取",
        )
    row = dict(rows[0])

    attempt = _latest_import_attempt(
        db,
        client_id=str(client_id or "").strip(),
        document_id=str(document_id or "").strip(),
    )
    activation_attempt_id = ""
    activation_generation = 0
    materialization_receipt_id = ""
    materialization_kind = ""
    file_receipt: Any | None = None
    materialization_receipt = _latest_materialization_receipt(
        db,
        client_id=str(client_id or "").strip(),
        document_id=str(document_id or "").strip(),
    ) if attempt is None else None
    # Activation is deliberately two-phased: the private database transaction
    # validates its projections before the durable workspace-file receipt is
    # published.  Only public readers must require that receipt.  Enforcing it
    # during the private phase creates a circular dependency and prevents a
    # legitimate import from ever reaching the publish step.
    if require_files_published and attempt is None and materialization_receipt is None:
        is_managed_import = bool(str(row.get("import_batch_id") or "").strip())
        if is_managed_import or not _legacy_document_is_explicitly_allowlisted(
            db,
            client_id=str(client_id or "").strip(),
            document_id=str(document_id or "").strip(),
        ):
            _reject(
                "active_queryable_import_receipt_missing",
                "资料既没有正式导入回执，也没有经过旧资料人工核验，已停止读取",
            )
    if materialization_receipt is not None:
        from app.services.document_materialization_receipts import (
            COMMITTED_STATE,
            CONTRACT_VERSION,
            projection_payload_sha256,
            published_file_matches_receipt,
        )

        normalized_client_id = str(client_id or "").strip()
        normalized_document_id = str(document_id or "").strip()
        actor_organization_id = _scope_value(actor_scope, "organization_id")
        actor_sandbox_id = _scope_value(actor_scope, "sandbox_id")
        materialization_kind = str(
            materialization_receipt["materialization_kind"] or ""
        ).strip()
        expected_published_path = (
            str(row.get("managed_path") or "").strip()
            if materialization_kind == "canonical"
            else str(row.get("markdown_path") or "").strip()
        )
        expected_materialization = {
            "contract_version": CONTRACT_VERSION,
            "state": COMMITTED_STATE,
            "organization_id": actor_organization_id,
            "sandbox_id": actor_sandbox_id,
            "client_id": normalized_client_id,
            "document_id": normalized_document_id,
            "v2_document_id": str(row.get("v2_document_id") or ""),
            "knowledge_document_id": str(row.get("knowledge_document_id") or ""),
            "projection_content_hash": str(row.get("content_hash") or ""),
            "published_path": expected_published_path,
            "managed_path": str(row.get("managed_path") or "").strip(),
        }
        if (
            str(row.get("document_organization_id") or "") != actor_organization_id
            or str(row.get("v2_organization_id") or "") != actor_organization_id
            or str(row.get("client_sandbox_id") or "") != actor_sandbox_id
            or materialization_kind not in {"canonical", "direct"}
            or any(
            str(materialization_receipt[key] or "") != expected
            for key, expected in expected_materialization.items()
            )
        ):
            _reject(
                "active_queryable_materialization_receipt_mismatch",
                "资料生成回执与当前投影、组织或沙箱不一致，已停止读取",
            )
        current_projection_payload = projection_payload_sha256(
            db, str(row.get("v2_document_id") or "")
        )
        if (
            not str(materialization_receipt["projection_payload_sha256"] or "").strip()
            or str(materialization_receipt["projection_payload_sha256"] or "")
            != current_projection_payload
        ):
            _reject(
                "active_queryable_materialization_payload_mismatch",
                "资料正文或检索切块已经变化，与正式发布回执不一致，已停止读取",
            )
        if require_files_published and not published_file_matches_receipt(
            materialization_receipt
        ):
            _reject(
                "active_queryable_materialization_file_mismatch",
                "资料生成回执对应的正式文件缺失或已变化，已停止读取",
            )
        materialization_receipt_id = str(
            materialization_receipt["receipt_id"] or ""
        ).strip()
    if attempt is not None:
        normalized_client_id = str(client_id or "").strip()
        normalized_document_id = str(document_id or "").strip()
        actor_organization_id = _scope_value(actor_scope, "organization_id")
        actor_sandbox_id = _scope_value(actor_scope, "sandbox_id")
        if (
            str(attempt["client_id"] or "") != normalized_client_id
            or str(attempt["document_id"] or "") != normalized_document_id
            or str(attempt["organization_id"] or "") != actor_organization_id
            or str(attempt["sandbox_id"] or "") != actor_sandbox_id
        ):
            _reject(
                "active_queryable_import_scope_mismatch",
                "资料导入回执不属于当前组织或沙箱，已停止读取",
            )
        attempt_state = str(attempt["state"] or "")
        if attempt_state != "committed":
            _reject(
                "active_queryable_import_not_committed",
                "资料导入批次尚未提交成功，已停止读取",
            )
        if (
            str(attempt["v2_document_id"] or "") != str(row.get("v2_document_id") or "")
            or str(attempt["knowledge_document_id"] or "")
            != str(row.get("knowledge_document_id") or "")
        ):
            _reject(
                "active_queryable_import_projection_mismatch",
                "资料导入批次与当前知识投影不一致，已停止读取",
            )
        activation_attempt_id = str(attempt["attempt_id"] or "")
        activation_generation = int(attempt["generation"] or 0)
        outbox_table_exists = _table_exists(db, "document_activation_outbox")
        if require_files_published and not outbox_table_exists:
            _reject(
                "active_queryable_file_receipt_infrastructure_missing",
                "正式文件发布回执台账不存在，已停止读取",
            )
        if require_files_published:
            file_receipt = db.fetchone(
                """
                SELECT state, organization_id, sandbox_id, client_id, document_id,
                       v2_document_id, knowledge_document_id, source_registry_id,
                       source_content_hash, source_lifecycle_version
                  FROM document_activation_outbox
                 WHERE attempt_id=? AND activation_generation=?
                   AND branch='workspace_files_publish'
                """,
                (activation_attempt_id, activation_generation),
            )
            if file_receipt is None or str(file_receipt["state"] or "") != "completed":
                _reject(
                    "active_queryable_files_not_published",
                    "资料已入库但正式文件尚未发布，已停止读取",
                )
            expected_file_receipt = {
                "organization_id": actor_organization_id,
                "sandbox_id": actor_sandbox_id,
                "client_id": normalized_client_id,
                "document_id": normalized_document_id,
                "v2_document_id": str(row.get("v2_document_id") or ""),
                "knowledge_document_id": str(row.get("knowledge_document_id") or ""),
                "source_registry_id": str(attempt["source_registry_id"] or ""),
                "source_content_hash": str(attempt["source_content_hash"] or ""),
            }
            if any(
                str(file_receipt[key] or "") != value
                for key, value in expected_file_receipt.items()
            ):
                _reject(
                    "active_queryable_file_receipt_mismatch",
                    "正式文件发布回执与当前资料不一致，已停止读取",
                )
    if str(row.get("document_status") or "") != "active" or int(
        row.get("document_searchable") or 0
    ) != 1:
        _reject("active_queryable_document_inactive", "资料当前不可查询，已停止读取")
    if int(row.get("document_content_eligible") or 0) != 1:
        _reject("active_queryable_content_ineligible", "资料内容未通过检索资格判断，已停止读取")
    if str(row.get("v2_status") or "") != "active" or int(row.get("v2_searchable") or 0) != 1:
        _reject("active_queryable_parse_inactive", "资料正文索引当前不可查询，已停止读取")
    if int(row.get("v2_content_eligible") or 0) != 1:
        _reject("active_queryable_content_projection_mismatch", "资料内容资格投影不一致，已停止读取")
    if str(row.get("parse_status") or "") not in {"ready", "partial_ready"}:
        _reject("active_queryable_parse_not_ready", "资料正文尚未完成解析，已停止读取")
    if str(row.get("knowledge_status") or "") != "current":
        _reject("active_queryable_knowledge_not_current", "资料知识版本不是当前版本，已停止读取")
    # Vector readiness is purpose-specific.  Opening original bytes or reading
    # an already-materialized machine text must not be blocked by an unrelated
    # semantic projection.  Semantic consumers still fail closed below.
    if require_semantic and str(row.get("vector_status") or "") != "chunk_indexed":
        _reject("active_queryable_chunks_not_indexed", "资料切块索引尚未完成，已停止读取")
    projection_hash = str(row.get("content_hash") or "").strip()
    if (
        not projection_hash
        or str(row.get("knowledge_binary_hash") or "").strip() != projection_hash
        or str(row.get("knowledge_normalized_hash") or "").strip() != projection_hash
    ):
        _reject(
            "active_queryable_projection_hash_mismatch",
            "正文索引与知识版本的内容指纹不一致，已停止读取",
        )

    version_chain_id = str(row.get("version_chain_id") or "").strip()
    version_number = int(row.get("version_number") or 0)
    if not version_chain_id or version_number <= 0:
        _reject("active_queryable_version_chain_missing", "资料版本链不完整，已停止读取")
    if expected_version_number is not None and version_number != int(expected_version_number):
        _reject("active_queryable_version_mismatch", "资料版本与本次操作不一致，已停止读取")

    v2_document_id = str(row.get("v2_document_id") or "").strip()
    section_count = int(
        db.scalar("SELECT COUNT(1) FROM v2_sections WHERE v2_document_id=?", (v2_document_id,)) or 0
    )
    chunk_count = int(
        db.scalar("SELECT COUNT(1) FROM v2_chunks WHERE v2_document_id=?", (v2_document_id,)) or 0
    )
    if section_count <= 0 or chunk_count <= 0:
        _reject("active_queryable_content_missing", "资料没有形成可查询目录和正文切块")
    if section_count != int(row.get("declared_section_count") or 0) or chunk_count != int(
        row.get("declared_chunk_count") or 0
    ):
        _reject("active_queryable_count_mismatch", "资料索引计数与实际内容不一致，已停止读取")

    try:
        targets = resolve_document_source_targets_in_transaction(
            db,
            actor_scope=actor_scope,
            document_id=str(document_id or "").strip(),
        )
        attempt_source_id = (
            str(attempt["source_registry_id"] or "").strip()
            if attempt is not None
            else ""
        )
        materialization_source_id = (
            str(materialization_receipt["source_registry_id"] or "").strip()
            if materialization_receipt is not None
            else ""
        )
        targets = tuple(
            canonicalize_source_targets(
                db,
                targets,
                preferred_source_ids=(attempt_source_id, materialization_source_id),
            )
        )
        if not targets or any(str(target.status or "") != "active" for target in targets):
            _reject("active_queryable_source_inactive", "资料来源已经撤销或失效，已停止读取")
        source_versions = load_authorized_active_source_versions(
            db,
            actor_scope=actor_scope,
            source_ids=[target.source_id for target in targets],
        )
    except SourceLifecycleError as exc:
        raise ActiveQueryableError(f"active_queryable_{exc.code}", str(exc)) from exc
    expected_source_ids = {str(target.source_id or "") for target in targets}
    if set(source_versions) != expected_source_ids:
        _reject("active_queryable_source_receipt_incomplete", "资料来源授权回执不完整，已停止读取")
    if attempt is not None:
        if not attempt_source_id or attempt_source_id not in source_versions:
            _reject(
                "active_queryable_import_source_mismatch",
                "资料导入批次与当前授权来源不一致，已停止读取",
            )
        source_receipt = db.fetchone(
            """
            SELECT client_id, org_id, sandbox_id, raw_reference, status,
                   content_hash, lifecycle_version
              FROM source_registry
             WHERE source_id=?
            """,
            (attempt_source_id,),
        )
        attempt_hash = str(attempt["source_content_hash"] or "").strip()
        if source_receipt is None or (
            str(source_receipt["client_id"] or "") != str(client_id or "").strip()
            or str(source_receipt["org_id"] or "") != _scope_value(actor_scope, "organization_id")
            or str(source_receipt["sandbox_id"] or "") != _scope_value(actor_scope, "sandbox_id")
            or str(source_receipt["raw_reference"] or "") != v2_document_id
            or str(source_receipt["status"] or "") != "active"
            or not attempt_hash
            or str(source_receipt["content_hash"] or "") != attempt_hash
        ):
            _reject(
                "active_queryable_source_hash_mismatch",
                "资料来源与导入回执的内容指纹或范围不一致，已停止读取",
            )
        if file_receipt is not None:
            current_lifecycle_version = int(source_receipt["lifecycle_version"] or 0)
            published_lifecycle_version = int(
                file_receipt["source_lifecycle_version"] or 0
            )
            if str(file_receipt["source_content_hash"] or "") != attempt_hash:
                _reject(
                    "active_queryable_file_source_receipt_mismatch",
                    "正式文件发布回执与当前来源内容不一致，已停止读取",
                )
            if (
                published_lifecycle_version != current_lifecycle_version
                and not _current_source_has_completed_restore_receipt(
                    db,
                    actor_scope=actor_scope,
                    client_id=str(client_id or "").strip(),
                    document_id=str(document_id or "").strip(),
                    source_id=attempt_source_id,
                    current_lifecycle_version=current_lifecycle_version,
                )
            ):
                _reject(
                    "active_queryable_file_source_receipt_mismatch",
                    "正式文件发布回执与当前来源版本不一致，且没有有效恢复回执",
                )
    if materialization_receipt is not None:
        materialization_source_id = str(
            materialization_receipt["source_registry_id"] or ""
        ).strip()
        if not materialization_source_id or materialization_source_id not in source_versions:
            _reject(
                "active_queryable_materialization_source_mismatch",
                "资料生成回执与当前授权来源不一致，已停止读取",
            )
        source_receipt = db.fetchone(
            """
            SELECT client_id, org_id, sandbox_id, raw_reference, status,
                   content_hash, lifecycle_version
              FROM source_registry
             WHERE source_id=?
            """,
            (materialization_source_id,),
        )
        expected_source_hash = str(
            materialization_receipt["source_content_hash"] or ""
        ).strip()
        if source_receipt is None or (
            str(source_receipt["client_id"] or "") != str(client_id or "").strip()
            or str(source_receipt["org_id"] or "")
            != _scope_value(actor_scope, "organization_id")
            or str(source_receipt["sandbox_id"] or "")
            != _scope_value(actor_scope, "sandbox_id")
            or str(source_receipt["raw_reference"] or "") != v2_document_id
            or str(source_receipt["status"] or "") != "active"
            or not expected_source_hash
            or str(source_receipt["content_hash"] or "") != expected_source_hash
        ):
            _reject(
                "active_queryable_materialization_source_hash_mismatch",
                "资料来源与生成回执的内容指纹或范围不一致，已停止读取",
            )
        current_lifecycle_version = int(source_receipt["lifecycle_version"] or 0)
        published_lifecycle_version = int(
            materialization_receipt["source_lifecycle_version"] or 0
        )
        if (
            published_lifecycle_version != current_lifecycle_version
            and not _current_source_has_completed_restore_receipt(
                db,
                actor_scope=actor_scope,
                client_id=str(client_id or "").strip(),
                document_id=str(document_id or "").strip(),
                source_id=materialization_source_id,
                current_lifecycle_version=current_lifecycle_version,
            )
        ):
            _reject(
                "active_queryable_materialization_source_version_mismatch",
                "资料生成回执与当前来源版本不一致，且没有有效恢复回执",
            )

    semantic_ready = False
    semantic_generation = 0
    if require_semantic:
        try:
            semantic_ready, semantic_generation = _semantic_receipt(
                db,
                actor_scope=actor_scope,
                client_id=str(client_id or "").strip(),
                v2_document_id=v2_document_id,
                content_hash=str(row.get("content_hash") or ""),
                actual_chunk_count=chunk_count,
            )
        except Exception as exc:
            raise ActiveQueryableError(
                "active_queryable_semantic_receipt_missing",
                "语义检索回执不存在，已停止本次语义读取",
            ) from exc
        if not semantic_ready:
            _reject("active_queryable_semantic_not_ready", "资料语义索引尚未完成，已停止本次语义读取")

    return ActiveQueryableReceipt(
        contract="active-queryable-receipt-v2",
        client_id=str(client_id or "").strip(),
        document_id=str(document_id or "").strip(),
        v2_document_id=v2_document_id,
        knowledge_document_id=str(row.get("knowledge_document_id") or "").strip(),
        version_chain_id=version_chain_id,
        version_number=version_number,
        section_count=section_count,
        chunk_count=chunk_count,
        source_versions=source_versions,
        activation_attempt_id=activation_attempt_id,
        activation_generation=activation_generation,
        materialization_receipt_id=materialization_receipt_id,
        materialization_kind=materialization_kind,
        semantic_ready=semantic_ready,
        semantic_generation=semantic_generation,
    )
