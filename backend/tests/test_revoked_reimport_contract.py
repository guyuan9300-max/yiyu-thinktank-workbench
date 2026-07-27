from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app.models import AiStructuredResponse
from app.services.source_lifecycle import (
    SourceLifecycleError,
    load_authorized_active_source_versions,
    resolve_document_source_targets,
)
from app.services.import_activation_authority import (
    ImportActivationError,
    compensate_failed_import_activation,
    require_committed_import_activation,
)
from app.services.import_activation_attempts import (
    ImportActivationAttemptError,
    begin_import_activation_attempt,
    ensure_import_activation_attempt_schema,
    mark_import_activation_attempt_skipped,
    register_import_document_ownership,
)
from app.services.document_activation_outbox import (
    DOCUMENT_ACTIVATION_LOCAL_BRANCHES,
    claim_document_activation_outbox,
    complete_document_activation_outbox,
)
from app.services.data_center_broadcast_jobs import (
    assert_checkpoint_source_still_authorized,
)
from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)
from app.services.working_document_authority import canonicalize_source_targets
from tests.test_workspace_chat_legacy_value_recovery import (
    _create_client,
    _make_client,
    _wait_for_knowledge,
)


def _import_one(client, client_id: str, source: Path) -> dict:
    response = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
    )
    assert response.status_code == 200, response.text
    return response.json()[0]


def _wait_for_import_terminal(db, import_id: str, *, timeout_seconds: float = 8.0) -> dict:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        row = db.fetchone(
            "SELECT status, imported_count, skipped_count FROM imports WHERE id=?",
            (import_id,),
        )
        if row is not None and str(row["status"] or "") in {"completed", "failed"}:
            return dict(row)
        time.sleep(0.1)
    row = db.fetchone(
        "SELECT status, imported_count, skipped_count FROM imports WHERE id=?",
        (import_id,),
    )
    assert row is not None
    return dict(row)


def _only_document_id(db, client_id: str, *, title: str) -> str:
    rows = db.fetchall(
        "SELECT id FROM documents WHERE client_id = ? AND title = ? ORDER BY created_at",
        (client_id, title),
    )
    assert len(rows) == 1
    return str(rows[0]["id"])


def _wait_for_generated_client_dna(client, client_id: str, *, timeout_seconds: float = 8.0) -> int:
    deadline = time.time() + timeout_seconds
    db = client.app.state.app_state.db
    while time.time() < deadline:
        count = int(
            db.scalar(
                "SELECT COUNT(1) FROM client_dna_documents WHERE client_id = ? AND source_kind = 'generated'",
                (client_id,),
            )
            or 0
        )
        if count:
            return count
        time.sleep(0.1)
    return int(
        db.scalar(
            "SELECT COUNT(1) FROM client_dna_documents WHERE client_id = ? AND source_kind = 'generated'",
            (client_id,),
        )
        or 0
    )


def _active_source_row_for_document(db, document_id: str) -> dict:
    row = db.fetchone(
        """
        SELECT sr.*
          FROM source_registry sr
          JOIN v2_documents vd
            ON vd.id = sr.raw_reference
         WHERE vd.document_id = ?
           AND sr.status = 'active'
         ORDER BY sr.capture_time, sr.source_id
         LIMIT 1
        """,
        (document_id,),
    )
    assert row is not None
    return dict(row)


def _duplicate_source_registry_row(db, source_row: dict, *, source_id: str, **overrides) -> None:
    columns = [str(row["name"]) for row in db.fetchall("PRAGMA table_info(source_registry)")]
    placeholders = ",".join("?" for _ in columns)
    values = []
    for column in columns:
        if column == "source_id":
            values.append(source_id)
        elif column == "capture_time":
            values.append(overrides.get(column, "2026-07-20T00:00:01+00:00"))
        elif column in overrides:
            values.append(overrides[column])
        else:
            values.append(source_row.get(column))
    db.execute(
        f"INSERT INTO source_registry({','.join(columns)}) VALUES({placeholders})",
        tuple(values),
    )


def _generated_client_dna_source_dependencies(db, client_id: str) -> set[str]:
    return {
        str(row["dependency_id"])
        for row in db.fetchall(
            """
            SELECT DISTINCT dependency_id
              FROM derived_projection_source_dependencies deps
              JOIN client_dna_documents docs
                ON docs.client_id = deps.client_id
               AND deps.projection_id = (docs.client_id || ':' || docs.module_key)
             WHERE projection_type = 'client_dna_document'
               AND deps.client_id = ?
               AND dependency_type = 'source_registry'
               AND docs.source_kind = 'generated'
            """,
            (client_id,),
        )
    }


def _actor_scope(db, client_id: str) -> dict[str, str]:
    row = db.fetchone(
        """
        SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
          FROM clients c JOIN sandboxes s ON s.id=c.sandbox_id
         WHERE c.id=?
        """,
        (client_id,),
    )
    assert row is not None
    return {
        "actor_id": "test:import-authority",
        "organization_id": str(row["organization_id"] or ""),
        "sandbox_id": str(row["sandbox_id"] or ""),
        "client_id": client_id,
    }


def test_final_source_gate_cannot_commit_version_or_success_count_early(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "最终来源核验事务回滚")
    source = tmp_path / "rollback.md"
    source.write_text("# 最终核验\n来源失效时版本链和成功计数必须一起回滚。", encoding="utf-8")
    imported = _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    source_row = _active_source_row_for_document(db, document_id)
    original_import_count = int(
        db.scalar("SELECT imported_count FROM imports WHERE id=?", (imported["id"],)) or 0
    )
    original_version = int(
        db.scalar(
            "SELECT version_number FROM knowledge_documents WHERE document_id=?",
            (document_id,),
        )
        or 0
    )
    db.execute(
        "UPDATE source_registry SET status='revoked' WHERE source_id=?",
        (str(source_row["source_id"]),),
    )

    def attempt(_conn):
        db.execute(
            "UPDATE imports SET imported_count=999 WHERE id=?",
            (imported["id"],),
        )
        db.execute(
            "UPDATE knowledge_documents SET version_number=99 WHERE document_id=?",
            (document_id,),
        )
        require_committed_import_activation(
            db,
            actor_scope=_actor_scope(db, client_id),
            client_id=client_id,
            document_id=document_id,
            expected_version_number=99,
        )

    with pytest.raises(ImportActivationError, match="来源尚未取得有效授权"):
        db.run_in_transaction(attempt, mode="IMMEDIATE")

    assert int(db.scalar("SELECT imported_count FROM imports WHERE id=?", (imported["id"],))) == original_import_count
    assert int(
        db.scalar(
            "SELECT version_number FROM knowledge_documents WHERE document_id=?",
            (document_id,),
        )
    ) == original_version


def test_committed_import_rejects_late_compensation_without_data_loss(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "失败激活全投影补偿")
    source = tmp_path / "compensate.md"
    source.write_text("# 补偿测试\n失败导入不能留下事实、记忆或全文索引残影。", encoding="utf-8")
    imported = _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    active_source = _active_source_row_for_document(db, document_id)
    source_id = str(active_source["source_id"])
    v2_document_id = str(
        db.fetchone(
            "SELECT id FROM v2_documents WHERE document_id=? AND client_id=?",
            (document_id, client_id),
        )["id"]
    )
    original_section_count = int(
        db.scalar("SELECT COUNT(1) FROM v2_sections WHERE v2_document_id=?", (v2_document_id,))
    )
    original_chunk_count = int(
        db.scalar("SELECT COUNT(1) FROM v2_chunks WHERE v2_document_id=?", (v2_document_id,))
    )
    surrogate = db.fetchone(
        """
        SELECT ks.id, ks.title, ks.folder_category
          FROM knowledge_surrogates ks
          JOIN knowledge_documents kd ON kd.id=ks.knowledge_document_id
         WHERE kd.document_id=? AND kd.client_id=?
         ORDER BY ks.id
         LIMIT 1
        """,
        (document_id, client_id),
    )
    assert original_section_count > 0
    assert original_chunk_count > 0
    assert surrogate is not None
    original_surrogate_count = int(
        db.scalar(
            """
            SELECT COUNT(1) FROM knowledge_surrogates ks
            JOIN knowledge_documents kd ON kd.id=ks.knowledge_document_id
            WHERE kd.document_id=?
            """,
            (document_id,),
        )
    )
    original_imported_count = int(
        db.scalar("SELECT imported_count FROM imports WHERE id=?", (str(imported["id"]),))
    )

    with pytest.raises(ImportActivationError) as exc_info:
        compensate_failed_import_activation(
            db,
            actor_scope=_actor_scope(db, client_id),
            client_id=client_id,
            document_id=document_id,
            import_id=str(imported["id"]),
            reason="迟到的失败补偿不得覆盖已经成功的提交",
        )

    assert exc_info.value.code == "import_attempt_compensation_after_commit"
    assert tuple(
        db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
            (document_id,),
        )
    ) == ("active", 1)
    assert tuple(
        db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM v2_documents WHERE document_id=?",
            (document_id,),
        )
    ) == ("active", 1)
    assert tuple(
        db.fetchone(
            "SELECT lifecycle_status, vector_status FROM knowledge_documents WHERE document_id=?",
            (document_id,),
        )
    ) == ("current", "chunk_indexed")
    assert db.fetchone("SELECT status FROM source_registry WHERE source_id=?", (source_id,))["status"] == "active"
    assert int(db.scalar("SELECT COUNT(1) FROM v2_sections WHERE v2_document_id=?", (v2_document_id,))) == original_section_count
    assert int(db.scalar("SELECT COUNT(1) FROM v2_chunks WHERE v2_document_id=?", (v2_document_id,))) == original_chunk_count
    assert int(
        db.scalar(
            """
            SELECT COUNT(1) FROM knowledge_surrogates ks
            JOIN knowledge_documents kd ON kd.id=ks.knowledge_document_id
            WHERE kd.document_id=?
            """,
            (document_id,),
        )
    ) == original_surrogate_count
    assert int(db.scalar("SELECT imported_count FROM imports WHERE id=?", (str(imported["id"]),))) == original_imported_count
    assert db.fetchone(
        "SELECT state FROM import_activation_attempts WHERE import_id=? AND document_id=?",
        (str(imported["id"]), document_id),
    )["state"] == "committed"
    assert db.fetchone(
        "SELECT state FROM import_document_ownership WHERE import_id=? AND document_id=?",
        (str(imported["id"]), document_id),
    )["state"] == "committed"
    outbox_rows = db.fetchall(
        """
        SELECT branch, state, activation_generation, source_registry_id
          FROM document_activation_outbox
         WHERE import_id=? AND document_id=?
         ORDER BY branch
        """,
        (str(imported["id"]), document_id),
    )
    assert {str(row["branch"]) for row in outbox_rows} == set(DOCUMENT_ACTIVATION_LOCAL_BRANCHES)
    assert {str(row["state"]) for row in outbox_rows} == {"completed"}
    assert {int(row["activation_generation"]) for row in outbox_rows} == {1}
    assert {str(row["source_registry_id"]) for row in outbox_rows} == {source_id}

    # A queued import id is not ownership proof.  It cannot attach a fresh
    # preparing attempt to a document that another import already committed.
    fake_import_id = "imp_fake_ownership_claim"
    db.execute(
        """
        INSERT INTO imports(
            id, client_id, source_path, mode, status,
            imported_count, skipped_count, created_at
        ) VALUES(?, ?, ?, 'file', 'queued', 0, 0, ?)
        """,
        (fake_import_id, client_id, str(source), "2026-07-20T00:00:00+00:00"),
    )
    actor_scope = _actor_scope(db, client_id)
    with pytest.raises(ImportActivationAttemptError) as begin_exc:
        begin_import_activation_attempt(
            db,
            import_id=fake_import_id,
            client_id=client_id,
            document_id=document_id,
            organization_id=str(actor_scope["organization_id"]),
            sandbox_id=str(actor_scope["sandbox_id"]),
            actor_id=str(actor_scope["actor_id"]),
        )
    assert begin_exc.value.code == "import_attempt_ownership_missing"
    assert db.fetchone(
        "SELECT 1 FROM import_activation_attempts WHERE import_id=? AND document_id=?",
        (fake_import_id, document_id),
    ) is None

    with pytest.raises(ImportActivationError) as fake_exc:
        compensate_failed_import_activation(
            db,
            actor_scope=_actor_scope(db, client_id),
            client_id=client_id,
            document_id=document_id,
            import_id="imp_not_the_owner",
            reason="伪造批次不得取得补偿权",
        )
    assert fake_exc.value.code == "import_attempt_compensation_missing"
    assert db.fetchone("SELECT status FROM source_registry WHERE source_id=?", (source_id,))["status"] == "active"


def test_knowledge_status_waits_for_activation_outbox_before_completed(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "状态必须等待激活后分发")
    source = tmp_path / "status-outbox.md"
    source.write_text("# 状态门\n导入主任务结束后，发布分支未完成时不能向前台报告完成。", encoding="utf-8")
    imported = _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)

    completed_outbox_count = int(
        db.scalar(
            """
            SELECT COUNT(1)
              FROM document_activation_outbox
             WHERE import_id=? AND document_id=? AND state='completed'
            """,
            (str(imported["id"]), document_id),
        )
        or 0
    )
    assert completed_outbox_count > 0

    db.execute(
        """
        UPDATE document_activation_outbox
           SET state='pending', completed_at=NULL, started_at=NULL,
               lease_owner='', lease_expires_at=NULL
         WHERE import_id=? AND document_id=?
        """,
        (str(imported["id"]), document_id),
    )
    pending_status = client.get(f"/api/v1/clients/{client_id}/knowledge/status")
    assert pending_status.status_code == 200, pending_status.text
    pending_body = pending_status.json()
    assert pending_body["pendingJobs"] >= completed_outbox_count
    assert pending_body["lastJobStatus"] == "queued"

    db.execute(
        """
        UPDATE document_activation_outbox
           SET state='leased', lease_owner='status-test-worker',
               lease_expires_at='2999-01-01T00:00:00+00:00'
         WHERE import_id=? AND document_id=?
        """,
        (str(imported["id"]), document_id),
    )
    running_status = client.get(f"/api/v1/clients/{client_id}/knowledge/status")
    assert running_status.status_code == 200, running_status.text
    running_body = running_status.json()
    assert running_body["runningJobs"] >= completed_outbox_count
    assert running_body["lastJobStatus"] == "running"


def test_reading_preview_cannot_report_ready_from_parse_projection_alone(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "阅读预览复用最终权威")
    source = tmp_path / "preview.md"
    source.write_text("# 阅读预览\n解析完成不等于来源、版本和知识层已经有效。", encoding="utf-8")
    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    assert db.scalar(
        "SELECT COUNT(1) FROM v2_chunks WHERE v2_document_id=(SELECT id FROM v2_documents WHERE document_id=?)",
        (document_id,),
    ) > 0
    db.execute(
        "UPDATE knowledge_documents SET lifecycle_status='error', vector_status='failed' WHERE document_id=?",
        (document_id,),
    )

    response = client.get(
        f"/api/v1/clients/{client_id}/documents/{document_id}/reading-preview"
    )
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["parseStatus"] in {"ready", "partial_ready"}
    assert preview["activationState"] == "rejected"
    assert preview["availableForChat"] is False
    assert preview["readSummary"] == ""
    assert preview["keyHeadings"] == []
    assert "知识版本" in str(preview["activationReason"])


def test_reading_preview_pending_authority_hides_summary_and_headings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "阅读预览待提交门禁")
    source = tmp_path / "pending-preview.md"
    source.write_text("# 待提交标题\n尚未取得最终授权的摘要正文。", encoding="utf-8")
    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    document_id = _only_document_id(
        client.app.state.app_state.db,
        client_id,
        title=source.name,
    )

    from app.services import import_activation_authority

    def _pending_authority(*_args: object, **_kwargs: object) -> None:
        raise ImportActivationError("import_parse_not_ready", "资料仍在完成权威提交")

    monkeypatch.setattr(
        import_activation_authority,
        "require_committed_import_activation",
        _pending_authority,
    )
    response = client.get(
        f"/api/v1/clients/{client_id}/documents/{document_id}/reading-preview"
    )
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["activationState"] == "pending"
    assert preview["availableForChat"] is False
    assert preview["readSummary"] == ""
    assert preview["keyHeadings"] == []


def test_document_cleanup_cannot_erase_import_ownership_receipt(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "清理投影不能删除所有权凭证")
    db = client.app.state.app_state.db
    # The production bootstrap now creates the current ledger before serving.
    # Rebuild an isolated legacy shape here so this migration regression still
    # exercises the old documents -> ownership cascade.
    db.execute("DROP TABLE IF EXISTS import_document_ownership")
    db.execute(
        """
        CREATE TABLE import_document_ownership (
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
            FOREIGN KEY(import_id) REFERENCES imports(id) ON DELETE CASCADE,
            FOREIGN KEY(document_id) REFERENCES documents(id) ON DELETE CASCADE
        )
        """
    )
    ensure_import_activation_attempt_schema(db)
    import_id = "imp_cleanup_ownership"
    document_id = "doc_cleanup_ownership"
    staged_path = str(tmp_path / "queued.md")
    db.execute(
        """
        INSERT INTO imports(
            id, client_id, source_path, mode, status,
            imported_count, skipped_count, created_at
        ) VALUES(?, ?, ?, 'file', 'queued', 0, 0, ?)
        """,
        (import_id, client_id, staged_path, "2026-07-20T00:00:00+00:00"),
    )
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at
        ) VALUES(?, ?, 'queued.md', ?, 'md', 'file', '', '[]', ?)
        """,
        (document_id, client_id, staged_path, "2026-07-20T00:00:00+00:00"),
    )
    register_import_document_ownership(
        db,
        import_id=import_id,
        client_id=client_id,
        document_id=document_id,
        staged_path=staged_path,
        original_path=staged_path,
        content_hash="hash-cleanup-ownership",
    )
    actor_scope = _actor_scope(db, client_id)
    begin_import_activation_attempt(
        db,
        import_id=import_id,
        client_id=client_id,
        document_id=document_id,
        organization_id=str(actor_scope["organization_id"]),
        sandbox_id=str(actor_scope["sandbox_id"]),
        actor_id=str(actor_scope["actor_id"]),
    )

    # Dedup/parse-failure cleanup may delete the business placeholder, but the
    # immutable import ownership ledger must survive to close the attempt.
    db.execute("DELETE FROM documents WHERE id=?", (document_id,))
    mark_import_activation_attempt_skipped(
        db,
        import_id=import_id,
        document_id=document_id,
        reason="test_projection_cleanup",
    )
    assert db.fetchone(
        "SELECT state FROM import_activation_attempts WHERE import_id=? AND document_id=?",
        (import_id, document_id),
    )["state"] == "skipped"
    assert db.fetchone(
        "SELECT state FROM import_document_ownership WHERE import_id=? AND document_id=?",
        (import_id, document_id),
    )["state"] == "skipped"


def test_revoke_cancels_pending_and_leased_post_activation_work(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "撤销必须关闭激活后分发")
    source = tmp_path / "outbox-revoke.md"
    source.write_text("# 激活后分发\n撤销后，迟到的派生结果不能发布。", encoding="utf-8")
    imported = _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    # Recreate the narrow crash window after activation committed but before
    # every durable branch was drained.  Lifecycle revocation must cancel both
    # unclaimed and already leased work in that window.
    db.execute(
        """
        UPDATE document_activation_outbox
           SET state='pending', completed_at=NULL, next_attempt_at=NULL,
               lease_owner='', lease_expires_at=NULL
         WHERE import_id=? AND document_id=?
        """,
        (str(imported["id"]), document_id),
    )
    leased_row = db.fetchone(
        """
        SELECT outbox_id FROM document_activation_outbox
         WHERE import_id=? AND document_id=? AND state='pending'
         ORDER BY branch_order LIMIT 1
        """,
        (str(imported["id"]), document_id),
    )
    assert leased_row is not None
    claim = claim_document_activation_outbox(
        db,
        outbox_id=str(leased_row["outbox_id"]),
        lease_owner="test-worker",
    )
    assert claim is not None
    checkpoint = {
        "sourceRegistryId": claim.source_registry_id,
        "sourceLifecycleVersion": claim.source_lifecycle_version,
        "sourceContentHash": claim.source_content_hash,
        "clientId": claim.client_id,
        "documentId": claim.document_id,
        "v2DocumentId": claim.v2_document_id,
        "knowledgeDocumentId": claim.knowledge_document_id,
    }
    assert_checkpoint_source_still_authorized(db, checkpoint)
    now = "2026-07-20T00:00:00+00:00"
    db.execute(
        """
        INSERT INTO knowledge_jobs(
            id, client_id, sandbox_id, job_type, status, payload_json,
            total_items, processed_items, last_error, created_at, updated_at
        ) VALUES(?, ?, ?, 'data_center_broadcast_fixture_v1', 'pending', ?, 1, 0, '', ?, ?)
        """,
        (
            f"dcb_fixture_{document_id}",
            client_id,
            claim.sandbox_id or None,
            json.dumps({"transport": {"checkpoint": checkpoint}}, ensure_ascii=False),
            now,
            now,
        ),
    )

    deleted = client.delete(f"/api/v1/clients/{client_id}/documents/{document_id}")
    assert deleted.status_code == 200, deleted.text
    states = db.fetchall(
        "SELECT state FROM document_activation_outbox WHERE import_id=? AND document_id=?",
        (str(imported["id"]), document_id),
    )
    assert len(states) == len(DOCUMENT_ACTIVATION_LOCAL_BRANCHES)
    assert {str(row["state"]) for row in states} == {"cancelled"}
    assert db.fetchone(
        "SELECT status FROM knowledge_jobs WHERE id=?",
        (f"dcb_fixture_{document_id}",),
    )["status"] == "canceled"
    with pytest.raises(PermissionError):
        assert_checkpoint_source_still_authorized(db, checkpoint)
    assert complete_document_activation_outbox(db, claim) is False


def test_revoked_same_file_reimport_is_not_reported_as_success(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "撤销后同内容重导合同")
    source = tmp_path / "source.md"
    source.write_text("# 示例仁慈资料\n同一份内容不能在撤销后假装成功入库。", encoding="utf-8")

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)

    deleted = client.delete(f"/api/v1/clients/{client_id}/documents/{document_id}")
    assert deleted.status_code == 200, deleted.text

    reimported = _import_one(client, client_id, source)

    assert reimported["status"] == "failed"
    assert reimported["importedCount"] == 0
    assert reimported["skippedCount"] == 1
    assert db.scalar(
        "SELECT COUNT(1) FROM documents WHERE client_id = ? AND title = ?",
        (client_id, source.name),
    ) == 1


def test_revoked_same_path_changed_file_creates_active_successor_version(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "撤销后新内容重导合同")
    source = tmp_path / "source.md"
    source.write_text("# 示例仁慈资料\n第一版内容。", encoding="utf-8")

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    first_document_id = _only_document_id(db, client_id, title=source.name)

    deleted = client.delete(f"/api/v1/clients/{client_id}/documents/{first_document_id}")
    assert deleted.status_code == 200, deleted.text
    source.write_text("# 示例仁慈资料\n第二版内容，必须成为新的 active 版本。", encoding="utf-8")

    reimported = _import_one(client, client_id, source)
    assert reimported["status"] == "queued"
    assert reimported["importedCount"] == 0
    assert reimported["queuedCount"] == 1
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    import_row = db.fetchone(
        "SELECT status, imported_count, skipped_count, version_upgrade_count FROM imports WHERE id = ?",
        (reimported["id"],),
    )
    assert tuple(import_row) == ("completed", 1, 0, 1)

    rows = db.fetchall(
        """
        SELECT d.id, d.lifecycle_status, d.is_searchable, kd.lifecycle_status AS kd_status,
               kd.version_number, sr.status AS source_status, sr.prev_version_id
          FROM documents d
          JOIN knowledge_documents kd ON kd.document_id = d.id
          JOIN source_registry sr ON sr.raw_reference = ('v2doc_' || d.id)
         WHERE d.client_id = ? AND d.title = ?
         ORDER BY kd.version_number
        """,
        (client_id, source.name),
    )
    assert len(rows) == 2
    assert (str(rows[0]["lifecycle_status"]), str(rows[0]["kd_status"])) == (
        "revoked",
        "superseded",
    )
    assert (str(rows[1]["lifecycle_status"]), str(rows[1]["kd_status"])) == (
        "active",
        "current",
    )
    assert int(rows[1]["is_searchable"]) == 1
    assert str(rows[1]["source_status"]) == "active"
    assert str(rows[1]["prev_version_id"] or "")

    status_response = client.get(f"/api/v1/clients/{client_id}/knowledge/status")
    assert status_response.status_code == 200, status_response.text
    assert status_response.json()["lastJobStatus"] == "completed"

    progress_response = client.get(f"/api/v1/clients/{client_id}/knowledge/progress")
    assert progress_response.status_code == 200, progress_response.text
    assert all(
        item["jobType"] != "import_batch_derivation_root_v1"
        for item in progress_response.json()["knowledgeJobs"]
    )

    workspace = client.get(f"/api/v1/clients/{client_id}/workspace")
    assert workspace.status_code == 200, workspace.text
    visible_document_ids = {
        str(item["documentId"]) for item in workspace.json().get("documentCards", [])
    }
    assert str(rows[1]["id"]) in visible_document_ids
    assert first_document_id not in visible_document_ids

    readiness_response = client.get(
        f"/api/v1/clients/{client_id}/workspace/data-center-readiness"
    )
    assert readiness_response.status_code == 200, readiness_response.text
    readiness = readiness_response.json()
    assert all(
        item["jobType"] != "import_batch_derivation_root_v1"
        for item in readiness["recentJobs"]
    )
    internal_root_ids = {
        str(row["id"])
        for row in db.fetchall(
            "SELECT id FROM knowledge_jobs WHERE job_type=?",
            ("import_batch_derivation_root_v1",),
        )
    }
    assert internal_root_ids
    assert internal_root_ids.isdisjoint(
        {str(item["jobId"]) for item in readiness["jobs"]["latestJobEvents"]}
    )


def test_failed_active_version_upgrade_keeps_predecessor_queryable(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "新版本失败保留旧版本合同")
    source = tmp_path / "active-version.md"
    source.write_text("# 第一版\n旧版本必须持续可用。", encoding="utf-8")

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    first_document_id = _only_document_id(db, client_id, title=source.name)
    first_source = _active_source_row_for_document(db, first_document_id)

    def reject_final_activation(*_args, **_kwargs):
        raise ImportActivationError(
            "test_final_activation_rejected",
            "注入最终激活失败",
        )

    monkeypatch.setattr(
        "app.services.import_activation_authority.require_committed_import_activation",
        reject_final_activation,
    )
    source.write_text("# 第二版\n这份新内容必须在失败时完全关闭。", encoding="utf-8")
    queued = _import_one(client, client_id, source)
    assert queued["status"] == "queued"
    settled = _wait_for_import_terminal(db, str(queued["id"]))
    assert settled == {"status": "failed", "imported_count": 0, "skipped_count": 0}

    predecessor = db.fetchone(
        """
        SELECT d.lifecycle_status, d.is_searchable,
               kd.lifecycle_status AS knowledge_status,
               sr.status AS source_status
          FROM documents d
          JOIN knowledge_documents kd ON kd.document_id=d.id
          JOIN source_registry sr ON sr.raw_reference=('v2doc_' || d.id)
         WHERE d.id=? AND sr.source_id=?
        """,
        (first_document_id, str(first_source["source_id"])),
    )
    assert predecessor is not None
    assert tuple(predecessor) == ("active", 1, "current", "active")

    successor = db.fetchone(
        """
        SELECT d.lifecycle_status, d.is_searchable,
               kd.lifecycle_status AS knowledge_status,
               sr.status AS source_status
          FROM documents d
          JOIN knowledge_documents kd ON kd.document_id=d.id
          JOIN source_registry sr ON sr.raw_reference=('v2doc_' || d.id)
         WHERE d.client_id=? AND d.title=? AND d.id<>?
         ORDER BY d.created_at DESC LIMIT 1
        """,
        (client_id, source.name, first_document_id),
    )
    assert successor is not None
    assert tuple(successor) == ("error", 0, "error", "revoked")
    successor_document = db.fetchone(
        "SELECT id FROM documents WHERE client_id=? AND title=? AND id<>? ORDER BY created_at DESC LIMIT 1",
        (client_id, source.name, first_document_id),
    )
    assert successor_document is not None
    successor_document_id = str(successor_document["id"])
    assert db.fetchone(
        "SELECT state FROM import_activation_attempts WHERE import_id=? AND document_id=?",
        (str(queued["id"]), successor_document_id),
    )["state"] == "compensated"
    assert int(
        db.scalar(
            "SELECT COUNT(1) FROM document_activation_outbox WHERE import_id=? AND document_id=?",
            (str(queued["id"]), successor_document_id),
        )
        or 0
    ) == 0
    successor_v2_id = str(
        db.fetchone("SELECT id FROM v2_documents WHERE document_id=?", (successor_document_id,))["id"]
    )
    assert int(db.scalar("SELECT COUNT(1) FROM v2_sections WHERE v2_document_id=?", (successor_v2_id,))) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM v2_chunks WHERE v2_document_id=?", (successor_v2_id,))) == 0

    # A 批次失败并完成补偿后，B 批次可以提交新的有效版本；A 的迟到补偿
    # 永远不能穿透自己的终态去删除 B 的数据。
    monkeypatch.undo()
    source.write_text("# 第三版\n失败批次之后的新提交必须持续可用。", encoding="utf-8")
    later = _import_one(client, client_id, source)
    later_settled = _wait_for_import_terminal(db, str(later["id"]))
    assert later_settled["status"] == "completed"
    assert int(later_settled["imported_count"]) == 1
    later_document = db.fetchone(
        """
        SELECT d.id, d.lifecycle_status, d.is_searchable, kd.lifecycle_status AS knowledge_status
          FROM documents d
          JOIN knowledge_documents kd ON kd.document_id=d.id
         WHERE d.client_id=? AND d.title=? AND d.lifecycle_status='active'
         ORDER BY d.created_at DESC LIMIT 1
        """,
        (client_id, source.name),
    )
    assert later_document is not None
    assert tuple(later_document)[1:] == ("active", 1, "current")

    with pytest.raises(ImportActivationError) as stale_exc:
        compensate_failed_import_activation(
            db,
            actor_scope=_actor_scope(db, client_id),
            client_id=client_id,
            document_id=successor_document_id,
            import_id=str(queued["id"]),
            reason="A 的迟到补偿不得影响 B",
        )
    assert stale_exc.value.code == "import_attempt_compensation_terminal"
    assert tuple(
        db.fetchone(
            """
            SELECT d.lifecycle_status, d.is_searchable, kd.lifecycle_status
              FROM documents d JOIN knowledge_documents kd ON kd.document_id=d.id
             WHERE d.id=?
            """,
            (str(later_document["id"]),),
        )
    ) == ("active", 1, "current")


def test_client_dna_generation_uses_current_workbench_documents(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "DNA候选生成继承工作台资料")
    source = tmp_path / "source.md"
    source.write_text(
        "# 示例仁慈基金会心桥计划\n"
        "试点周期为6个月。预算上限30万元以内。"
        "下周三需要准备会谈提纲和理事会汇报材料。"
        "关键人物包括秘书长、项目主任、外部顾问。",
        encoding="utf-8",
    )

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"

    def _structured(*_args, **_kwargs) -> AiStructuredResponse:
        return AiStructuredResponse(
            judgment="心桥计划已有基础项目资料。",
            content="## 心桥计划\n\n试点周期6个月，预算上限30万元以内。",
            analysis="继续补充执行排期。",
            actions=source.name,
            timeline="下周三前补齐材料。",
        )

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_fast_structured", _structured)

    response = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert response.status_code == 200, response.text
    assert _wait_for_generated_client_dna(client, client_id) >= 1
    status = _wait_for_knowledge(client, client_id)
    assert "还没有可用于生成候选文档的资料" not in str(status.get("lastJobError") or "")
    assert "Projection sources are no longer authorized" not in str(status.get("lastJobError") or "")
    assert client.app.state.app_state.db.scalar(
        """
        SELECT COUNT(1)
        FROM derived_projection_source_dependencies
        WHERE projection_type = 'client_dna_document'
          AND client_id = ?
          AND dependency_type = 'source_registry'
        """,
        (client_id,),
    ) >= 1


def test_client_dna_generation_canonicalizes_duplicate_active_source_receipts(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "DNA候选生成收束重复来源")
    source = tmp_path / "source.md"
    source.write_text(
        "# 示例仁慈基金会心桥计划\n"
        "心桥计划需要形成长期陪伴节奏，包含月度沟通、周复盘和关键议题追踪。",
        encoding="utf-8",
    )

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    source_row = _active_source_row_for_document(db, document_id)
    duplicate_source_id = "src_duplicate_client_dna_candidate"
    _duplicate_source_registry_row(db, source_row, source_id=duplicate_source_id)

    def _structured(*_args, **_kwargs) -> AiStructuredResponse:
        return AiStructuredResponse(
            judgment="心桥计划已有可生成候选稿的资料。",
            content="## 心桥计划\n\n围绕月度沟通、周复盘和关键议题追踪建立陪伴节奏。",
            analysis="继续补充关键人物分工。",
            actions=source.name,
            timeline="需要继续补齐人物分工。",
        )

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_fast_structured", _structured)

    response = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert response.status_code == 200, response.text
    assert _wait_for_generated_client_dna(client, client_id) >= 1
    status = _wait_for_knowledge(client, client_id)
    assert "source_lineage_ambiguous" not in str(status.get("lastJobError") or "")
    assert "Projection sources are no longer authorized" not in str(status.get("lastJobError") or "")
    dependencies = _generated_client_dna_source_dependencies(db, client_id)
    assert len(dependencies) == 1
    assert dependencies <= {str(source_row["source_id"]), duplicate_source_id}


def test_client_dna_generation_uses_primary_file_source_when_fact_sources_share_v2doc(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "DNA候选生成排除事实片段来源")
    source = tmp_path / "source.md"
    source.write_text(
        "# 示例仁慈基金会心桥计划\n"
        "原始文件主来源说明：项目要把周复盘、行动反馈和长期故事线连接起来。",
        encoding="utf-8",
    )

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    source_row = _active_source_row_for_document(db, document_id)
    raw_reference = str(source_row["raw_reference"])
    fact_source_ids = {
        "src_fact_fragment_a",
        "src_fact_fragment_b",
    }
    for index, fact_source_id in enumerate(sorted(fact_source_ids), start=1):
        _duplicate_source_registry_row(
            db,
            source_row,
            source_id=fact_source_id,
            source_type="client_internal_doc",
            source_channel="smart_file_import",
            source_owner=f"deepread_fact_{index}",
            source_role="client_internal",
            visibility_scope="org",
            content_hash=f"fact_hash_{index}",
            raw_reference=raw_reference,
        )

    def _structured(*_args, **_kwargs) -> AiStructuredResponse:
        return AiStructuredResponse(
            judgment="候选稿必须绑定原始文件主来源。",
            content="## 心桥计划\n\n周复盘、行动反馈和长期故事线来自原始文件主来源。",
            analysis="继续补充指标。",
            actions=source.name,
            timeline="继续补充指标。",
        )

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_fast_structured", _structured)

    response = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert response.status_code == 200, response.text
    assert _wait_for_generated_client_dna(client, client_id) >= 1
    status = _wait_for_knowledge(client, client_id)
    assert "同一资料来源存在多张有效通行证" not in str(status.get("lastJobError") or "")
    dependencies = _generated_client_dna_source_dependencies(db, client_id)
    assert str(source_row["source_id"]) in dependencies
    assert dependencies.isdisjoint(fact_source_ids)


def test_document_read_gate_uses_judgment_source_for_judgment_document(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "判断文档读取选择判断主来源")
    source = tmp_path / "client_overview.md"
    source.write_text(
        "# 示例仁慈基金会客户判断\n"
        "这是一份由系统沉淀出的客户概览判断文档，不应回退成普通原始文件来源。",
        encoding="utf-8",
    )

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    source_row = _active_source_row_for_document(db, document_id)
    raw_reference = str(source_row["raw_reference"])
    db.execute(
        """
        UPDATE v2_documents
           SET source_entity_type = 'judgment_version',
               source_entity_id = 'judgment_test_version',
               kind = 'judgment_doc'
         WHERE document_id = ?
        """,
        (document_id,),
    )
    _duplicate_source_registry_row(
        db,
        source_row,
        source_id="src_judgment_main",
        source_type="ai_inference",
        source_channel="canonical_judgment_doc",
        source_role="generated",
        content_hash="judgment_main_hash",
        raw_reference=raw_reference,
    )
    _duplicate_source_registry_row(
        db,
        source_row,
        source_id="src_judgment_fact_fragment",
        source_type="client_internal_doc",
        source_channel="smart_file_import",
        source_owner="deepread_fact_judgment",
        source_role="client_internal",
        visibility_scope="org",
        content_hash="judgment_fact_hash",
        raw_reference=raw_reference,
    )

    actor_scope = {
        "actor_id": "system:test",
        "organization_id": "",
        "sandbox_id": "sbx_local_default",
        "client_id": client_id,
    }
    targets = resolve_document_source_targets(
        db,
        actor_scope=actor_scope,
        document_id=document_id,
    )
    target_ids_before = {target.source_id for target in targets}
    assert str(source_row["source_id"]) in target_ids_before
    assert "src_judgment_main" in target_ids_before
    assert "src_judgment_fact_fragment" in target_ids_before

    targets = tuple(canonicalize_source_targets(db, targets))
    target_ids_after = {target.source_id for target in targets}
    assert target_ids_after == {"src_judgment_main"}
    versions = load_authorized_active_source_versions(
        db,
        actor_scope=actor_scope,
        source_ids=[target.source_id for target in targets],
    )
    assert set(versions) == {"src_judgment_main"}


def test_document_read_gate_fails_closed_for_conflicting_primary_file_sources(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "DNA候选生成拒绝跨版本主来源")
    source = tmp_path / "source.md"
    source.write_text(
        "# 示例仁慈基金会心桥计划\n"
        "这份原始文件不能被另一个不同哈希的原始文件通行证静默覆盖。",
        encoding="utf-8",
    )

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    source_row = _active_source_row_for_document(db, document_id)
    _duplicate_source_registry_row(
        db,
        source_row,
        source_id="src_conflicting_primary_file",
        source_type="file_import",
        source_channel="local_workspace",
        source_role="file",
        content_hash="different_primary_file_hash",
        version_id=str(source_row.get("version_id") or "v1"),
    )

    actor_scope = {
        "actor_id": "system:test",
        "organization_id": "",
        "sandbox_id": "sbx_local_default",
        "client_id": client_id,
    }
    targets = resolve_document_source_targets(
        db,
        actor_scope=actor_scope,
        document_id=document_id,
    )
    targets = tuple(canonicalize_source_targets(db, targets))
    target_ids = {target.source_id for target in targets}
    assert str(source_row["source_id"]) in target_ids
    assert "src_conflicting_primary_file" in target_ids

    with pytest.raises(SourceLifecycleError) as exc:
        load_authorized_active_source_versions(
            db,
            actor_scope=actor_scope,
            source_ids=[target.source_id for target in targets],
        )

    assert exc.value.code == "source_lineage_ambiguous"


def test_document_read_gate_uses_canonical_judgment_source_for_judgment_document(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "判断文档选择系统判断主来源")
    source = tmp_path / "client_overview.md"
    source.write_text(
        "# 示例仁慈基金会客户总览\n"
        "这是一份由系统判断稿承载的客户背景，不应让原始文件或事实片段抢占主来源。",
        encoding="utf-8",
    )

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    source_row = _active_source_row_for_document(db, document_id)
    raw_reference = str(source_row["raw_reference"])
    db.execute(
        """
        UPDATE v2_documents
           SET canonical_kind = 'raw_file',
               origin_type = 'file_import',
               source_entity_type = 'judgment_version',
               source_entity_id = 'judgment_test_version',
               kind = 'judgment_doc'
         WHERE id = ?
        """,
        (raw_reference,),
    )
    _duplicate_source_registry_row(
        db,
        source_row,
        source_id="src_canonical_judgment_main",
        source_type="ai_inference",
        source_channel="canonical_judgment_doc",
        source_role="generated",
        content_hash="canonical_judgment_hash",
        raw_reference=raw_reference,
    )
    _duplicate_source_registry_row(
        db,
        source_row,
        source_id="src_judgment_fact_fragment",
        source_type="client_internal_doc",
        source_channel="smart_file_import",
        source_owner="deepread_fact_judgment",
        source_role="client_internal",
        visibility_scope="org",
        content_hash="judgment_fact_hash",
        raw_reference=raw_reference,
    )

    actor_scope = {
        "actor_id": "system:test",
        "organization_id": "",
        "sandbox_id": "sbx_local_default",
        "client_id": client_id,
    }
    targets = resolve_document_source_targets(
        db,
        actor_scope=actor_scope,
        document_id=document_id,
    )
    targets = tuple(canonicalize_source_targets(db, targets))
    assert [target.source_id for target in targets] == ["src_canonical_judgment_main"]
    versions = load_authorized_active_source_versions(
        db,
        actor_scope=actor_scope,
        source_ids=[target.source_id for target in targets],
    )
    assert versions == {
        "src_canonical_judgment_main": int(source_row["lifecycle_version"])
    }


def test_client_dna_generation_excludes_revoked_source_projection_dependencies(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "DNA候选生成排除撤销来源")
    active_source = tmp_path / "active.md"
    revoked_source = tmp_path / "revoked.md"
    active_source.write_text(
        "# 示例仁慈基金会心桥计划\n"
        "有效资料：项目需要在每周形成复盘，并把关键事项沉淀为后续行动。",
        encoding="utf-8",
    )
    revoked_source.write_text(
        "# 示例仁慈基金会心桥计划\n"
        "已撤销资料：这条信息不得进入候选稿的来源依赖。",
        encoding="utf-8",
    )

    _import_one(client, client_id, active_source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    _import_one(client, client_id, revoked_source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    active_document_id = _only_document_id(db, client_id, title=active_source.name)
    revoked_document_id = _only_document_id(db, client_id, title=revoked_source.name)
    active_source_id = str(_active_source_row_for_document(db, active_document_id)["source_id"])
    revoked_source_id = str(_active_source_row_for_document(db, revoked_document_id)["source_id"])
    db.execute(
        """
        UPDATE source_registry
           SET status = 'revoked',
               lifecycle_version = COALESCE(lifecycle_version, 0) + 1,
               updated_at = '2026-07-20T00:00:00+00:00'
         WHERE source_id = ?
        """,
        (revoked_source_id,),
    )

    def _structured(*_args, **_kwargs) -> AiStructuredResponse:
        return AiStructuredResponse(
            judgment="心桥计划只应使用仍然有效的资料。",
            content="## 心桥计划\n\n每周复盘和关键事项沉淀来自当前有效资料。",
            analysis="继续补充执行人。",
            actions=active_source.name,
            timeline="继续补充执行人后可升级。",
        )

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_fast_structured", _structured)

    response = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert response.status_code == 200, response.text
    assert _wait_for_generated_client_dna(client, client_id) >= 1
    status = _wait_for_knowledge(client, client_id)
    assert "Projection sources are no longer authorized" not in str(status.get("lastJobError") or "")
    dependencies = _generated_client_dna_source_dependencies(db, client_id)
    assert active_source_id in dependencies
    assert revoked_source_id not in dependencies


def test_reading_preview_rejects_revoked_document(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "阅读预览继承撤销权威")
    source = tmp_path / "source.md"
    source.write_text(
        "# 示例仁慈基金会心桥计划\n"
        "这份资料删除后，阅读预览不能继续暴露摘要，也不能继续声明可用于聊天。",
        encoding="utf-8",
    )

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)

    preview = client.get(f"/api/v1/clients/{client_id}/documents/{document_id}/reading-preview")
    assert preview.status_code == 200, preview.text
    assert preview.json()["availableForChat"] is True

    deleted = client.delete(f"/api/v1/clients/{client_id}/documents/{document_id}")
    assert deleted.status_code == 200, deleted.text

    revoked_preview = client.get(f"/api/v1/clients/{client_id}/documents/{document_id}/reading-preview")
    assert revoked_preview.status_code == 404

    restored = client.post(
        f"/api/v1/clients/{client_id}/documents/{document_id}/restore",
        json={"revokeCommandId": deleted.json()["lifecycleCommandId"]},
        headers={"Idempotency-Key": f"test-restore-reading-preview-{document_id}"},
    )
    assert restored.status_code == 200, restored.text

    restored_preview = client.get(f"/api/v1/clients/{client_id}/documents/{document_id}/reading-preview")
    assert restored_preview.status_code == 200, restored_preview.text
    assert restored_preview.json()["availableForChat"] is True

    # An active flag alone must never wash out an incomplete restore receipt.
    # This simulates a damaged/tampered effect ledger in the isolated fixture.
    db.execute(
        "UPDATE source_lifecycle_effects SET state='pending' WHERE command_id=?",
        (restored.json()["lifecycleCommandId"],),
    )
    unproven_restore = client.get(
        f"/api/v1/clients/{client_id}/documents/{document_id}/reading-preview"
    )
    assert unproven_restore.status_code == 200, unproven_restore.text
    assert unproven_restore.json()["availableForChat"] is False
    assert unproven_restore.json()["activationState"] == "rejected"


def test_restore_rebuilds_semantic_generation_and_reopens_exact_document(
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "恢复后语义代际重建")
    source = tmp_path / "semantic-restore.md"
    source.write_text(
        "# 示例仁慈基金会心桥计划\n恢复以后，语义检索必须基于同一份稳定编号重新开放。",
        encoding="utf-8",
    )

    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    scope_row = db.fetchone(
        """
        SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
          FROM clients c JOIN sandboxes s ON s.id=c.sandbox_id
         WHERE c.id=?
        """,
        (client_id,),
    )
    actor_scope = {
        "actor_id": "test:semantic-restore",
        "organization_id": str(scope_row["organization_id"] or ""),
        "sandbox_id": str(scope_row["sandbox_id"] or ""),
        "client_id": client_id,
    }

    def wait_for_semantic_receipt() -> int:
        deadline = time.time() + 8.0
        last_error = ""
        while time.time() < deadline:
            try:
                receipt = require_active_queryable_document(
                    db,
                    actor_scope=actor_scope,
                    client_id=client_id,
                    document_id=document_id,
                    require_semantic=True,
                )
                return receipt.semantic_generation
            except ActiveQueryableError as exc:
                last_error = exc.code
                time.sleep(0.1)
        pytest.fail(f"semantic receipt did not become ready: {last_error}")

    assert wait_for_semantic_receipt() > 0
    deleted = client.delete(
        f"/api/v1/clients/{client_id}/documents/{document_id}"
    )
    assert deleted.status_code == 200, deleted.text
    assert str(deleted.json()["vectorProjectionJobId"]).startswith("vpj_")

    restored = client.post(
        f"/api/v1/clients/{client_id}/documents/{document_id}/restore",
        json={"revokeCommandId": deleted.json()["lifecycleCommandId"]},
        headers={"Idempotency-Key": f"semantic-restore-{document_id}"},
    )
    assert restored.status_code == 200, restored.text
    restored_generation = int(restored.json()["vectorProjectionGeneration"])
    assert restored_generation > int(deleted.json()["vectorProjectionGeneration"])
    assert wait_for_semantic_receipt() >= restored_generation
