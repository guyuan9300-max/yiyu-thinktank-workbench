"""文件导入“可以对用户宣告成功”的唯一结算门。

架构位置：第一层导入主线的提交边界。导入尝试、排队文件、解析完成或部分投影都不是
成功；只有文档已提交为 active、可查询、可追溯到当前来源，并取得正式激活回执，作业才
可以增加 ``imports.imported_count``。这条规则专门阻止“吞掉新文件却显示已导入”的旧事故。

事务与补偿：调用方必须把来源、文档/V2/知识版本、分块和激活回执放入同一可补偿边界；
失败不得递增成功数，已移动文件必须回到暂存或进入可恢复失败区。它不替代前端进度展示，
前端只能翻译这里的真实结算结果。维护导航见
``docs/益语智库数据库高速公路-中文维护导航.md``；验收测试见
``test_certified_corpus_import.py``、``test_revoked_reimport_contract.py`` 和
``test_knowledge_import_legacy_intent_recovery.py``。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)
from app.services.import_activation_attempts import (
    ImportActivationAttemptError,
    bind_import_activation_compensation_targets_in_transaction,
    claim_import_activation_compensation_in_transaction,
    complete_import_activation_compensation_in_transaction,
    require_import_activation_attempt_schema,
)
from app.services.source_lifecycle import (
    require_schema as require_source_lifecycle_schema,
    revoke_active_source_in_transaction,
)


class ImportActivationError(RuntimeError):
    """The attempted import has not reached the authoritative success state."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ImportActivationReceipt:
    contract: str
    client_id: str
    document_id: str
    v2_document_id: str
    knowledge_document_id: str
    version_chain_id: str
    version_number: int
    section_count: int
    chunk_count: int
    source_registry_id: str
    source_content_hash: str
    predecessor_source_id: str
    source_versions: Mapping[str, int]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ImportCompensationReceipt:
    contract: str
    client_id: str
    document_id: str
    source_ids: tuple[str, ...]
    v2_document_ids: tuple[str, ...]
    knowledge_document_ids: tuple[str, ...]
    closed_master_index_ids: tuple[str, ...]
    removed_surrogate_ids: tuple[str, ...]
    removed_chunk_count: int
    removed_section_count: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _fail(code: str, message: str) -> None:
    raise ImportActivationError(code, message)


def _scope_value(actor_scope: Any, key: str) -> str:
    if isinstance(actor_scope, Mapping):
        return str(actor_scope.get(key) or "").strip()
    return str(getattr(actor_scope, key, "") or "").strip()


def compensate_failed_import_activation(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    document_id: str,
    import_id: str,
    reason: str,
) -> ImportCompensationReceipt:
    """Fail closed every queryable projection created by one failed attempt.

    Schema initialization happens before the compensation transaction.  Target
    selection uses only the new document id and its concrete v2/knowledge ids;
    paths, names and family ids are deliberately excluded so a predecessor or
    same-name sibling cannot be revoked by accident.
    """

    require_source_lifecycle_schema(db)
    require_import_activation_attempt_schema(db)
    normalized_client_id = str(client_id or "").strip()
    normalized_document_id = str(document_id or "").strip()
    organization_id = _scope_value(actor_scope, "organization_id")
    sandbox_id = _scope_value(actor_scope, "sandbox_id")
    actor_id = _scope_value(actor_scope, "actor_id") or "system:knowledge-worker"
    now_text = datetime.now(timezone.utc).isoformat()
    command_id = f"import-activation-failed:{str(import_id or '').strip()}:{normalized_document_id}"
    failure_reason = f"import_activation_failed:{str(reason or 'unknown')[:120]}"

    def compensate(conn: Any) -> ImportCompensationReceipt:
        attempt = claim_import_activation_compensation_in_transaction(
            conn,
            import_id=str(import_id or "").strip(),
            client_id=normalized_client_id,
            document_id=normalized_document_id,
            organization_id=organization_id,
            sandbox_id=sandbox_id,
            failure_reason=failure_reason,
        )
        scope_row = conn.execute(
            """
            SELECT d.id, d.client_id, c.sandbox_id,
                   COALESCE(s.organization_id, '') AS organization_id
              FROM documents d
              JOIN clients c ON c.id=d.client_id
              JOIN sandboxes s ON s.id=c.sandbox_id
             WHERE d.id=? AND d.client_id=?
            """,
            (normalized_document_id, normalized_client_id),
        ).fetchone()
        # Some preparation failures deliberately remove the placeholder
        # document.  The immutable attempt ledger still proves scope.  When the
        # row remains, it must agree with that ledger.
        if scope_row is not None and (
            str(scope_row["sandbox_id"] or "") != sandbox_id
            or str(scope_row["organization_id"] or "") != organization_id
        ):
            raise ImportActivationError(
                "import_compensation_scope_mismatch",
                "失败导入不属于当前组织或沙箱，已拒绝补偿",
            )

        v2_rows = conn.execute(
            "SELECT id FROM v2_documents WHERE document_id=? AND client_id=? ORDER BY id",
            (normalized_document_id, normalized_client_id),
        ).fetchall()
        v2_ids = tuple(str(row["id"]) for row in v2_rows)
        kd_rows = conn.execute(
            "SELECT id FROM knowledge_documents WHERE document_id=? AND client_id=? ORDER BY id",
            (normalized_document_id, normalized_client_id),
        ).fetchall()
        if len(v2_rows) > 1 or len(kd_rows) > 1:
            raise ImportActivationError(
                "import_compensation_projection_ambiguous",
                "失败导入命中了多组知识投影，已拒绝猜测补偿范围",
            )
        discovered_v2_id = str(v2_rows[0]["id"] or "") if v2_rows else ""
        discovered_kd_id = str(kd_rows[0]["id"] or "") if kd_rows else ""

        direct_references = tuple(
            value for value in (normalized_document_id, discovered_v2_id) if value
        )
        reference_placeholders = ",".join("?" for _ in direct_references)
        if attempt.source_registry_id:
            source_rows = conn.execute(
                """
                SELECT source_id, lifecycle_version, status, content_hash
                  FROM source_registry
                 WHERE source_id=? AND client_id=? AND org_id=? AND sandbox_id=?
                """,
                (
                    attempt.source_registry_id,
                    normalized_client_id,
                    organization_id,
                    sandbox_id,
                ),
            ).fetchall()
        else:
            source_rows = conn.execute(
                f"""
                SELECT source_id, lifecycle_version, status, content_hash
                  FROM source_registry
                 WHERE client_id=? AND org_id=? AND sandbox_id=?
                   AND raw_reference IN ({reference_placeholders})
                 ORDER BY source_id
                """,
                (normalized_client_id, organization_id, sandbox_id, *direct_references),
            ).fetchall()
        if len(source_rows) > 1:
            raise ImportActivationError(
                "import_compensation_source_ambiguous",
                "失败导入命中了多个来源登记，已拒绝猜测补偿范围",
            )
        discovered_source_id = str(source_rows[0]["source_id"] or "") if source_rows else ""
        discovered_hash = str(source_rows[0]["content_hash"] or "") if source_rows else ""
        attempt = bind_import_activation_compensation_targets_in_transaction(
            conn,
            attempt=attempt,
            source_registry_id=discovered_source_id,
            v2_document_id=discovered_v2_id,
            knowledge_document_id=discovered_kd_id,
            source_content_hash=discovered_hash,
        )
        v2_ids = (attempt.v2_document_id,) if attempt.v2_document_id else ()
        kd_ids = (attempt.knowledge_document_id,) if attempt.knowledge_document_id else ()
        source_ids = (attempt.source_registry_id,) if attempt.source_registry_id else ()
        for source_row in source_rows:
            source_status = str(source_row["status"] or "")
            if source_status not in {"active", "preparing"}:
                continue
            changed = revoke_active_source_in_transaction(
                conn,
                source_id=str(source_row["source_id"]),
                expected_lifecycle_version=int(source_row["lifecycle_version"] or 0),
                revoked_at=now_text,
                revoked_by=actor_id,
                revoke_reason=failure_reason,
                command_id=command_id,
                retention_until=None,
                expected_status=source_status,
            )
            if changed != 1:
                raise ImportActivationError(
                    "import_compensation_source_conflict",
                    "失败导入的来源状态发生并发变化，补偿未提交",
                )

        conn.execute(
            """
            UPDATE documents
               SET lifecycle_status='error', is_searchable=0
             WHERE id=? AND client_id=?
            """,
            (normalized_document_id, normalized_client_id),
        )
        conn.execute(
            """
            UPDATE v2_documents
               SET lifecycle_status='error', is_searchable=0
             WHERE document_id=? AND client_id=?
            """,
            (normalized_document_id, normalized_client_id),
        )
        conn.execute(
            """
            UPDATE knowledge_documents
               SET lifecycle_status='error', vector_status='failed', updated_at=?
             WHERE document_id=? AND client_id=?
            """,
            (now_text, normalized_document_id, normalized_client_id),
        )

        if source_ids:
            source_placeholders = ",".join("?" for _ in source_ids)
            conn.execute(
                f"""
                UPDATE atomic_facts
                   SET status_before_source_revoke=status,
                       status='source_revoked',
                       source_revoked_by_command_id=?,
                       updated_at=?
                 WHERE source_registry_id IN ({source_placeholders})
                   AND status='active'
                """,
                (command_id, now_text, *source_ids),
            )
            conn.execute(
                f"""
                UPDATE memory_facts
                   SET lifecycle_status='inactive',
                       valid_to=COALESCE(valid_to, ?),
                       updated_at=?
                 WHERE scope_type='client' AND scope_id=?
                   AND source_id IN ({source_placeholders})
                   AND COALESCE(NULLIF(lifecycle_status, ''), 'active')='active'
                """,
                (now_text, now_text, normalized_client_id, *source_ids),
            )

        master_rows = conn.execute(
            """
            SELECT mi.id
              FROM knowledge_master_index mi
              JOIN knowledge_surrogates ks ON ks.id=mi.surrogate_id
              JOIN knowledge_documents kd ON kd.id=ks.knowledge_document_id
             WHERE kd.document_id=? AND kd.client_id=?
             ORDER BY mi.id
            """,
            (normalized_document_id, normalized_client_id),
        ).fetchall()
        master_ids = tuple(str(row["id"]) for row in master_rows)
        if master_ids:
            master_placeholders = ",".join("?" for _ in master_ids)
            conn.execute(
                f"DELETE FROM knowledge_master_index_fts WHERE entry_id IN ({master_placeholders})",
                master_ids,
            )
            conn.execute(
                f"DELETE FROM knowledge_master_index WHERE id IN ({master_placeholders})",
                master_ids,
            )

        surrogate_rows = []
        if kd_ids:
            kd_placeholders = ",".join("?" for _ in kd_ids)
            surrogate_rows = conn.execute(
                f"""
                SELECT id, title, folder_category
                  FROM knowledge_surrogates
                 WHERE knowledge_document_id IN ({kd_placeholders})
                 ORDER BY id
                """,
                kd_ids,
            ).fetchall()
            # Failed-attempt projections are rebuildable derivatives.  Keep
            # the document/source/KD error rows as the audit trail, but remove
            # every exact child that a legacy reader could otherwise traverse.
            for table, predicate in (
                ("answer_citations", "knowledge_document_id"),
                ("card_review_queue", "knowledge_document_id"),
                ("document_catalog_index", "knowledge_document_id"),
                ("document_path_optimizations", "knowledge_document_id"),
                ("file_reclass_events", "knowledge_document_id"),
                ("local_model_tasks", "knowledge_document_id"),
                ("document_cards", "knowledge_document_id"),
                ("document_chunks", "knowledge_document_id"),
                ("knowledge_document_versions", "knowledge_document_id"),
                ("logical_file_mappings", "knowledge_document_id"),
            ):
                conn.execute(
                    f"DELETE FROM {table} WHERE {predicate} IN ({kd_placeholders})",
                    kd_ids,
                )
            conn.execute(
                f"""
                DELETE FROM dedup_relations
                 WHERE knowledge_document_id IN ({kd_placeholders})
                    OR related_document_id IN ({kd_placeholders})
                """,
                (*kd_ids, *kd_ids),
            )
            conn.execute(
                f"DELETE FROM knowledge_surrogates WHERE knowledge_document_id IN ({kd_placeholders})",
                kd_ids,
            )

        removed_chunk_count = 0
        removed_section_count = 0
        if v2_ids:
            v2_placeholders = ",".join("?" for _ in v2_ids)
            for table, predicate in (
                ("structured_tables", "v2_document_id"),
                ("vector_projection_receipts", "v2_document_id"),
                ("entity_mentions", "v2_document_id"),
                ("key_decisions", "source_v2_document_id"),
                ("org_events", "source_v2_document_id"),
                ("relationship_triples", "source_v2_document_id"),
            ):
                conn.execute(
                    f"DELETE FROM {table} WHERE {predicate} IN ({v2_placeholders})",
                    v2_ids,
                )
            optional_pdf_table = conn.execute(
                """
                SELECT 1 FROM sqlite_master
                 WHERE type='table' AND name='internet_pdf_page_artifacts'
                """
            ).fetchone()
            if optional_pdf_table is not None and any(
                str(row[1] or "") == "v2_document_id"
                for row in conn.execute(
                    "PRAGMA table_info(internet_pdf_page_artifacts)"
                ).fetchall()
            ):
                conn.execute(
                    f"DELETE FROM internet_pdf_page_artifacts "
                    f"WHERE v2_document_id IN ({v2_placeholders})",
                    v2_ids,
                )
            removed_chunk_count = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM v2_chunks WHERE v2_document_id IN ({v2_placeholders})",
                    v2_ids,
                ).fetchone()[0]
            )
            removed_section_count = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM v2_sections WHERE v2_document_id IN ({v2_placeholders})",
                    v2_ids,
                ).fetchone()[0]
            )
            conn.execute(
                f"DELETE FROM v2_chunks WHERE v2_document_id IN ({v2_placeholders})",
                v2_ids,
            )
            conn.execute(
                f"DELETE FROM v2_sections WHERE v2_document_id IN ({v2_placeholders})",
                v2_ids,
            )

        receipt = ImportCompensationReceipt(
            contract="import-compensation-receipt-v1",
            client_id=normalized_client_id,
            document_id=normalized_document_id,
            source_ids=source_ids,
            v2_document_ids=v2_ids,
            knowledge_document_ids=kd_ids,
            closed_master_index_ids=master_ids,
            removed_surrogate_ids=tuple(str(row["id"]) for row in surrogate_rows),
            removed_chunk_count=removed_chunk_count,
            removed_section_count=removed_section_count,
        )
        complete_import_activation_compensation_in_transaction(
            conn,
            attempt_id=attempt.attempt_id,
        )
        return receipt

    try:
        return db.run_in_transaction(compensate, mode="IMMEDIATE")
    except ImportActivationAttemptError as exc:
        raise ImportActivationError(exc.code, str(exc)) from exc


def require_committed_import_activation(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    document_id: str,
    expected_version_number: int,
    expected_source_registry_id: str | None = None,
    expected_source_content_hash: str | None = None,
    expected_predecessor_source_id: str | None = None,
    require_files_published: bool = True,
) -> ImportActivationReceipt:
    """Return a receipt only after every authoritative import projection agrees."""
    try:
        base = require_active_queryable_document(
            db,
            actor_scope=actor_scope,
            client_id=client_id,
            document_id=document_id,
            require_files_published=require_files_published,
            expected_version_number=expected_version_number,
        )
    except ActiveQueryableError as exc:
        if "source" in exc.code:
            _fail("import_source_not_active", "资料来源尚未取得有效授权")
        if exc.code == "active_queryable_version_mismatch":
            _fail("import_version_mismatch", "知识版本号与本次导入计划不一致")
        _fail(f"import_{exc.code}", str(exc))

    v2_document_id = base.v2_document_id
    knowledge_document_id = base.knowledge_document_id
    version_chain_id = base.version_chain_id
    version_number = base.version_number
    section_count = base.section_count
    chunk_count = base.chunk_count
    source_versions = base.source_versions

    expected_source_id = str(expected_source_registry_id or "").strip()
    expected_hash = str(expected_source_content_hash or "").strip()
    expected_predecessor = str(expected_predecessor_source_id or "").strip()
    exact_source = None
    if expected_source_id:
        exact_source = db.fetchone(
            """
            SELECT source_id, status, raw_reference, content_hash,
                   COALESCE(prev_version_id, '') AS prev_version_id,
                   COALESCE(client_id, '') AS client_id,
                   COALESCE(org_id, '') AS org_id,
                   COALESCE(sandbox_id, '') AS sandbox_id
              FROM source_registry
             WHERE source_id=?
            """,
            (expected_source_id,),
        )
        if exact_source is None:
            _fail("import_exact_source_missing", "本次导入的精确来源回执不存在")
        exact = dict(exact_source)
        if (
            str(exact.get("status") or "") != "active"
            or str(exact.get("raw_reference") or "") != v2_document_id
            or str(exact.get("client_id") or "") != client_id
            or str(exact.get("org_id") or "") != _scope_value(actor_scope, "organization_id")
            or str(exact.get("sandbox_id") or "") != _scope_value(actor_scope, "sandbox_id")
            or expected_source_id not in source_versions
        ):
            _fail("import_exact_source_not_active", "本次导入来源没有取得精确有效授权")
        if expected_hash and str(exact.get("content_hash") or "") != expected_hash:
            _fail("import_exact_source_hash_mismatch", "本次导入来源的内容指纹不一致")
        if str(exact.get("prev_version_id") or "") != expected_predecessor:
            _fail("import_exact_source_predecessor_mismatch", "本次导入来源的前代版本不一致")

    resolved_source_id = expected_source_id
    if not resolved_source_id and len(source_versions) == 1:
        resolved_source_id = next(iter(source_versions))
    resolved_source_hash = expected_hash
    resolved_predecessor = expected_predecessor
    if resolved_source_id and exact_source is None:
        source_row = db.fetchone(
            "SELECT content_hash, COALESCE(prev_version_id, '') AS prev_version_id "
            "FROM source_registry WHERE source_id=?",
            (resolved_source_id,),
        )
        if source_row is not None:
            resolved_source_hash = str(source_row["content_hash"] or "")
            resolved_predecessor = str(source_row["prev_version_id"] or "")

    return ImportActivationReceipt(
        contract="import-activation-receipt-v1",
        client_id=client_id,
        document_id=document_id,
        v2_document_id=v2_document_id,
        knowledge_document_id=knowledge_document_id,
        version_chain_id=version_chain_id,
        version_number=version_number,
        section_count=section_count,
        chunk_count=chunk_count,
        source_registry_id=resolved_source_id,
        source_content_hash=resolved_source_hash,
        predecessor_source_id=resolved_predecessor,
        source_versions=source_versions,
    )
