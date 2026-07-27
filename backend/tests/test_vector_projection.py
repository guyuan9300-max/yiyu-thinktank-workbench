from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.db import Database
from app.models import RetrievalModelSettingsPayload
from app.services.retrieval_model_settings import save_retrieval_model_settings
from app.services.vector_projection import (
    capture_projection_dataset,
    claim_next_vector_projection_job,
    enqueue_vector_projection,
    mark_vector_projection_failed,
    get_vector_projection_status,
    process_next_vector_projection_job,
    recover_expired_vector_projection_jobs,
    resolve_projection_scope,
    run_vector_projection_job,
    search_confirmed_vector_projection,
    validate_confirmed_vector_projection,
)
from app.services.knowledge_base import qdrant_client_for


NOW = "2026-07-20T00:00:00+00:00"


def _database(tmp_path) -> Database:
    db = Database(tmp_path / "projection.db")
    db.execute(
        """
        INSERT INTO sandboxes(id, kind, name, status, organization_id, created_at, updated_at)
        VALUES('sandbox_a', 'organization', '组织甲', 'active', 'org_a', ?, ?)
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES('client_a', 'sandbox_a', '项目甲', '项目甲', '公益', '客户', '', '进行中', ?, ?)
        """,
        (NOW, NOW),
    )
    return db


def _insert_v2_document(
    db: Database,
    *,
    suffix: str,
    lifecycle_status: str = "active",
    is_searchable: int = 1,
    register_source: bool = True,
) -> None:
    document_id = f"document_{suffix}"
    v2_document_id = f"v2_{suffix}"
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, original_source_path, kind, source,
            excerpt, tags_json, lifecycle_status, is_searchable, created_at
        ) VALUES(?, 'client_a', ?, ?, ?, 'txt', 'file', '', '[]', ?, ?, ?)
        """,
        (
            document_id,
            f"资料{suffix}",
            f"/managed/{suffix}.txt",
            f"/source/{suffix}.txt",
            lifecycle_status,
            is_searchable,
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name,
            kind, material_layer, parse_status, preview_text, doc_index_text,
            content_hash, markdown_content, lifecycle_status, is_searchable,
            imported_at, updated_at
        ) VALUES(?, 'client_a', ?, ?, ?, ?, 'txt', 'evidence', 'ready',
                 ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            v2_document_id,
            document_id,
            f"/source/{suffix}.txt",
            f"/managed/{suffix}.txt",
            f"资料{suffix}.txt",
            f"资料{suffix}的目录摘要",
            f"资料{suffix}的检索目录",
            f"hash_{suffix}",
            f"# 资料{suffix}\n\n事实正文",
            lifecycle_status,
            is_searchable,
            NOW,
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_sections(
            id, v2_document_id, section_index, title, content,
            searchable_text, char_count, created_at
        ) VALUES(?, ?, 0, '事实', '事实正文', '事实正文', 4, ?)
        """,
        (f"section_{suffix}", v2_document_id, NOW),
    )
    db.execute(
        """
        INSERT INTO v2_chunks(
            id, v2_document_id, v2_section_id, chunk_index, section_label,
            content, searchable_text, char_count, created_at
        ) VALUES(?, ?, ?, 0, '事实', '事实正文', '事实正文', 4, ?)
        """,
        (f"chunk_{suffix}", v2_document_id, f"section_{suffix}", NOW),
    )
    if register_source:
        db.execute(
            """
            INSERT INTO source_registry(
                source_id, source_type, source_channel, client_id, org_id,
                sandbox_id, capture_time, visibility_scope, content_hash,
                raw_reference, status, created_at, updated_at
            ) VALUES(?, 'file', 'test_fixture', 'client_a', 'org_a',
                     'sandbox_a', ?, 'org', ?, ?, ?, ?, ?)
            """,
            (
                f"source_{suffix}",
                NOW,
                f"hash_{suffix}",
                v2_document_id,
                "active" if lifecycle_status == "active" else "revoked",
                NOW,
                NOW,
            ),
        )


def test_newer_generation_supersedes_only_unclaimed_work(tmp_path) -> None:
    db = _database(tmp_path)
    first = enqueue_vector_projection(db, client_id="client_a", reason="first")
    second = enqueue_vector_projection(db, client_id="client_a", reason="second")

    first_row = db.fetchone("SELECT status FROM vector_projection_jobs WHERE id = ?", (first["jobId"],))
    second_row = db.fetchone("SELECT status FROM vector_projection_jobs WHERE id = ?", (second["jobId"],))
    scope = db.fetchone("SELECT desired_generation, current_job_id FROM vector_projection_scopes")

    assert first_row["status"] == "superseded"
    assert second_row["status"] == "queued"
    assert second["generation"] == 2
    assert scope["desired_generation"] == 2
    assert scope["current_job_id"] == second["jobId"]


def test_generation_fence_keeps_new_request_authoritative(tmp_path) -> None:
    db = _database(tmp_path)
    first = enqueue_vector_projection(db, client_id="client_a", reason="first")
    claimed = claim_next_vector_projection_job(db, worker_id="worker_a")
    assert claimed and claimed["id"] == first["jobId"]

    second = enqueue_vector_projection(db, client_id="client_a", reason="source_changed")
    assert mark_vector_projection_failed(
        db,
        job_id=claimed["id"],
        lease_token=claimed["lease_token"],
        error="old generation failed after a newer request",
    )

    old_row = db.fetchone("SELECT status FROM vector_projection_jobs WHERE id = ?", (claimed["id"],))
    scope = db.fetchone("SELECT desired_generation, current_job_id, status FROM vector_projection_scopes")
    next_claim = claim_next_vector_projection_job(db, worker_id="worker_b")

    assert old_row["status"] == "superseded"
    assert scope["desired_generation"] == second["generation"]
    assert scope["current_job_id"] == second["jobId"]
    assert next_claim and next_claim["id"] == second["jobId"]


def test_expired_lease_is_recoverable(tmp_path) -> None:
    db = _database(tmp_path)
    enqueue_vector_projection(db, client_id="client_a", reason="first")
    claimed = claim_next_vector_projection_job(db, worker_id="worker_a")
    assert claimed
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0).isoformat()
    db.execute(
        "UPDATE vector_projection_jobs SET lease_until = ? WHERE id = ?",
        (expired, claimed["id"]),
    )

    assert recover_expired_vector_projection_jobs(db) == 1
    reclaimed = claim_next_vector_projection_job(db, worker_id="worker_b")
    assert reclaimed and reclaimed["id"] == claimed["id"]
    assert reclaimed["attempt_count"] == 2
    assert reclaimed["lease_owner"] == "worker_b"


def test_dataset_contains_only_current_searchable_v2_facts(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="active")
    _insert_v2_document(db, suffix="revoked", lifecycle_status="revoked", is_searchable=0)

    dataset = capture_projection_dataset(db, resolve_projection_scope(db, "client_a"))

    assert [row["id"] for row in dataset.documents] == ["v2_active"]
    assert [row["id"] for row in dataset.chunks] == ["chunk_active"]
    assert dataset.scope.organization_id == "org_a"
    assert dataset.source_set_hash
    assert dataset.acl_generation


def test_dataset_rejects_document_with_conflicting_explicit_organization(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="foreign_org")
    db.execute(
        "UPDATE v2_documents SET organization_id = 'org_b' WHERE id = 'v2_foreign_org'"
    )

    dataset = capture_projection_dataset(db, resolve_projection_scope(db, "client_a"))

    assert dataset.documents == []
    assert dataset.chunks == []


def test_dataset_fails_closed_without_active_source_registry_lineage(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="legacy_unregistered", register_source=False)

    dataset = capture_projection_dataset(db, resolve_projection_scope(db, "client_a"))

    assert dataset.documents == []
    assert dataset.chunks == []


def test_projection_builds_v2_master_and_chunks_with_exact_receipts(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="active")
    save_retrieval_model_settings(
        db,
        RetrievalModelSettingsPayload(
            embeddingProvider="hash_fallback",
            embeddingDimension=64,
        ),
    )
    requested = enqueue_vector_projection(db, client_id="client_a", reason="import_completed")

    result = process_next_vector_projection_job(
        db,
        data_dir=tmp_path / "data",
        worker_id="worker_a",
    )
    status = get_vector_projection_status(db, client_id="client_a")
    receipt = db.fetchone(
        """
        SELECT * FROM vector_projection_receipts
        WHERE client_id = 'client_a' AND generation = ?
        """,
        (requested["generation"],),
    )

    assert result and result["status"] == "ready"
    assert result["masterIndexed"] == 1
    assert result["chunkIndexed"] == 1
    assert status and status["desiredGeneration"] == status["activeGeneration"] == 1
    assert status["actualMasterCount"] == status["expectedMasterCount"] == 1
    assert status["actualChunkCount"] == status["expectedChunkCount"] == 1
    assert status["activeMasterCollection"] == result["masterCollection"]
    assert status["activeChunkCollection"] == result["chunkCollection"]
    assert receipt["v2_document_id"] == "v2_active"
    assert receipt["expected_chunk_count"] == receipt["actual_chunk_count"] == 1
    assert receipt["status"] == "ready"


def test_confirmed_projection_searches_only_authorized_v2_ids(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="allowed")
    _insert_v2_document(db, suffix="secret")
    db.execute(
        "UPDATE v2_chunks SET content = '秘密预算', searchable_text = '秘密预算' WHERE id = 'chunk_secret'"
    )
    save_retrieval_model_settings(
        db,
        RetrievalModelSettingsPayload(
            embeddingProvider="hash_fallback",
            embeddingDimension=64,
        ),
    )
    enqueue_vector_projection(db, client_id="client_a", reason="import_completed")
    result = process_next_vector_projection_job(
        db,
        data_dir=tmp_path / "data",
        worker_id="worker_a",
    )
    assert result and result["status"] == "ready"

    searched = search_confirmed_vector_projection(
        db,
        data_dir=tmp_path / "data",
        client_id="client_a",
        prompt="秘密预算",
        allowed_v2_document_ids={"v2_allowed"},
    )

    assert searched["status"] == "ready"
    assert searched["masterScores"] or searched["chunkScores"]
    assert set(searched["masterScores"]) <= {"v2_allowed"}
    assert set(searched["chunkDocumentIds"].values()) <= {"v2_allowed"}
    assert "v2_secret" not in searched["masterScores"]
    assert "chunk_secret" not in searched["chunkScores"]


def test_source_change_invalidates_confirmed_projection_before_rebuild(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="active")
    save_retrieval_model_settings(
        db,
        RetrievalModelSettingsPayload(
            embeddingProvider="hash_fallback",
            embeddingDimension=64,
        ),
    )
    enqueue_vector_projection(db, client_id="client_a", reason="import_completed")
    process_next_vector_projection_job(db, data_dir=tmp_path / "data", worker_id="worker_a")
    db.execute(
        "UPDATE v2_documents SET lifecycle_status = 'revoked', is_searchable = 0 WHERE id = 'v2_active'"
    )

    searched = search_confirmed_vector_projection(
        db,
        data_dir=tmp_path / "data",
        client_id="client_a",
        prompt="事实正文",
        allowed_v2_document_ids={"v2_active"},
    )
    validated = validate_confirmed_vector_projection(
        db,
        data_dir=tmp_path / "data",
        client_id="client_a",
    )

    assert searched["status"] == "unavailable"
    assert searched["reason"] == "no_confirmed_current_projection"
    assert validated == {"ready": False, "reason": "no_confirmed_current_projection"}


def test_missing_physical_collection_cannot_report_ready(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="active")
    save_retrieval_model_settings(
        db,
        RetrievalModelSettingsPayload(
            embeddingProvider="hash_fallback",
            embeddingDimension=64,
        ),
    )
    enqueue_vector_projection(db, client_id="client_a", reason="import_completed")
    result = process_next_vector_projection_job(
        db,
        data_dir=tmp_path / "data",
        worker_id="worker_a",
    )
    assert result
    client = qdrant_client_for(tmp_path / "data")
    assert client is not None
    client.delete_collection(collection_name=result["masterCollection"])

    validated = validate_confirmed_vector_projection(
        db,
        data_dir=tmp_path / "data",
        client_id="client_a",
    )

    assert validated == {"ready": False, "reason": "confirmed_collection_missing"}


def test_empty_source_set_is_truthfully_ready_empty(tmp_path) -> None:
    db = _database(tmp_path)
    save_retrieval_model_settings(
        db,
        RetrievalModelSettingsPayload(
            embeddingProvider="hash_fallback",
            embeddingDimension=64,
        ),
    )
    enqueue_vector_projection(db, client_id="client_a", reason="empty_project")

    result = process_next_vector_projection_job(
        db,
        data_dir=tmp_path / "data",
        worker_id="worker_a",
    )
    validated = validate_confirmed_vector_projection(
        db,
        data_dir=tmp_path / "data",
        client_id="client_a",
    )

    assert result and result["status"] == "ready_empty"
    assert validated["ready"] is True
    assert validated["masterCount"] == validated["chunkCount"] == 0


def test_expired_switching_window_is_requeued_and_scope_not_ready(tmp_path) -> None:
    db = _database(tmp_path)
    enqueue_vector_projection(db, client_id="client_a", reason="first")
    claimed = claim_next_vector_projection_job(db, worker_id="worker_a")
    assert claimed
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0).isoformat()
    db.execute(
        "UPDATE vector_projection_jobs SET status = 'switching', lease_until = ? WHERE id = ?",
        (expired, claimed["id"]),
    )
    db.execute(
        "UPDATE vector_projection_scopes SET status = 'switching' WHERE current_job_id = ?",
        (claimed["id"],),
    )

    assert recover_expired_vector_projection_jobs(db) == 1
    scope = db.fetchone("SELECT status, active_generation FROM vector_projection_scopes")
    reclaimed = claim_next_vector_projection_job(db, worker_id="worker_b")

    assert scope["status"] == "queued"
    assert scope["active_generation"] == 0
    assert reclaimed and reclaimed["id"] == claimed["id"]


def test_expired_unrecovered_worker_cannot_publish(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="active")
    save_retrieval_model_settings(
        db,
        RetrievalModelSettingsPayload(
            embeddingProvider="hash_fallback",
            embeddingDimension=64,
        ),
    )
    enqueue_vector_projection(db, client_id="client_a", reason="first")
    claimed = claim_next_vector_projection_job(db, worker_id="stale_worker")
    assert claimed
    expired = (datetime.now(timezone.utc) - timedelta(minutes=1)).replace(
        microsecond=0
    ).isoformat()
    db.execute(
        "UPDATE vector_projection_jobs SET lease_until = ? WHERE id = ?",
        (expired, claimed["id"]),
    )

    with pytest.raises(RuntimeError, match="vector_projection_lease_lost"):
        run_vector_projection_job(
            db,
            data_dir=tmp_path / "data",
            job=claimed,
        )

    scope = db.fetchone("SELECT active_generation, status FROM vector_projection_scopes")
    assert scope["active_generation"] == 0
    assert scope["status"] != "ready"


def test_embedding_setting_change_immediately_invalidates_ready_projection(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="active")
    save_retrieval_model_settings(
        db,
        RetrievalModelSettingsPayload(
            embeddingProvider="hash_fallback",
            embeddingDimension=64,
        ),
    )
    enqueue_vector_projection(db, client_id="client_a", reason="first")
    process_next_vector_projection_job(db, data_dir=tmp_path / "data", worker_id="worker_a")
    save_retrieval_model_settings(
        db,
        RetrievalModelSettingsPayload(
            embeddingProvider="hash_fallback",
            embeddingDimension=96,
        ),
    )

    validated = validate_confirmed_vector_projection(
        db,
        data_dir=tmp_path / "data",
        client_id="client_a",
    )

    assert validated == {"ready": False, "reason": "no_confirmed_current_projection"}


def test_same_point_id_with_tampered_tenant_payload_is_not_ready(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="active")
    save_retrieval_model_settings(
        db,
        RetrievalModelSettingsPayload(
            embeddingProvider="hash_fallback",
            embeddingDimension=64,
        ),
    )
    enqueue_vector_projection(db, client_id="client_a", reason="first")
    result = process_next_vector_projection_job(
        db,
        data_dir=tmp_path / "data",
        worker_id="worker_a",
    )
    assert result and result["status"] == "ready"
    client = qdrant_client_for(tmp_path / "data")
    assert client is not None
    records, _ = client.scroll(
        collection_name=result["masterCollection"],
        limit=1,
        with_payload=True,
        with_vectors=False,
    )
    client.set_payload(
        collection_name=result["masterCollection"],
        payload={"organization_id": "org_tampered"},
        points=[records[0].id],
        wait=True,
    )

    validated = validate_confirmed_vector_projection(
        db,
        data_dir=tmp_path / "data",
        client_id="client_a",
    )

    assert validated == {"ready": False, "reason": "confirmed_master_payload_mismatch"}


def test_master_input_change_without_content_hash_change_invalidates_projection(tmp_path) -> None:
    db = _database(tmp_path)
    _insert_v2_document(db, suffix="active")
    save_retrieval_model_settings(
        db,
        RetrievalModelSettingsPayload(
            embeddingProvider="hash_fallback",
            embeddingDimension=64,
        ),
    )
    enqueue_vector_projection(db, client_id="client_a", reason="first")
    process_next_vector_projection_job(db, data_dir=tmp_path / "data", worker_id="worker_a")
    db.execute(
        "UPDATE v2_documents SET doc_index_text = '新的目录语义' WHERE id = 'v2_active'"
    )

    validated = validate_confirmed_vector_projection(
        db,
        data_dir=tmp_path / "data",
        client_id="client_a",
    )

    assert validated == {"ready": False, "reason": "no_confirmed_current_projection"}
