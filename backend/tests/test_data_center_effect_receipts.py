from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.db import Database
from app.services import data_center_broadcast_jobs as jobs
from app.services import data_center_effect_receipts as receipts
from app.services.source_registry_store import ensure_schema as ensure_source_registry_schema


NOW = "2026-07-20T00:00:00+00:00"


def _seed_scope(db: Database) -> jobs.BroadcastScope:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, identity_state, created_at, updated_at
        ) VALUES ('sandbox-a', 'organization', 'A', 'active', 'org-a', 'verified', ?, ?)
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES ('client-a', 'sandbox-a', 'A', '', '', '', '', '', ?, ?)
        """,
        (NOW, NOW),
    )
    return jobs.resolve_scope(
        db,
        client_id="client-a",
        source_scope="effect-receipt-test",
        organization_id="org-a",
        sandbox_id="sandbox-a",
        project_id="project-a",
        input_version="input-v1",
    )


def _register_and_claim(
    db: Database,
    scope: jobs.BroadcastScope,
    *,
    checkpoint: dict[str, object] | None = None,
    owner_suffix: str = "worker",
    lease_seconds: int = 30,
) -> jobs.LeaseClaim:
    root_id, key = jobs.operation_identity(scope, job_id=None, idempotency_key="operation-a")
    job_id = jobs.branch_job_id(root_id, "portrait")
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=job_id,
            root_job_id=root_id,
            idempotency_key=key,
            branch="portrait",
            scope=scope,
            checkpoint=checkpoint or {},
        ),
        mode="IMMEDIATE",
    )
    claim = jobs.claim_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:{owner_suffix}",
        lease_seconds=lease_seconds,
    )
    assert claim is not None
    return claim


def _prepare(db: Database, claim: jobs.LeaseClaim, **overrides: object) -> receipts.EffectReceipt:
    values: dict[str, object] = {
        "claim": claim,
        "stage": "portrait.ai_projection",
        "branch_type": "portrait",
        "client_id": "client-a",
        "sandbox_id": "sandbox-a",
        "organization_id": "org-a",
        "request_hash": "request-hash-a",
        "input_fingerprint": "input-fingerprint-a",
        "prepared_payload": {"portrait": "prepared-a"},
    }
    values.update(overrides)
    return receipts.prepare_receipt(db, **values)


def _seed_authoritative_source(db: Database) -> dict[str, object]:
    ensure_source_registry_schema(db)
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            lifecycle_status, is_searchable
        ) VALUES ('doc-a', 'client-a', '资料 A', '/tmp/a.txt', 'txt', 'upload', '', '[]', ?,
                  'active', 1)
        """,
        (NOW,),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, imported_at, updated_at, lifecycle_status, is_searchable
        ) VALUES ('v2-a', 'client-a', 'doc-a', '/tmp/a.txt', '/tmp/a.txt', 'a.txt', 'txt',
                  'ready', ?, ?, 'active', 1)
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO knowledge_documents(
            id, client_id, document_id, doc_uid, original_path, kind,
            primary_category, secondary_category, vector_status, binary_hash,
            normalized_hash, created_at, updated_at, lifecycle_status
        ) VALUES ('kd-a', 'client-a', 'doc-a', 'uid-a', '/tmp/a.txt', 'txt',
                  '资料', '测试', 'chunk_indexed', 'binary-a', 'normalized-a', ?, ?, 'current')
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, source_owner, client_id, project_id,
            user_id, org_id, sandbox_id, cloud_instance_id, source_time, capture_time,
            visibility_scope, content_hash, version_id, prev_version_id, source_role,
            initial_confidence, raw_reference, status, created_at, updated_at
        ) VALUES (
            'source-a', 'workbench_file', 'workbench_upload', '', 'client-a', 'project-a',
            '', 'org-a', 'sandbox-a', '', ?, ?, 'client', 'source-hash-a', 'v1', NULL,
            'client_official', 0.95, 'doc-a', 'active', ?, ?
        )
        """,
        (NOW, NOW, NOW, NOW),
    )
    return {
        "sourceRegistryId": "source-a",
        "documentId": "doc-a",
        "v2DocumentId": "v2-a",
        "knowledgeDocumentId": "kd-a",
        "clientId": "client-a",
        "sourceLifecycleVersion": 1,
        "sourceContentHash": "source-hash-a",
    }


def test_prepare_persists_complete_receipt_in_isolated_database(tmp_path: Path) -> None:
    db = Database(tmp_path / "effect-receipt.db")
    claim = _register_and_claim(db, _seed_scope(db))

    receipt = _prepare(db, claim)

    assert receipt.status == "prepared"
    assert receipt.job_id == claim.job_id
    assert receipt.fencing_token == claim.fencing_token
    assert receipt.prepared_payload == {"portrait": "prepared-a"}
    stored = receipts.read_receipt(db, claim.job_id, "portrait.ai_projection")
    assert stored == receipt
    db.conn.close()


def test_same_key_and_hash_reuses_prepared_receipt_without_overwrite(tmp_path: Path) -> None:
    db = Database(tmp_path / "reuse.db")
    claim = _register_and_claim(db, _seed_scope(db))
    first = _prepare(db, claim)

    second = _prepare(db, claim, prepared_payload={"portrait": "prepared-b"})

    assert second == first
    assert second.prepared_payload == {"portrait": "prepared-a"}
    db.conn.close()


def test_finished_job_can_reuse_same_fenced_receipt_without_new_authority(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "finished-reuse.db")
    claim = _register_and_claim(db, _seed_scope(db))
    first = _prepare(db, claim)
    assert jobs.complete_job(db, claim)

    replay = _prepare(db, claim, prepared_payload={"portrait": "must-not-overwrite"})

    assert replay == first
    assert replay.prepared_payload == {"portrait": "prepared-a"}
    db.conn.close()


def test_same_key_with_different_hash_is_hard_rejected(tmp_path: Path) -> None:
    db = Database(tmp_path / "conflict.db")
    claim = _register_and_claim(db, _seed_scope(db))
    _prepare(db, claim)

    with pytest.raises(receipts.EffectReceiptConflictError, match="request hash"):
        _prepare(db, claim, request_hash="request-hash-b")

    assert receipts.read_receipt(db, claim.job_id, "portrait.ai_projection") is not None
    db.conn.close()


def test_same_key_with_different_input_fingerprint_is_hard_rejected(tmp_path: Path) -> None:
    db = Database(tmp_path / "fingerprint-conflict.db")
    claim = _register_and_claim(db, _seed_scope(db))
    _prepare(db, claim)

    with pytest.raises(receipts.EffectReceiptConflictError, match="immutable identity"):
        _prepare(db, claim, input_fingerprint="input-fingerprint-b")

    db.conn.close()


def test_stale_fencing_token_cannot_prepare_or_apply(tmp_path: Path) -> None:
    db = Database(tmp_path / "fencing.db")
    scope = _seed_scope(db)
    first_claim = _register_and_claim(db, scope, owner_suffix="first")
    assert jobs.fail_job(db, first_claim, RuntimeError("retry"))
    second_claim = jobs.claim_job(
        db,
        job_id=first_claim.job_id,
        lease_owner=f"pid:{os.getpid()}:second",
        lease_seconds=30,
    )
    assert second_claim is not None

    with pytest.raises(receipts.EffectReceiptAuthorityError, match="lease"):
        _prepare(db, first_claim)

    prepared = _prepare(db, second_claim)
    with pytest.raises(receipts.EffectReceiptAuthorityError, match="lease"):
        receipts.mark_applied(
            db,
            claim=first_claim,
            stage=prepared.stage,
            request_hash=prepared.request_hash,
            result={"ok": True},
        )
    assert receipts.read_receipt(db, prepared.job_id, prepared.stage).status == "prepared"
    db.conn.close()


def test_applied_receipt_is_reused_without_second_business_write(tmp_path: Path) -> None:
    db = Database(tmp_path / "applied-reuse.db")
    claim = _register_and_claim(db, _seed_scope(db))
    _prepare(db, claim)
    applied = receipts.mark_applied(
        db,
        claim=claim,
        stage="portrait.ai_projection",
        request_hash="request-hash-a",
        result={"effectId": "effect-a"},
    )

    replay = receipts.mark_applied(
        db,
        claim=claim,
        stage="portrait.ai_projection",
        request_hash="request-hash-a",
        result={"effectId": "must-not-overwrite"},
    )

    assert replay == applied
    assert replay.result == {"effectId": "effect-a"}
    db.conn.close()


def test_business_write_and_applied_receipt_commit_atomically(tmp_path: Path) -> None:
    db = Database(tmp_path / "atomic.db")
    claim = _register_and_claim(db, _seed_scope(db))
    _prepare(db, claim)
    db.execute("CREATE TABLE business_effects(id TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def apply(conn: object) -> receipts.EffectReceipt:
        conn.execute("INSERT INTO business_effects(id, value) VALUES ('effect-a', 'done')")
        return receipts.mark_applied_in_transaction(
            conn,
            claim=claim,
            stage="portrait.ai_projection",
            request_hash="request-hash-a",
            result={"effectId": "effect-a"},
        )

    applied = db.run_in_transaction(apply, mode="IMMEDIATE")

    assert applied.status == "applied"
    assert applied.result == {"effectId": "effect-a"}
    assert db.fetchone("SELECT value FROM business_effects WHERE id='effect-a'")["value"] == "done"
    db.conn.close()


def test_failed_business_write_rolls_back_applied_transition(tmp_path: Path) -> None:
    db = Database(tmp_path / "rollback.db")
    claim = _register_and_claim(db, _seed_scope(db))
    _prepare(db, claim)
    db.execute("CREATE TABLE business_effects(id TEXT PRIMARY KEY)")

    def fail_after_mark(conn: object) -> None:
        conn.execute("INSERT INTO business_effects(id) VALUES ('effect-a')")
        receipts.mark_applied_in_transaction(
            conn,
            claim=claim,
            stage="portrait.ai_projection",
            request_hash="request-hash-a",
            result={"effectId": "effect-a"},
        )
        raise RuntimeError("simulate crash before commit")

    with pytest.raises(RuntimeError, match="simulate crash"):
        db.run_in_transaction(fail_after_mark, mode="IMMEDIATE")

    assert db.fetchone("SELECT 1 FROM business_effects") is None
    assert receipts.read_receipt(db, claim.job_id, "portrait.ai_projection").status == "prepared"
    db.conn.close()


def test_archived_sandbox_rejects_prepare_even_without_document_checkpoint(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "archived-sandbox.db")
    claim = _register_and_claim(db, _seed_scope(db))
    db.execute("UPDATE sandboxes SET status='archived' WHERE id='sandbox-a'")

    with pytest.raises(receipts.EffectReceiptAuthorityError, match="scope"):
        _prepare(db, claim)

    assert receipts.read_receipt(db, claim.job_id, "portrait.ai_projection") is None
    db.conn.close()


def test_source_revocation_rejects_late_apply_and_rolls_back_business_write(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "revoked.db")
    scope = _seed_scope(db)
    checkpoint = _seed_authoritative_source(db)
    claim = _register_and_claim(db, scope, checkpoint=checkpoint)
    _prepare(db, claim)
    db.execute("CREATE TABLE business_effects(id TEXT PRIMARY KEY)")
    db.execute("UPDATE source_registry SET status='revoked' WHERE source_id='source-a'")

    def late_apply(conn: object) -> None:
        conn.execute("INSERT INTO business_effects(id) VALUES ('late-effect')")
        receipts.mark_applied_in_transaction(
            conn,
            claim=claim,
            stage="portrait.ai_projection",
            request_hash="request-hash-a",
            result={"effectId": "late-effect"},
        )

    with pytest.raises(receipts.EffectReceiptAuthorityError, match="source"):
        db.run_in_transaction(late_apply, mode="IMMEDIATE")

    assert db.fetchone("SELECT 1 FROM business_effects") is None
    assert receipts.read_receipt(db, claim.job_id, "portrait.ai_projection").status == "prepared"
    db.conn.close()


def test_receipt_json_is_canonical_and_only_prepared_or_applied(tmp_path: Path) -> None:
    db = Database(tmp_path / "schema.db")
    claim = _register_and_claim(db, _seed_scope(db))
    _prepare(db, claim, prepared_payload={"b": 2, "a": 1})
    row = db.fetchone(
        "SELECT prepared_payload_json FROM data_center_effect_receipts WHERE job_id=?",
        (claim.job_id,),
    )
    assert row is not None
    assert row["prepared_payload_json"] == json.dumps(
        {"a": 1, "b": 2}, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    with pytest.raises(Exception):
        db.execute(
            "UPDATE data_center_effect_receipts SET status='completed' WHERE job_id=?",
            (claim.job_id,),
        )
    db.conn.close()
