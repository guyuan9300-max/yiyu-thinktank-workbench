from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.db import Database
from app.services import import_batch_derivation as batch
from app.services import document_activation_publisher as publisher
from app.services.knowledge_base import fetch_recent_knowledge_jobs
from app.services.document_activation_outbox import (
    DOCUMENT_ACTIVATION_BATCH_BRANCHES,
    DOCUMENT_ACTIVATION_BRANCHES,
    DOCUMENT_ACTIVATION_LOCAL_BRANCHES,
    DocumentActivationOutboxClaim,
    claim_document_activation_outbox,
    claim_next_document_activation_outbox,
    ensure_document_activation_outbox_schema,
)


NOW = "2026-07-21T00:00:00+00:00"


def _seed_batch(
    db: Database,
    *,
    document_count: int = 2,
    import_status: str = "completed",
    searchable: bool = True,
    outbox_state_overrides: dict[tuple[int, str], str] | None = None,
) -> None:
    batch.ensure_schema(db)
    ensure_document_activation_outbox_schema(db)
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, identity_state,
            created_at, updated_at
        ) VALUES('sandbox-a', 'organization', 'A', 'active', 'org-a',
                 'verified', ?, ?)
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES('client-a', 'sandbox-a', 'A', '', '', '', '', 'active', ?, ?)
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO imports(
            id, client_id, source_path, mode, status, imported_count,
            skipped_count, created_at
        ) VALUES('import-a', 'client-a', '/staging/import-a', 'folder', ?, ?, 0, ?)
        """,
        (import_status, document_count, NOW),
    )
    for number in range(1, document_count + 1):
        doc_id = f"doc-{number}"
        v2_id = f"v2doc-{number}"
        kd_id = f"kd-{number}"
        source_id = f"source-{number}"
        db.execute(
            """
            INSERT INTO documents(
                id, client_id, title, path, original_source_path, kind, source,
                excerpt, tags_json, created_at, organization_id,
                lifecycle_status, is_searchable, content_search_eligible,
                content_search_reason, document_family_id
            ) VALUES(?, 'client-a', ?, ?, ?, 'docx', 'import', '', '[]', ?,
                     'org-a', 'active', ?, 1, 'eligible', ?)
            """,
            (
                doc_id,
                f"资料 {number}",
                f"/workspace/{doc_id}.docx",
                f"/staging/{doc_id}.docx",
                NOW,
                1 if searchable else 0,
                f"family-{number}",
            ),
        )
        db.execute(
            """
            INSERT INTO v2_documents(
                id, client_id, document_id, original_path, managed_path,
                file_name, kind, parse_status, preview_text, doc_index_text,
                content_hash, markdown_content, section_count, chunk_count,
                imported_at, updated_at, organization_id, lifecycle_status,
                is_searchable, content_search_eligible, content_search_reason,
                document_family_id
            ) VALUES(?, 'client-a', ?, ?, ?, ?, 'docx', 'ready', '正文', '正文',
                     ?, '# 正文', 1, 1, ?, ?, 'org-a', 'active', ?, 1,
                     'eligible', ?)
            """,
            (
                v2_id,
                doc_id,
                f"/staging/{doc_id}.docx",
                f"/workspace/{doc_id}.docx",
                f"{doc_id}.docx",
                f"content-hash-{number}",
                NOW,
                NOW,
                1 if searchable else 0,
                f"family-{number}",
            ),
        )
        db.execute(
            """
            INSERT INTO v2_sections(
                id, v2_document_id, section_index, title, content,
                searchable_text, char_count, created_at
            ) VALUES(?, ?, 0, '正文', '正文内容', '正文内容', 4, ?)
            """,
            (f"section-{number}", v2_id, NOW),
        )
        db.execute(
            """
            INSERT INTO v2_chunks(
                id, v2_document_id, v2_section_id, chunk_index, section_label,
                content, searchable_text, char_count, created_at
            ) VALUES(?, ?, ?, 0, '正文', '正文内容', '正文内容', 4, ?)
            """,
            (f"chunk-{number}", v2_id, f"section-{number}", NOW),
        )
        db.execute(
            """
            INSERT INTO knowledge_documents(
                id, client_id, import_batch_id, document_id, doc_uid,
                original_path, kind, primary_category, secondary_category,
                vector_status, binary_hash, normalized_hash, created_at,
                updated_at, lifecycle_status, version_chain_id, version_number
            ) VALUES(?, 'client-a', 'import-a', ?, ?, ?, 'docx', '项目资料',
                     '正文', 'chunk_indexed', ?, ?, ?, ?, 'current', ?, 1)
            """,
            (
                kd_id,
                doc_id,
                f"uid-{number}",
                f"/workspace/{doc_id}.docx",
                f"content-hash-{number}",
                f"content-hash-{number}",
                NOW,
                NOW,
                kd_id,
            ),
        )
        db.execute(
            """
            INSERT INTO source_registry(
                source_id, source_type, source_channel, source_owner, client_id,
                org_id, sandbox_id, capture_time, visibility_scope, content_hash,
                version_id, raw_reference, status, lifecycle_version,
                created_at, updated_at
            ) VALUES(?, 'file_import', 'smart_import', 'tester', 'client-a',
                     'org-a', 'sandbox-a', ?, 'client', ?, 'v1', ?, 'active', 1,
                     ?, ?)
            """,
            (source_id, NOW, f"source-content-{number}", v2_id, NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO import_activation_attempts(
                attempt_id, import_id, client_id, document_id,
                organization_id, sandbox_id, actor_id, generation, state,
                source_registry_id, v2_document_id, knowledge_document_id,
                source_content_hash, created_at, updated_at, committed_at
            ) VALUES(?, 'import-a', 'client-a', ?, 'org-a', 'sandbox-a',
                     'tester', 1, 'committed', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"attempt-{number}",
                doc_id,
                source_id,
                v2_id,
                kd_id,
                f"source-content-{number}",
                NOW,
                NOW,
                NOW,
            ),
        )
        for branch in DOCUMENT_ACTIVATION_LOCAL_BRANCHES:
            state = (outbox_state_overrides or {}).get((number, branch), "completed")
            completed_at = NOW if state == "completed" else None
            cancelled_at = NOW if state == "cancelled" else None
            db.execute(
                """
                INSERT INTO document_activation_outbox(
                    outbox_id, root_event_id, branch, branch_order,
                    attempt_id, activation_generation, import_id,
                    organization_id, sandbox_id, client_id, project_id,
                    document_id, v2_document_id, knowledge_document_id,
                    source_registry_id, source_content_hash,
                    source_lifecycle_version, payload_json, state,
                    created_at, completed_at, cancelled_at
                ) VALUES(?, ?, ?, ?, ?, 1, 'import-a', 'org-a', 'sandbox-a',
                         'client-a', '', ?, ?, ?, ?, ?, 1, '{}', ?, ?, ?, ?)
                """,
                (
                    f"outbox-{number}-{branch}",
                    f"root-{number}",
                    branch,
                    DOCUMENT_ACTIVATION_BRANCHES.index(branch),
                    f"attempt-{number}",
                    doc_id,
                    v2_id,
                    kd_id,
                    source_id,
                    f"source-content-{number}",
                    state,
                    NOW,
                    completed_at,
                    cancelled_at,
                ),
            )


def _register(db: Database, *, rule_version: str = "rules-v1") -> batch.ImportBatchDerivationRoot:
    return batch.register_import_batch_derivation_root(
        db,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        client_id="client-a",
        import_id="import-a",
        rule_version=rule_version,
    )


def _insert_legacy_batch_branch(
    db: Database,
    *,
    branch: str,
    state: str = "pending",
) -> str:
    outbox_id = f"legacy-{branch}"
    lease_owner = "legacy-worker" if state == "leased" else ""
    lease_expires_at = "2099-01-01T00:00:00+00:00" if state == "leased" else None
    db.execute(
        """
        INSERT INTO document_activation_outbox(
            outbox_id, root_event_id, branch, branch_order,
            attempt_id, activation_generation, import_id,
            organization_id, sandbox_id, client_id, project_id,
            document_id, v2_document_id, knowledge_document_id,
            source_registry_id, source_content_hash,
            source_lifecycle_version, payload_json, state,
            lease_owner, fencing_token, lease_expires_at, created_at
        ) VALUES(?, 'root-1', ?, ?, 'attempt-1', 1, 'import-a',
                 'org-a', 'sandbox-a', 'client-a', '', 'doc-1', 'v2doc-1',
                 'kd-1', 'source-1', 'source-content-1', 1, '{}', ?, ?, 1, ?, ?)
        """,
        (
            outbox_id,
            branch,
            DOCUMENT_ACTIVATION_BRANCHES.index(branch),
            state,
            lease_owner,
            lease_expires_at,
            NOW,
        ),
    )
    return outbox_id


def _legacy_batch_claim(branch: str) -> DocumentActivationOutboxClaim:
    return DocumentActivationOutboxClaim(
        outbox_id=f"legacy-{branch}",
        branch=branch,
        attempt_id="attempt-1",
        activation_generation=1,
        import_id="import-a",
        organization_id="org-a",
        sandbox_id="sandbox-a",
        client_id="client-a",
        project_id="",
        document_id="doc-1",
        v2_document_id="v2doc-1",
        knowledge_document_id="kd-1",
        source_registry_id="source-1",
        source_content_hash="source-content-1",
        source_lifecycle_version=1,
        lease_owner="legacy-worker",
        fencing_token=1,
        payload={},
    )


def test_registers_one_frozen_root_and_exact_replay_is_idempotent(tmp_path: Path) -> None:
    db = Database(tmp_path / "batch-root.db")
    _seed_batch(db)

    first = _register(db)
    second = _register(db)

    assert first == second
    assert first.status == "registered"
    assert first.document_count == 2
    assert len(first.sources) == 2
    assert db.scalar(
        "SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)
    ) == 1
    row = db.fetchone("SELECT * FROM knowledge_jobs WHERE id=?", (first.job_id,))
    payload = json.loads(str(row["payload_json"]))
    assert set(payload["identity"]) == {
        "organizationId",
        "sandboxId",
        "clientId",
        "importId",
        "sourceSetHash",
        "ruleVersion",
    }
    assert payload["identity"]["sourceSetHash"] == first.source_set_hash
    assert int(row["processed_items"]) == 0
    assert row["started_at"] is None
    assert db.scalar("SELECT COUNT(1) FROM knowledge_job_events WHERE job_id=?", (first.job_id,)) == 1
    db.conn.close()


def test_internal_batch_root_is_hidden_from_public_job_projection(tmp_path: Path) -> None:
    db = Database(tmp_path / "batch-public-projection.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    db.execute(
        """
        INSERT INTO knowledge_jobs(
            id, client_id, sandbox_id, job_type, status, payload_json,
            total_items, processed_items, created_at, updated_at
        ) VALUES('public-job', 'client-a', 'sandbox-a', 'ingest_import',
                 'completed', '{}', 1, 1, ?, ?)
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO knowledge_jobs(
            id, client_id, sandbox_id, job_type, status, payload_json,
            total_items, processed_items, created_at, updated_at
        ) VALUES('future-internal-job', 'client-a', 'sandbox-a', ?,
                 'queued', '{}', 1, 0, ?, ?)
        """,
        (batch.JOB_TYPE, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO knowledge_jobs(
            id, client_id, sandbox_id, job_type, status, payload_json,
            total_items, processed_items, last_error, created_at, updated_at
        ) VALUES('broadcast-internal-job', 'client-a', 'sandbox-a',
                 'data_center_broadcast_portrait_v1', 'failed', '{}', 1, 0,
                 'internal derived failure', ?, ?)
        """,
        (NOW, NOW),
    )

    public_jobs = fetch_recent_knowledge_jobs(db, "client-a", limit=8)

    assert [item["id"] for item in public_jobs] == ["public-job"]
    assert root.status == "registered"
    assert db.fetchone("SELECT status FROM knowledge_jobs WHERE id=?", (root.job_id,))[
        "status"
    ] == "registered"
    db.conn.close()


def test_same_import_cannot_silently_change_rule_version(tmp_path: Path) -> None:
    db = Database(tmp_path / "batch-rule-conflict.db")
    _seed_batch(db)
    original = _register(db, rule_version="rules-v1")

    with pytest.raises(
        batch.ImportBatchDerivationIdentityConflict,
        match="另一组来源或派生规则",
    ):
        _register(db, rule_version="rules-v2")

    persisted = batch.load_import_batch_derivation_root(db, job_id=original.job_id)
    assert persisted.rule_version == "rules-v1"
    assert db.scalar("SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)) == 1
    db.conn.close()


@pytest.mark.parametrize(
    ("document_count", "import_status", "expected_code"),
    [
        (0, "completed", "batch_derivation_no_activation_receipts"),
        (1, "processing", "batch_derivation_import_not_completed"),
    ],
)
def test_empty_or_nonterminal_import_is_rejected_without_job(
    tmp_path: Path,
    document_count: int,
    import_status: str,
    expected_code: str,
) -> None:
    db = Database(tmp_path / f"batch-reject-{document_count}-{import_status}.db")
    _seed_batch(db, document_count=document_count, import_status=import_status)

    with pytest.raises(batch.ImportBatchDerivationError) as raised:
        _register(db)

    assert raised.value.code == expected_code
    assert db.scalar("SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)) == 0
    db.conn.close()


def test_unqueryable_document_rejects_whole_batch(tmp_path: Path) -> None:
    db = Database(tmp_path / "batch-unqueryable.db")
    _seed_batch(db, document_count=1, searchable=False)

    with pytest.raises(batch.ImportBatchDerivationError) as raised:
        _register(db)

    assert raised.value.code == "batch_derivation_document_not_authoritative"
    assert "active_queryable_document_inactive" in str(raised.value)
    assert db.scalar("SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)) == 0
    db.conn.close()


def test_scope_mismatch_fails_closed_before_registration(tmp_path: Path) -> None:
    db = Database(tmp_path / "batch-scope.db")
    _seed_batch(db, document_count=1)

    with pytest.raises(batch.ImportBatchDerivationError) as raised:
        batch.register_import_batch_derivation_root(
            db,
            organization_id="org-other",
            sandbox_id="sandbox-a",
            client_id="client-a",
            import_id="import-a",
            rule_version="rules-v1",
        )

    assert raised.value.code == "batch_derivation_organization_mismatch"
    assert db.scalar("SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)) == 0
    db.conn.close()


def test_loader_rejects_mutated_source_manifest(tmp_path: Path) -> None:
    db = Database(tmp_path / "batch-tamper.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    row = db.fetchone("SELECT payload_json FROM knowledge_jobs WHERE id=?", (root.job_id,))
    payload = json.loads(str(row["payload_json"]))
    payload["sources"][0]["sourceLifecycleVersions"]["source-1"] = 999
    db.execute(
        "UPDATE knowledge_jobs SET payload_json=? WHERE id=?",
        (json.dumps(payload), root.job_id),
    )

    with pytest.raises(batch.ImportBatchDerivationError) as raised:
        batch.load_import_batch_derivation_root(db, job_id=root.job_id)

    assert raised.value.code == "batch_derivation_source_set_tampered"
    db.conn.close()


@pytest.mark.parametrize(
    "blocked_state",
    ["pending", "retry", "leased", "cancelled", "dead_letter"],
)
def test_any_noncompleted_local_branch_blocks_whole_batch(
    tmp_path: Path,
    blocked_state: str,
) -> None:
    last_branch = DOCUMENT_ACTIVATION_LOCAL_BRANCHES[-1]
    db = Database(tmp_path / f"batch-branch-{blocked_state}.db")
    _seed_batch(
        db,
        outbox_state_overrides={(2, last_branch): blocked_state},
    )

    assert batch.try_register_import_batch_derivation_root(
        db,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        client_id="client-a",
        import_id="import-a",
        rule_version="rules-v1",
    ) is None
    assert db.scalar(
        "SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)
    ) == 0
    db.conn.close()


def test_missing_local_branch_blocks_registration(tmp_path: Path) -> None:
    db = Database(tmp_path / "batch-branch-missing.db")
    _seed_batch(db)
    db.execute(
        "DELETE FROM document_activation_outbox WHERE document_id='doc-2' AND branch=?",
        (DOCUMENT_ACTIVATION_LOCAL_BRANCHES[-1],),
    )

    with pytest.raises(batch.ImportBatchDerivationError) as raised:
        _register(db)

    assert raised.value.code == "batch_derivation_local_branches_missing"
    assert db.scalar(
        "SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)
    ) == 0
    db.conn.close()


def test_preparing_attempt_or_import_count_mismatch_is_not_ready(tmp_path: Path) -> None:
    preparing_db = Database(tmp_path / "batch-attempt-preparing.db")
    _seed_batch(preparing_db)
    preparing_db.execute(
        "UPDATE import_activation_attempts SET state='preparing' WHERE document_id='doc-2'"
    )
    assert batch.try_register_import_batch_derivation_root(
        preparing_db,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        client_id="client-a",
        import_id="import-a",
        rule_version="rules-v1",
    ) is None
    assert preparing_db.scalar(
        "SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)
    ) == 0
    preparing_db.conn.close()

    count_db = Database(tmp_path / "batch-count-mismatch.db")
    _seed_batch(count_db)
    count_db.execute("UPDATE imports SET imported_count=1 WHERE id='import-a'")
    assert batch.try_register_import_batch_derivation_root(
        count_db,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        client_id="client-a",
        import_id="import-a",
        rule_version="rules-v1",
    ) is None
    assert count_db.scalar(
        "SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)
    ) == 0
    count_db.conn.close()


def test_out_of_order_completion_registers_only_after_last_document_branch(
    tmp_path: Path,
) -> None:
    last_branch = DOCUMENT_ACTIVATION_LOCAL_BRANCHES[-1]
    db = Database(tmp_path / "batch-out-of-order.db")
    _seed_batch(
        db,
        outbox_state_overrides={(1, last_branch): "pending", (2, last_branch): "retry"},
    )

    db.execute(
        "UPDATE document_activation_outbox SET state='completed', completed_at=? "
        "WHERE document_id='doc-2' AND branch=?",
        (NOW, last_branch),
    )
    assert batch.try_register_import_batch_derivation_root(
        db,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        client_id="client-a",
        import_id="import-a",
        rule_version="rules-v1",
    ) is None

    db.execute(
        "UPDATE document_activation_outbox SET state='completed', completed_at=? "
        "WHERE document_id='doc-1' AND branch=?",
        (NOW, last_branch),
    )
    first = _register(db)
    replay = _register(db)
    assert first == replay
    assert first.status == "registered"
    assert db.scalar(
        "SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)
    ) == 1
    db.conn.close()


def test_publisher_completion_safely_triggers_root_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last_branch = DOCUMENT_ACTIVATION_LOCAL_BRANCHES[-1]
    db = Database(tmp_path / "batch-publisher.db")
    _seed_batch(db, outbox_state_overrides={(2, last_branch): "pending"})
    monkeypatch.setattr(publisher, "_publish_branch_effect", lambda *args, **kwargs: None)
    claim = claim_document_activation_outbox(
        db,
        outbox_id=f"outbox-2-{last_branch}",
        lease_owner="batch-test-worker",
    )
    assert claim is not None

    assert publisher.publish_document_activation_claim(
        db,
        data_dir=tmp_path,
        ai_service=None,
        broadcast_dispatcher=None,
        claim=claim,
    )
    branch_row = db.fetchone(
        "SELECT state FROM document_activation_outbox WHERE outbox_id=?",
        (claim.outbox_id,),
    )
    assert branch_row is not None and branch_row["state"] == "completed"
    root = db.fetchone(
        "SELECT status, started_at FROM knowledge_jobs WHERE job_type=?",
        (batch.JOB_TYPE,),
    )
    assert root is not None
    assert root["status"] == "registered"
    assert root["started_at"] is None
    db.conn.close()


def test_publisher_does_not_fail_completed_branch_when_batch_is_not_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last_branch = DOCUMENT_ACTIVATION_LOCAL_BRANCHES[-1]
    db = Database(tmp_path / "batch-publisher-not-ready.db")
    _seed_batch(
        db,
        outbox_state_overrides={(1, last_branch): "pending", (2, last_branch): "retry"},
    )
    monkeypatch.setattr(publisher, "_publish_branch_effect", lambda *args, **kwargs: None)
    claim = claim_document_activation_outbox(
        db,
        outbox_id=f"outbox-1-{last_branch}",
        lease_owner="batch-test-worker",
    )
    assert claim is not None

    assert publisher.publish_document_activation_claim(
        db,
        data_dir=tmp_path,
        ai_service=None,
        broadcast_dispatcher=None,
        claim=claim,
    )
    branch_row = db.fetchone(
        "SELECT state FROM document_activation_outbox WHERE outbox_id=?",
        (claim.outbox_id,),
    )
    assert branch_row is not None and branch_row["state"] == "completed"
    assert db.scalar(
        "SELECT COUNT(1) FROM knowledge_jobs WHERE job_type=?", (batch.JOB_TYPE,)
    ) == 0
    db.conn.close()


@pytest.mark.parametrize("state", ["pending", "retry", "leased"])
@pytest.mark.parametrize("branch", DOCUMENT_ACTIVATION_BATCH_BRANCHES)
def test_schema_upgrade_cancels_legacy_batch_branch_backlog(
    tmp_path: Path,
    state: str,
    branch: str,
) -> None:
    db = Database(tmp_path / f"legacy-{branch}-{state}.db")
    _seed_batch(db, document_count=1)
    outbox_id = _insert_legacy_batch_branch(db, branch=branch, state=state)

    ensure_document_activation_outbox_schema(db)

    row = db.fetchone(
        "SELECT state, lease_owner, lease_expires_at, last_error "
        "FROM document_activation_outbox WHERE outbox_id=?",
        (outbox_id,),
    )
    assert row is not None
    assert row["state"] == "cancelled"
    assert row["lease_owner"] == ""
    assert row["lease_expires_at"] is None
    assert row["last_error"] == "superseded_by_import_batch_derivation"
    assert claim_next_document_activation_outbox(
        db, lease_owner="new-worker"
    ) is None
    db.conn.close()


@pytest.mark.parametrize("branch", DOCUMENT_ACTIVATION_BATCH_BRANCHES)
def test_direct_legacy_batch_claim_is_retired_without_running_branch_effect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    branch: str,
) -> None:
    db = Database(tmp_path / f"legacy-direct-{branch}.db")
    _seed_batch(db, document_count=1)
    outbox_id = _insert_legacy_batch_branch(db, branch=branch, state="leased")
    # Emulate a claim handed to an old worker immediately before the process
    # upgraded.  New claim paths already reject these branches, but the
    # publisher still has to fence this in-memory claim safely.
    claim = _legacy_batch_claim(branch)

    def forbidden_effect(*_args, **_kwargs) -> None:
        raise AssertionError("legacy batch branch must never execute")

    monkeypatch.setattr(publisher, "_publish_branch_effect", forbidden_effect)
    assert publisher.publish_document_activation_claim(
        db,
        data_dir=tmp_path,
        ai_service=object(),
        broadcast_dispatcher=object(),
        claim=claim,
    )

    row = db.fetchone(
        "SELECT state, last_error FROM document_activation_outbox WHERE outbox_id=?",
        (outbox_id,),
    )
    assert row is not None
    assert row["state"] == "cancelled"
    assert row["last_error"] == "superseded_by_import_batch_derivation"
    db.conn.close()


def test_stale_legacy_batch_claim_cannot_cancel_replacement_lease(
    tmp_path: Path,
) -> None:
    branch = DOCUMENT_ACTIVATION_BATCH_BRANCHES[0]
    db = Database(tmp_path / "legacy-stale-fence.db")
    _seed_batch(db, document_count=1)
    outbox_id = _insert_legacy_batch_branch(db, branch=branch, state="leased")
    stale_claim = _legacy_batch_claim(branch)
    db.execute(
        "UPDATE document_activation_outbox SET lease_owner='replacement-worker', "
        "fencing_token=2 WHERE outbox_id=?",
        (outbox_id,),
    )

    assert not publisher.publish_document_activation_claim(
        db,
        data_dir=tmp_path,
        ai_service=object(),
        broadcast_dispatcher=object(),
        claim=stale_claim,
    )
    row = db.fetchone(
        "SELECT state, lease_owner, fencing_token FROM document_activation_outbox "
        "WHERE outbox_id=?",
        (outbox_id,),
    )
    assert row is not None
    assert row["state"] == "leased"
    assert row["lease_owner"] == "replacement-worker"
    assert row["fencing_token"] == 2
    db.conn.close()


@pytest.mark.parametrize("branch", DOCUMENT_ACTIVATION_BATCH_BRANCHES)
def test_legacy_batch_branch_effect_has_no_network_fallback(
    tmp_path: Path,
    branch: str,
) -> None:
    db = Database(tmp_path / f"legacy-no-network-{branch}.db")
    _seed_batch(db, document_count=1)

    with pytest.raises(RuntimeError, match="batch_branch_forbidden"):
        publisher._publish_branch_effect(
            db,
            data_dir=tmp_path,
            ai_service=object(),
            broadcast_dispatcher=object(),
            claim=_legacy_batch_claim(branch),
        )
    db.conn.close()
