"""Persistent ownership ledger for one document-import activation attempt.

An import id is not proof that a later compensation still owns a document.
This ledger gives every import/document pair an immutable generation and exact
projection identities.  Final activation and compensation must both win a
compare-and-swap on this row before they may publish or remove anything.

Schema creation is an explicit startup/worker boundary.  The transaction
helpers below never create or repair schema.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4


class ImportActivationAttemptError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ImportActivationAttempt:
    attempt_id: str
    import_id: str
    client_id: str
    document_id: str
    organization_id: str
    sandbox_id: str
    generation: int
    state: str
    source_registry_id: str
    v2_document_id: str
    knowledge_document_id: str
    source_content_hash: str
    predecessor_source_id: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _error(code: str, message: str) -> None:
    raise ImportActivationAttemptError(code, message)


def _row_to_attempt(row: Any) -> ImportActivationAttempt:
    return ImportActivationAttempt(
        attempt_id=str(row["attempt_id"] or ""),
        import_id=str(row["import_id"] or ""),
        client_id=str(row["client_id"] or ""),
        document_id=str(row["document_id"] or ""),
        organization_id=str(row["organization_id"] or ""),
        sandbox_id=str(row["sandbox_id"] or ""),
        generation=int(row["generation"] or 0),
        state=str(row["state"] or ""),
        source_registry_id=str(row["source_registry_id"] or ""),
        v2_document_id=str(row["v2_document_id"] or ""),
        knowledge_document_id=str(row["knowledge_document_id"] or ""),
        source_content_hash=str(row["source_content_hash"] or ""),
        predecessor_source_id=str(row["predecessor_source_id"] or ""),
    )


def ensure_import_activation_attempt_schema(db: Any) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS import_document_ownership (
            import_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            staged_path TEXT NOT NULL,
            original_path TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL CHECK(state IN (
                'queued', 'claimed', 'committed', 'compensated', 'skipped'
            )),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(import_id, document_id),
            UNIQUE(document_id),
            FOREIGN KEY(import_id) REFERENCES imports(id) ON DELETE CASCADE
        )
        """
    )
    # The ownership receipt is an audit/control record, not a child projection
    # of ``documents``.  Older development schemas attached it with
    # ``ON DELETE CASCADE``; normal dedup and parse-failure cleanup then erased
    # the very receipt required to mark the attempt skipped or compensated.
    # Rebuild that early schema in place while preserving every ledger row.
    ownership_foreign_keys = db.fetchall(
        "PRAGMA foreign_key_list(import_document_ownership)"
    )
    if any(str(row[2] or "") == "documents" for row in ownership_foreign_keys):
        try:
            db.executescript(
                """
                PRAGMA foreign_keys=OFF;
                BEGIN IMMEDIATE;
                CREATE TABLE import_document_ownership_v2 (
                    import_id TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    staged_path TEXT NOT NULL,
                    original_path TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL CHECK(state IN (
                        'queued', 'claimed', 'committed', 'compensated', 'skipped'
                    )),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(import_id, document_id),
                    UNIQUE(document_id),
                    FOREIGN KEY(import_id) REFERENCES imports(id) ON DELETE CASCADE
                );
                INSERT INTO import_document_ownership_v2(
                    import_id, document_id, client_id, staged_path,
                    original_path, content_hash, state, created_at, updated_at
                )
                SELECT import_id, document_id, client_id, staged_path,
                       original_path, content_hash, state, created_at, updated_at
                  FROM import_document_ownership;
                DROP TABLE import_document_ownership;
                ALTER TABLE import_document_ownership_v2
                    RENAME TO import_document_ownership;
                COMMIT;
                PRAGMA foreign_keys=ON;
                """
            )
        finally:
            db.execute("PRAGMA foreign_keys=ON")
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_import_document_ownership_import_state
        ON import_document_ownership(import_id, state)
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS import_activation_attempts (
            attempt_id TEXT PRIMARY KEY,
            import_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            organization_id TEXT NOT NULL DEFAULT '',
            sandbox_id TEXT NOT NULL,
            actor_id TEXT NOT NULL DEFAULT '',
            generation INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN (
                'preparing', 'prepared', 'committing', 'committed',
                'compensating', 'compensated', 'skipped'
            )),
            source_registry_id TEXT NOT NULL DEFAULT '',
            v2_document_id TEXT NOT NULL DEFAULT '',
            knowledge_document_id TEXT NOT NULL DEFAULT '',
            source_content_hash TEXT NOT NULL DEFAULT '',
            predecessor_source_id TEXT NOT NULL DEFAULT '',
            failure_reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            committed_at TEXT,
            compensated_at TEXT,
            UNIQUE(import_id, document_id),
            UNIQUE(client_id, document_id, generation)
        )
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_import_activation_attempt_document_state
        ON import_activation_attempts(client_id, document_id, generation DESC, state)
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_import_activation_attempt_import_state
        ON import_activation_attempts(import_id, state)
        """
    )
    require_import_activation_attempt_schema(db)


def require_import_activation_attempt_schema(db: Any) -> None:
    """Read-only runtime gate for import activation ownership/receipts."""

    from .runtime_schema_contracts import (
        IMPORT_ACTIVATION_SCHEMA,
        require_runtime_schema_contract,
    )

    require_runtime_schema_contract(db, IMPORT_ACTIVATION_SCHEMA)


def register_import_document_ownership(
    db: Any,
    *,
    import_id: str,
    client_id: str,
    document_id: str,
    staged_path: str,
    original_path: str,
    content_hash: str,
) -> None:
    """Freeze the immutable import->document edge before a worker is queued."""

    normalized_import_id = str(import_id or "").strip()
    normalized_client_id = str(client_id or "").strip()
    normalized_document_id = str(document_id or "").strip()
    normalized_staged_path = str(staged_path or "").strip()
    if not all(
        (
            normalized_import_id,
            normalized_client_id,
            normalized_document_id,
            normalized_staged_path,
        )
    ):
        _error("import_document_ownership_identity_missing", "导入文件所有权登记不完整")
    timestamp = _now()

    def register(conn: Any) -> None:
        row = conn.execute(
            """
            SELECT i.client_id AS import_client_id, i.status AS import_status,
                   d.client_id AS document_client_id, d.path AS document_path
              FROM imports i
              JOIN documents d ON d.id=?
             WHERE i.id=?
            """,
            (normalized_document_id, normalized_import_id),
        ).fetchone()
        if row is None:
            _error("import_document_ownership_parent_missing", "导入批次或资料主记录不存在")
        if (
            str(row["import_client_id"] or "") != normalized_client_id
            or str(row["document_client_id"] or "") != normalized_client_id
        ):
            _error("import_document_ownership_client_mismatch", "导入批次和资料不属于同一客户")
        if str(row["import_status"] or "") not in {"queued", "processing"}:
            _error("import_document_ownership_import_terminal", "已经结束的导入批次不能登记新资料")
        if str(row["document_path"] or "") != normalized_staged_path:
            _error("import_document_ownership_path_mismatch", "导入暂存文件与资料主记录不一致")
        try:
            conn.execute(
                """
                INSERT INTO import_document_ownership(
                    import_id, document_id, client_id, staged_path,
                    original_path, content_hash, state, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    normalized_import_id,
                    normalized_document_id,
                    normalized_client_id,
                    normalized_staged_path,
                    str(original_path or "").strip(),
                    str(content_hash or "").strip(),
                    timestamp,
                    timestamp,
                ),
            )
        except Exception as exc:
            _error("import_document_ownership_conflict", f"资料已经属于其他导入批次: {exc}")

    db.run_in_transaction(register, mode="IMMEDIATE")


def begin_import_activation_attempt(
    db: Any,
    *,
    import_id: str,
    client_id: str,
    document_id: str,
    organization_id: str,
    sandbox_id: str,
    actor_id: str,
) -> ImportActivationAttempt:
    normalized_import_id = str(import_id or "").strip()
    normalized_client_id = str(client_id or "").strip()
    normalized_document_id = str(document_id or "").strip()
    normalized_org_id = str(organization_id or "").strip()
    normalized_sandbox_id = str(sandbox_id or "").strip()
    if not normalized_import_id or not normalized_client_id or not normalized_document_id:
        _error("import_attempt_identity_missing", "导入批次、客户或文档身份不完整")
    if not normalized_sandbox_id:
        _error("import_attempt_scope_missing", "导入批次缺少明确沙箱，已拒绝开始")

    timestamp = _now()

    def begin(conn: Any) -> ImportActivationAttempt:
        scope = conn.execute(
            """
            SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id,
                   o.state AS ownership_state, o.staged_path AS owned_staged_path,
                   d.path AS document_path, i.status AS import_status
              FROM documents d
              JOIN clients c ON c.id=d.client_id
              JOIN sandboxes s ON s.id=c.sandbox_id
              JOIN imports i ON i.id=? AND i.client_id=d.client_id
              JOIN import_document_ownership o
                ON o.import_id=i.id AND o.document_id=d.id AND o.client_id=d.client_id
             WHERE d.id=? AND d.client_id=?
            """,
            (normalized_import_id, normalized_document_id, normalized_client_id),
        ).fetchone()
        if scope is None:
            _error("import_attempt_ownership_missing", "该导入批次并不拥有这份资料，已拒绝处理")
        if (
            str(scope["sandbox_id"] or "") != normalized_sandbox_id
            or str(scope["organization_id"] or "") != normalized_org_id
        ):
            _error("import_attempt_scope_mismatch", "导入文档不属于当前组织或沙箱")
        if str(scope["import_status"] or "") not in {"queued", "processing"}:
            _error("import_attempt_import_terminal", "导入批次已经结束，不能启动资料处理")
        if (
            str(scope["ownership_state"] or "") != "queued"
            or str(scope["owned_staged_path"] or "") != str(scope["document_path"] or "")
        ):
            _error("import_attempt_ownership_not_queued", "导入资料已被处理或暂存身份发生变化")
        existing = conn.execute(
            "SELECT state FROM import_activation_attempts WHERE import_id=? AND document_id=?",
            (normalized_import_id, normalized_document_id),
        ).fetchone()
        if existing is not None:
            _error("import_attempt_already_exists", "同一导入批次已经处理过这份文档")
        generation = int(
            conn.execute(
                """
                SELECT COALESCE(MAX(generation), 0) + 1
                  FROM import_activation_attempts
                 WHERE client_id=? AND document_id=?
                """,
                (normalized_client_id, normalized_document_id),
            ).fetchone()[0]
        )
        attempt_id = f"iat_{uuid4().hex[:20]}"
        conn.execute(
            """
            INSERT INTO import_activation_attempts(
                attempt_id, import_id, client_id, document_id,
                organization_id, sandbox_id, actor_id, generation, state,
                created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'preparing', ?, ?)
            """,
            (
                attempt_id,
                normalized_import_id,
                normalized_client_id,
                normalized_document_id,
                normalized_org_id,
                normalized_sandbox_id,
                str(actor_id or "").strip(),
                generation,
                timestamp,
                timestamp,
            ),
        )
        changed = conn.execute(
            """
            UPDATE import_document_ownership
               SET state='claimed', updated_at=?
             WHERE import_id=? AND document_id=? AND client_id=? AND state='queued'
            """,
            (timestamp, normalized_import_id, normalized_document_id, normalized_client_id),
        ).rowcount
        if changed != 1:
            _error("import_attempt_ownership_claim_conflict", "导入资料所有权已被其他处理占用")
        row = conn.execute(
            "SELECT * FROM import_activation_attempts WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
        return _row_to_attempt(row)

    return db.run_in_transaction(begin, mode="IMMEDIATE")


def record_prepared_import_activation_attempt(
    db: Any,
    *,
    import_id: str,
    document_id: str,
    source_registry_id: str,
    v2_document_id: str,
    knowledge_document_id: str,
    source_content_hash: str,
    predecessor_source_id: str,
) -> ImportActivationAttempt:
    exact_values = tuple(
        str(value or "").strip()
        for value in (
            source_registry_id,
            v2_document_id,
            knowledge_document_id,
            source_content_hash,
        )
    )
    if any(not value for value in exact_values):
        _error("import_attempt_projection_identity_missing", "导入准备结果缺少精确来源、版本或内容指纹")
    timestamp = _now()

    def record(conn: Any) -> ImportActivationAttempt:
        changed = conn.execute(
            """
            UPDATE import_activation_attempts
               SET state='prepared', source_registry_id=?, v2_document_id=?,
                   knowledge_document_id=?, source_content_hash=?,
                   predecessor_source_id=?, updated_at=?
             WHERE import_id=? AND document_id=? AND state='preparing'
            """,
            (
                *exact_values,
                str(predecessor_source_id or "").strip(),
                timestamp,
                str(import_id or "").strip(),
                str(document_id or "").strip(),
            ),
        ).rowcount
        if changed != 1:
            _error("import_attempt_prepare_conflict", "导入批次不再拥有准备结果，已拒绝发布")
        row = conn.execute(
            "SELECT * FROM import_activation_attempts WHERE import_id=? AND document_id=?",
            (str(import_id or "").strip(), str(document_id or "").strip()),
        ).fetchone()
        return _row_to_attempt(row)

    return db.run_in_transaction(record, mode="IMMEDIATE")


def confirm_prepared_import_activation_attempt(
    db: Any,
    *,
    import_id: str,
    document_id: str,
    source_registry_id: str,
    v2_document_id: str,
    knowledge_document_id: str,
    source_content_hash: str,
    predecessor_source_id: str,
) -> ImportActivationAttempt:
    """Reuse an exact prepared receipt after a worker-process restart.

    Preparation writes are replayable while hidden from every read surface.
    A restarted worker may rebuild those private projections, but it may only
    continue the original attempt when every frozen projection identity still
    matches.  This keeps one immutable attempt/generation and prevents a stale
    worker from silently adopting another document's preparation.
    """

    expected = {
        "source_registry_id": str(source_registry_id or "").strip(),
        "v2_document_id": str(v2_document_id or "").strip(),
        "knowledge_document_id": str(knowledge_document_id or "").strip(),
        "source_content_hash": str(source_content_hash or "").strip(),
        "predecessor_source_id": str(predecessor_source_id or "").strip(),
    }
    if any(
        not expected[key]
        for key in (
            "source_registry_id",
            "v2_document_id",
            "knowledge_document_id",
            "source_content_hash",
        )
    ):
        _error(
            "import_attempt_resume_projection_identity_missing",
            "重启恢复的准备结果缺少精确来源、版本或内容指纹",
        )

    def confirm(conn: Any) -> ImportActivationAttempt:
        row = conn.execute(
            """
            SELECT a.*, o.state AS ownership_state
              FROM import_activation_attempts a
              JOIN import_document_ownership o
                ON o.import_id=a.import_id AND o.document_id=a.document_id
               AND o.client_id=a.client_id
             WHERE a.import_id=? AND a.document_id=?
            """,
            (
                str(import_id or "").strip(),
                str(document_id or "").strip(),
            ),
        ).fetchone()
        if row is None:
            _error(
                "import_attempt_resume_missing",
                "找不到重启前的导入准备回执",
            )
        if str(row["state"] or "") != "prepared":
            _error(
                "import_attempt_resume_state_changed",
                "重启前的导入准备状态已经变化",
            )
        if str(row["ownership_state"] or "") != "claimed":
            _error(
                "import_attempt_resume_ownership_changed",
                "重启前的导入文件所有权已经变化",
            )
        for key, value in expected.items():
            if str(row[key] or "").strip() != value:
                _error(
                    "import_attempt_resume_identity_mismatch",
                    "重启后重建的准备结果与原权威回执不一致",
                )
        return _row_to_attempt(row)

    return db.run_in_transaction(confirm, mode="DEFERRED")


def mark_import_activation_attempt_skipped(
    db: Any, *, import_id: str, document_id: str, reason: str
) -> None:
    def mark_skipped(conn: Any) -> int:
        changed = conn.execute(
            """
            UPDATE import_activation_attempts
               SET state='skipped', failure_reason=?, updated_at=?
             WHERE import_id=? AND document_id=? AND state='preparing'
            """,
            (
                str(reason or "dedup_skipped")[:240],
                _now(),
                str(import_id or "").strip(),
                str(document_id or "").strip(),
            ),
        ).rowcount
        if changed == 1:
            ownership_changed = conn.execute(
                """
                UPDATE import_document_ownership
                   SET state='skipped', updated_at=?
                 WHERE import_id=? AND document_id=? AND state='claimed'
                """,
                (_now(), str(import_id or "").strip(), str(document_id or "").strip()),
            ).rowcount
            if ownership_changed != 1:
                _error("import_attempt_skip_ownership_conflict", "重复资料所有权状态发生冲突")
        return changed

    changed = db.run_in_transaction(mark_skipped, mode="IMMEDIATE")
    if changed != 1:
        _error("import_attempt_skip_conflict", "重复资料批次状态发生冲突")


def begin_import_activation_commit_in_transaction(
    conn: Any,
    *,
    import_id: str,
    document_id: str,
    source_registry_id: str,
    v2_document_id: str,
    knowledge_document_id: str,
    source_content_hash: str,
    predecessor_source_id: str,
) -> ImportActivationAttempt:
    row = conn.execute(
        "SELECT * FROM import_activation_attempts WHERE import_id=? AND document_id=?",
        (str(import_id or "").strip(), str(document_id or "").strip()),
    ).fetchone()
    if row is None or str(row["state"] or "") != "prepared":
        _error("import_attempt_commit_not_prepared", "导入批次尚未取得可提交的准备回执")
    expected = {
        "source_registry_id": str(source_registry_id or "").strip(),
        "v2_document_id": str(v2_document_id or "").strip(),
        "knowledge_document_id": str(knowledge_document_id or "").strip(),
        "source_content_hash": str(source_content_hash or "").strip(),
        "predecessor_source_id": str(predecessor_source_id or "").strip(),
    }
    for key, value in expected.items():
        if str(row[key] or "") != value:
            _error("import_attempt_commit_identity_mismatch", "导入批次准备回执与最终投影不一致")
    changed = conn.execute(
        """
        UPDATE import_activation_attempts
           SET state='committing', updated_at=?
         WHERE attempt_id=? AND state='prepared' AND generation=?
        """,
        (_now(), str(row["attempt_id"]), int(row["generation"] or 0)),
    ).rowcount
    if changed != 1:
        _error("import_attempt_commit_conflict", "导入批次提交资格已被其他操作占用")
    current = conn.execute(
        "SELECT * FROM import_activation_attempts WHERE attempt_id=?",
        (str(row["attempt_id"]),),
    ).fetchone()
    return _row_to_attempt(current)


def complete_import_activation_commit_in_transaction(conn: Any, *, attempt_id: str) -> None:
    timestamp = _now()
    changed = conn.execute(
        """
        UPDATE import_activation_attempts
           SET state='committed', committed_at=?, updated_at=?
         WHERE attempt_id=? AND state='committing'
        """,
        (timestamp, timestamp, str(attempt_id or "").strip()),
    ).rowcount
    if changed != 1:
        _error("import_attempt_commit_finalize_conflict", "导入成功回执未能与批次账本同时提交")
    ownership_changed = conn.execute(
        """
        UPDATE import_document_ownership
           SET state='committed', updated_at=?
         WHERE (import_id, document_id)=(
             SELECT import_id, document_id FROM import_activation_attempts WHERE attempt_id=?
         ) AND state='claimed'
        """,
        (timestamp, str(attempt_id or "").strip()),
    ).rowcount
    if ownership_changed != 1:
        _error("import_attempt_commit_ownership_conflict", "导入成功回执与文件所有权未能同时提交")


def claim_import_activation_compensation_in_transaction(
    conn: Any,
    *,
    import_id: str,
    client_id: str,
    document_id: str,
    organization_id: str,
    sandbox_id: str,
    failure_reason: str,
) -> ImportActivationAttempt:
    row = conn.execute(
        """
        SELECT a.*, o.state AS ownership_state
          FROM import_activation_attempts a
          JOIN import_document_ownership o
            ON o.import_id=a.import_id AND o.document_id=a.document_id
           AND o.client_id=a.client_id
         WHERE a.import_id=? AND a.document_id=?
        """,
        (str(import_id or "").strip(), str(document_id or "").strip()),
    ).fetchone()
    if row is None:
        _error("import_attempt_compensation_missing", "找不到本次失败导入的批次及文件所有权，已拒绝补偿")
    if str(row["client_id"] or "") != str(client_id or "").strip():
        _error("import_attempt_compensation_client_mismatch", "失败补偿客户与批次账本不一致")
    if (
        str(row["organization_id"] or "") != str(organization_id or "").strip()
        or str(row["sandbox_id"] or "") != str(sandbox_id or "").strip()
    ):
        _error("import_attempt_compensation_scope_mismatch", "失败补偿组织或沙箱与批次账本不一致")
    state = str(row["state"] or "")
    if state in {"committing", "committed"}:
        _error("import_attempt_compensation_after_commit", "该导入已经提交成功，旧失败补偿无权撤销")
    if state in {"compensating", "compensated", "skipped"}:
        _error("import_attempt_compensation_terminal", "该导入批次已经结束，不能重复补偿")
    if state not in {"preparing", "prepared"}:
        _error("import_attempt_compensation_state_invalid", "导入批次状态不允许补偿")
    if str(row["ownership_state"] or "") != "claimed":
        _error("import_attempt_compensation_ownership_invalid", "失败补偿没有取得该文件的有效所有权")
    changed = conn.execute(
        """
        UPDATE import_activation_attempts
           SET state='compensating', failure_reason=?, updated_at=?
         WHERE attempt_id=? AND state=? AND generation=?
        """,
        (
            str(failure_reason or "unknown")[:240],
            _now(),
            str(row["attempt_id"]),
            state,
            int(row["generation"] or 0),
        ),
    ).rowcount
    if changed != 1:
        _error("import_attempt_compensation_conflict", "导入批次补偿资格已发生并发变化")
    current = conn.execute(
        "SELECT * FROM import_activation_attempts WHERE attempt_id=?",
        (str(row["attempt_id"]),),
    ).fetchone()
    return _row_to_attempt(current)


def bind_import_activation_compensation_targets_in_transaction(
    conn: Any,
    *,
    attempt: ImportActivationAttempt,
    source_registry_id: str,
    v2_document_id: str,
    knowledge_document_id: str,
    source_content_hash: str,
) -> ImportActivationAttempt:
    discovered = {
        "source_registry_id": str(source_registry_id or "").strip(),
        "v2_document_id": str(v2_document_id or "").strip(),
        "knowledge_document_id": str(knowledge_document_id or "").strip(),
        "source_content_hash": str(source_content_hash or "").strip(),
    }
    for key, value in discovered.items():
        owned = str(getattr(attempt, key) or "")
        if owned and value and owned != value:
            _error("import_attempt_compensation_identity_mismatch", "失败补偿命中的投影不属于该导入批次")
        if owned and not value:
            discovered[key] = owned
    changed = conn.execute(
        """
        UPDATE import_activation_attempts
           SET source_registry_id=?, v2_document_id=?, knowledge_document_id=?,
               source_content_hash=?, updated_at=?
         WHERE attempt_id=? AND state='compensating' AND generation=?
        """,
        (
            discovered["source_registry_id"],
            discovered["v2_document_id"],
            discovered["knowledge_document_id"],
            discovered["source_content_hash"],
            _now(),
            attempt.attempt_id,
            attempt.generation,
        ),
    ).rowcount
    if changed != 1:
        _error("import_attempt_compensation_bind_conflict", "失败补偿无法锁定精确投影")
    row = conn.execute(
        "SELECT * FROM import_activation_attempts WHERE attempt_id=?",
        (attempt.attempt_id,),
    ).fetchone()
    return _row_to_attempt(row)


def complete_import_activation_compensation_in_transaction(
    conn: Any, *, attempt_id: str
) -> None:
    timestamp = _now()
    changed = conn.execute(
        """
        UPDATE import_activation_attempts
           SET state='compensated', compensated_at=?, updated_at=?
         WHERE attempt_id=? AND state='compensating'
        """,
        (timestamp, timestamp, str(attempt_id or "").strip()),
    ).rowcount
    if changed != 1:
        _error("import_attempt_compensation_finalize_conflict", "失败补偿未能与批次账本同时完成")
    ownership_changed = conn.execute(
        """
        UPDATE import_document_ownership
           SET state='compensated', updated_at=?
         WHERE (import_id, document_id)=(
             SELECT import_id, document_id FROM import_activation_attempts WHERE attempt_id=?
         ) AND state='claimed'
        """,
        (timestamp, str(attempt_id or "").strip()),
    ).rowcount
    if ownership_changed != 1:
        _error("import_attempt_compensation_ownership_conflict", "失败补偿与文件所有权未能同时完成")


__all__ = [
    "ImportActivationAttempt",
    "ImportActivationAttemptError",
    "begin_import_activation_attempt",
    "record_prepared_import_activation_attempt",
    "confirm_prepared_import_activation_attempt",
    "mark_import_activation_attempt_skipped",
    "begin_import_activation_commit_in_transaction",
    "complete_import_activation_commit_in_transaction",
    "claim_import_activation_compensation_in_transaction",
    "bind_import_activation_compensation_targets_in_transaction",
    "complete_import_activation_compensation_in_transaction",
    "ensure_import_activation_attempt_schema",
    "register_import_document_ownership",
]
