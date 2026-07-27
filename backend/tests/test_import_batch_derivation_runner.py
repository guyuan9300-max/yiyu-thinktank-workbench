from __future__ import annotations

import json
from pathlib import Path
import threading
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.db import Database
from app.services import ingest_pipeline as ingest_module
from app.services import import_batch_derivation_runner as runner
from app.services import source_lifecycle
from app.services.active_queryable_authority import ActiveQueryableError
from app.services.document_llm_extractor import DocumentLLMExtractor
from app.services.ingest_pipeline import IngestMetadata, IngestPipeline, IngestRequest
from app.services.task_runners import fact_extract_runner, router as local_router
from app.services.vector_projection import enqueue_vector_projection
from tests.test_import_batch_derivation import NOW, _register, _seed_batch


PAST = "2000-01-01T00:00:00+00:00"


def _ready_status(*, job_id: str, generation: int, masters: int, chunks: int) -> dict:
    return {
        "status": "ready",
        "desiredGeneration": generation,
        "activeGeneration": generation,
        "currentJobId": job_id,
        "expectedMasterCount": masters,
        "actualMasterCount": masters,
        "expectedChunkCount": chunks,
        "actualChunkCount": chunks,
    }


def _complete_vector(db: Database, tmp_path: Path, *, document_count: int) -> dict:
    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="vector-worker",
        enqueue_projection=lambda *_args, **_kwargs: {
            "jobId": "vpj-ready",
            "generation": 7,
            "status": "queued",
        },
        projection_status=lambda *_args, **_kwargs: _ready_status(
            job_id="vpj-ready",
            generation=7,
            masters=document_count,
            chunks=document_count,
        ),
        validate_projection=lambda *_args, **_kwargs: {
            "ready": True,
            "generation": 7,
            "masterCount": document_count,
            "chunkCount": document_count,
        },
    )
    assert result is not None and result["status"] == "ready_next"
    return result


class _StaticExtractor:
    def __init__(self, result: SimpleNamespace, callback=None) -> None:
        self.result = result
        self.callback = callback

    def extract_from_document(self, **kwargs):
        if self.callback is not None:
            self.callback(kwargs)
        return self.result


def _result(
    *,
    written: int = 0,
    duplicates: int = 0,
    failed: int = 0,
    errors: list[str] | None = None,
    fact_ids: list[str] | None = None,
    summary: str = "没有抽取到客户特定事实",
) -> SimpleNamespace:
    return SimpleNamespace(
        facts_written=written,
        facts_skipped_duplicate=duplicates,
        facts_skipped_general=0,
        facts_failed=failed,
        errors=list(errors or []),
        fact_ids=list(fact_ids or []),
        extraction_summary=summary,
    )


class _PipelineExtractor:
    def __init__(self, db: Database) -> None:
        self.pipeline = IngestPipeline(
            db, ai=None, v25_auto_derive=False, v25_auto_conflict=False
        )

    def extract_from_document(self, **kwargs):
        result = self.pipeline.ingest(
            IngestRequest(
                path="workbench_file",
                client_id=str(kwargs["client_id_override"]),
                subject_text="示例仁慈基金会",
                attribute="年度目标",
                value_text="服务一万名儿童",
                metadata=IngestMetadata(
                    source_type="client_internal_doc",
                    content_role="plan",
                    actor_type="ai_agent",
                    actor_id=str(kwargs["ai_session_id"]),
                ),
                source_v2_document_id=str(kwargs["v2_document_id"]),
                evidence_text="年度计划原文",
                ai_session_id=str(kwargs["ai_session_id"]),
                authoritative_source_registry_id=str(
                    kwargs["authoritative_source_registry_id"]
                ),
                authoritative_source_lifecycle_version=int(
                    kwargs["authoritative_source_lifecycle_version"]
                ),
                authoritative_source_content_hash=str(
                    kwargs["authoritative_source_content_hash"]
                ),
                authority_write_guard=kwargs.get("authority_write_guard"),
            )
        )
        return _result(
            written=1 if result.written else 0,
            duplicates=0 if result.written else 1,
            fact_ids=[result.fact_id],
            summary="抽取并绑定一条年度目标事实",
        )


class _ExpiredThenReclaimedExtractor:
    def __init__(self, db: Database, root_job_id: str) -> None:
        self.db = db
        self.root_job_id = root_job_id

    def extract_from_document(self, **kwargs):
        self.db.execute(
            "UPDATE import_batch_derivation_runs SET lease_until=? WHERE root_job_id=?",
            (PAST, self.root_job_id),
        )
        assert runner.recover_expired_import_batch_derivation_claims(self.db) == 1
        replacement = runner.claim_next_import_batch_derivation_root(
            self.db, worker_id="replacement-fact-worker"
        )
        assert replacement is not None
        return _PipelineExtractor(self.db).extract_from_document(**kwargs)


def test_only_one_worker_can_claim_same_root(tmp_path: Path) -> None:
    db = Database(tmp_path / "double-worker.db")
    _seed_batch(db)
    root = _register(db)

    first = runner.claim_next_import_batch_derivation_root(db, worker_id="worker-a")
    second = runner.claim_next_import_batch_derivation_root(db, worker_id="worker-b")

    assert first is not None and first.root.job_id == root.job_id
    assert second is None
    assert db.scalar(
        "SELECT fencing_token FROM import_batch_derivation_runs WHERE root_job_id=?",
        (root.job_id,),
    ) == 1
    db.conn.close()


def test_crash_resume_adopts_exactly_one_vector_job(tmp_path: Path) -> None:
    db = Database(tmp_path / "crash-resume.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    claim = runner.claim_next_import_batch_derivation_root(db, worker_id="crashed")
    assert claim is not None
    stage = db.fetchone(
        "SELECT operation_key FROM import_batch_derivation_stage_receipts "
        "WHERE root_job_id=? AND stage=?",
        (root.job_id, runner.VECTOR_STAGE),
    )
    first = enqueue_vector_projection(
        db,
        client_id=root.client_id,
        reason=f"import_batch_derivation:{root.job_id}",
        operation_key=str(stage["operation_key"]),
    )
    # Simulate a crash after external enqueue but before the stage receipt was
    # updated.  Recovery must adopt that generation, not append another one.
    db.execute(
        "UPDATE import_batch_derivation_runs SET lease_until=? WHERE root_job_id=?",
        (PAST, root.job_id),
    )
    assert runner.recover_expired_import_batch_derivation_claims(db) == 1

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="recovery",
        projection_status=lambda *_args, **_kwargs: {"status": "queued"},
    )

    assert result is not None and result["status"] == "waiting"
    assert result["vectorJobId"] == first["jobId"]
    assert db.scalar(
        "SELECT COUNT(1) FROM vector_projection_jobs WHERE operation_key=?",
        (str(stage["operation_key"]),),
    ) == 1
    db.conn.close()


def test_recovered_old_worker_is_fenced_from_writing(tmp_path: Path) -> None:
    db = Database(tmp_path / "stale-fence.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    stale = runner.claim_next_import_batch_derivation_root(db, worker_id="stale")
    assert stale is not None
    db.execute(
        "UPDATE import_batch_derivation_runs SET lease_until=? WHERE root_job_id=?",
        (PAST, root.job_id),
    )
    assert runner.recover_expired_import_batch_derivation_claims(db) == 1
    current = runner.claim_next_import_batch_derivation_root(db, worker_id="current")
    assert current is not None and current.fencing_token > stale.fencing_token

    try:
        runner._set_waiting(
            db,
            stale,
            job_id="vpj-stale",
            generation=1,
            expected_master_count=1,
            expected_chunk_count=1,
            status="queued",
        )
    except runner.ImportBatchDerivationRunnerError as exc:
        assert exc.code == "batch_runner_lease_lost"
    else:  # pragma: no cover - the safety assertion above must fire
        raise AssertionError("stale worker unexpectedly wrote through its old fence")
    run = db.fetchone(
        "SELECT lease_owner, fencing_token, state FROM import_batch_derivation_runs "
        "WHERE root_job_id=?",
        (root.job_id,),
    )
    assert run["lease_owner"] == "current"
    assert run["fencing_token"] == current.fencing_token
    assert run["state"] == "running"
    db.conn.close()


def test_revoked_frozen_source_fails_before_vector_enqueue(tmp_path: Path) -> None:
    db = Database(tmp_path / "revoked.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    db.execute("UPDATE source_registry SET status='revoked' WHERE source_id='source-1'")
    calls = {"enqueue": 0}

    def should_not_enqueue(*_args, **_kwargs):
        calls["enqueue"] += 1
        raise AssertionError("revoked source must fail before enqueue")

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="worker",
        enqueue_projection=should_not_enqueue,
    )

    assert result is not None and result["status"] == "failed"
    assert result["errorCode"] == "batch_runner_authority_rejected"
    assert calls["enqueue"] == 0
    assert db.fetchone(
        "SELECT status FROM knowledge_jobs WHERE id=?", (root.job_id,)
    )["status"] == "failed"
    db.conn.close()


def test_ready_empty_is_never_accepted_as_import_success(tmp_path: Path) -> None:
    db = Database(tmp_path / "ready-empty.db")
    _seed_batch(db, document_count=1)
    root = _register(db)

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="worker",
        enqueue_projection=lambda *_args, **_kwargs: {
            "jobId": "vpj-empty",
            "generation": 1,
            "status": "queued",
        },
        projection_status=lambda *_args, **_kwargs: {"status": "ready_empty"},
    )

    assert result is not None and result["status"] == "failed"
    assert result["errorCode"] == "batch_runner_ready_empty_rejected"
    assert db.fetchone(
        "SELECT status FROM import_batch_derivation_stage_receipts "
        "WHERE root_job_id=? AND stage=?",
        (root.job_id, runner.VECTOR_STAGE),
    )["status"] == "failed"
    db.conn.close()


def test_vector_receipt_completes_and_root_waits_for_fact_stage(tmp_path: Path) -> None:
    db = Database(tmp_path / "vector-complete.db")
    _seed_batch(db, document_count=2)
    root = _register(db)

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="worker",
        enqueue_projection=lambda *_args, **_kwargs: {
            "jobId": "vpj-ready",
            "generation": 7,
            "status": "queued",
        },
        projection_status=lambda *_args, **_kwargs: _ready_status(
            job_id="vpj-ready", generation=7, masters=2, chunks=2
        ),
        validate_projection=lambda *_args, **_kwargs: {
            "ready": True,
            "generation": 7,
            "masterCount": 2,
            "chunkCount": 2,
        },
    )

    assert result is not None and result["status"] == "ready_next"
    row = db.fetchone(
        "SELECT status, processed_items, last_error FROM knowledge_jobs WHERE id=?",
        (root.job_id,),
    )
    assert row["status"] == "registered"
    assert row["processed_items"] == 0
    assert row["last_error"] == "pending_required_stage:fact_extract"
    assert db.scalar(
        "SELECT COUNT(1) FROM import_batch_derivation_stage_receipts "
        "WHERE root_job_id=? AND status='blocked'",
        (root.job_id,),
    ) == len(runner.BLOCKED_STAGES)
    assert db.fetchone(
        "SELECT status FROM import_batch_derivation_stage_receipts "
        "WHERE root_job_id=? AND stage=?",
        (root.job_id, runner.FACT_STAGE),
    )["status"] == "pending"
    assert db.fetchone(
        "SELECT status FROM import_batch_derivation_stage_receipts "
        "WHERE root_job_id=? AND stage=?",
        (root.job_id, runner.VECTOR_STAGE),
    )["status"] == "completed"
    db.conn.close()


def test_confirmed_degraded_vector_projection_advances_only_after_physical_validation(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "vector-degraded-confirmed.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    validation_calls = {"count": 0}

    def validate(*_args, **_kwargs):
        validation_calls["count"] += 1
        return {
            "ready": True,
            "generation": 9,
            "masterCount": 1,
            "chunkCount": 1,
        }

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="worker",
        enqueue_projection=lambda *_args, **_kwargs: {
            "jobId": "vpj-degraded",
            "generation": 9,
            "status": "queued",
        },
        projection_status=lambda *_args, **_kwargs: {
            **_ready_status(
                job_id="vpj-degraded", generation=9, masters=1, chunks=1
            ),
            "status": "degraded",
        },
        validate_projection=validate,
    )

    assert result is not None and result["status"] == "ready_next"
    assert validation_calls["count"] == 1
    assert db.fetchone(
        "SELECT status FROM import_batch_derivation_stage_receipts "
        "WHERE root_job_id=? AND stage=?",
        (root.job_id, runner.VECTOR_STAGE),
    )["status"] == "completed"
    db.conn.close()


def test_degraded_vector_projection_with_failed_physical_validation_is_rejected(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "vector-degraded-invalid.db")
    _seed_batch(db, document_count=1)
    root = _register(db)

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="worker",
        enqueue_projection=lambda *_args, **_kwargs: {
            "jobId": "vpj-degraded-invalid",
            "generation": 10,
            "status": "queued",
        },
        projection_status=lambda *_args, **_kwargs: {
            **_ready_status(
                job_id="vpj-degraded-invalid", generation=10, masters=1, chunks=1
            ),
            "status": "degraded",
        },
        validate_projection=lambda *_args, **_kwargs: {
            "ready": False,
            "reason": "confirmed_chunk_point_set_mismatch",
            "generation": 10,
            "masterCount": 1,
            "chunkCount": 0,
        },
    )

    assert result is not None and result["status"] == "failed"
    assert result["errorCode"] == "batch_runner_vector_physical_validation_failed"
    assert db.fetchone(
        "SELECT status FROM import_batch_derivation_stage_receipts "
        "WHERE root_job_id=? AND stage=?",
        (root.job_id, runner.VECTOR_STAGE),
    )["status"] == "failed"
    db.conn.close()


def test_revoke_between_projection_and_commit_fails_postcheck(tmp_path: Path) -> None:
    db = Database(tmp_path / "revoke-postcheck.db")
    _seed_batch(db, document_count=1)
    root = _register(db)

    def revoke_during_physical_validation(*_args, **_kwargs):
        db.execute("UPDATE source_registry SET status='revoked' WHERE source_id='source-1'")
        return {
            "ready": True,
            "generation": 3,
            "masterCount": 1,
            "chunkCount": 1,
        }

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="worker",
        enqueue_projection=lambda *_args, **_kwargs: {
            "jobId": "vpj-race",
            "generation": 3,
            "status": "queued",
        },
        projection_status=lambda *_args, **_kwargs: _ready_status(
            job_id="vpj-race", generation=3, masters=1, chunks=1
        ),
        validate_projection=revoke_during_physical_validation,
    )

    assert result is not None and result["status"] == "failed"
    assert result["errorCode"] == "batch_runner_authority_rejected"
    assert db.fetchone(
        "SELECT status FROM import_batch_derivation_stage_receipts "
        "WHERE root_job_id=? AND stage=?",
        (root.job_id, runner.VECTOR_STAGE),
    )["status"] == "failed"
    db.conn.close()


def test_fact_zero_result_is_auditable_but_root_remains_incomplete(tmp_path: Path) -> None:
    db = Database(tmp_path / "fact-zero.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    _complete_vector(db, tmp_path, document_count=1)

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="fact-worker",
        fact_extractor_factory=lambda *_args: _StaticExtractor(_result()),
    )

    assert result is not None and result["status"] == "blocked"
    receipt = db.fetchone(
        "SELECT status, outcome, extraction_summary FROM import_batch_fact_source_receipts "
        "WHERE root_job_id=?",
        (root.job_id,),
    )
    assert receipt["status"] == "completed"
    assert receipt["outcome"] == "processed_zero_facts"
    assert receipt["extraction_summary"]
    assert db.fetchone(
        "SELECT status FROM import_batch_derivation_stage_receipts "
        "WHERE root_job_id=? AND stage=?",
        (root.job_id, runner.FACT_STAGE),
    )["status"] == "completed"
    root_row = db.fetchone(
        "SELECT status, processed_items, last_error FROM knowledge_jobs WHERE id=?",
        (root.job_id,),
    )
    assert root_row["status"] == "registered"
    assert root_row["processed_items"] == 0
    assert str(root_row["last_error"]).startswith("pending_required_stages:")
    db.conn.close()


def test_fact_error_and_missing_zero_summary_are_not_success(tmp_path: Path) -> None:
    for suffix, extraction_result, expected_code in (
        (
            "error",
            _result(failed=1, errors=["模型输出无法解析"]),
            "batch_runner_fact_result_failed",
        ),
        (
            "zero-no-summary",
            _result(summary=""),
            "batch_runner_zero_fact_summary_missing",
        ),
    ):
        db = Database(tmp_path / f"fact-{suffix}.db")
        _seed_batch(db, document_count=1)
        root = _register(db)
        _complete_vector(db, tmp_path, document_count=1)
        result = runner.process_next_import_batch_derivation_root(
            db,
            data_dir=tmp_path,
            worker_id=f"worker-{suffix}",
            fact_extractor_factory=lambda *_args, value=extraction_result: _StaticExtractor(value),
        )
        assert result is not None and result["status"] == "failed"
        assert result["errorCode"] == expected_code
        assert db.fetchone(
            "SELECT status FROM import_batch_derivation_stage_receipts "
            "WHERE root_job_id=? AND stage=?",
            (root.job_id, runner.FACT_STAGE),
        )["status"] == "failed"
        db.conn.close()


def test_revoke_during_fact_extraction_fails_postcheck(tmp_path: Path) -> None:
    db = Database(tmp_path / "fact-revoke-race.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    _complete_vector(db, tmp_path, document_count=1)

    def revoke(_kwargs) -> None:
        db.execute(
            "UPDATE source_registry SET status='revoked', lifecycle_version=2 "
            "WHERE source_id='source-1'"
        )

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="fact-worker",
        fact_extractor_factory=lambda *_args: _StaticExtractor(_result(), revoke),
    )

    assert result is not None and result["status"] == "failed"
    assert result["errorCode"] == "batch_runner_authority_rejected"
    assert db.fetchone(
        "SELECT status FROM import_batch_fact_source_receipts WHERE root_job_id=?",
        (root.job_id,),
    )["status"] == "failed"
    db.conn.close()


def test_new_document_version_cannot_reuse_frozen_fact_receipt(tmp_path: Path) -> None:
    db = Database(tmp_path / "fact-version-drift.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    _complete_vector(db, tmp_path, document_count=1)
    db.execute(
        "UPDATE knowledge_documents SET version_number=2 "
        "WHERE id='kd-1'"
    )
    calls = {"extract": 0}

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="fact-worker",
        fact_extractor_factory=lambda *_args: _StaticExtractor(
            _result(), lambda _kwargs: calls.__setitem__("extract", calls["extract"] + 1)
        ),
    )

    assert result is not None and result["status"] == "failed"
    assert result["errorCode"] in {
        "batch_runner_authority_rejected",
        "batch_runner_frozen_identity_changed",
    }
    assert calls["extract"] == 0
    db.conn.close()


def test_duplicate_fact_from_two_documents_keeps_one_fact_and_two_sources(tmp_path: Path) -> None:
    db = Database(tmp_path / "fact-two-sources.db")
    _seed_batch(db, document_count=2)
    root = _register(db)
    _complete_vector(db, tmp_path, document_count=2)

    first = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="fact-worker-1",
        fact_extractor_factory=lambda *_args: _PipelineExtractor(db),
    )
    second = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="fact-worker-2",
        fact_extractor_factory=lambda *_args: _PipelineExtractor(db),
    )

    assert first is not None and first["status"] == "waiting"
    assert second is not None and second["status"] == "blocked"
    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 1
    assert db.scalar("SELECT COUNT(1) FROM atomic_fact_source_evidence") == 2
    assert db.scalar(
        "SELECT COUNT(DISTINCT source_registry_id) FROM atomic_fact_source_evidence"
    ) == 2
    receipt_ids = {
        tuple(json.loads(str(row["fact_ids_json"])))
        for row in db.fetchall(
            "SELECT fact_ids_json FROM import_batch_fact_source_receipts "
            "WHERE root_job_id=? ORDER BY source_index",
            (root.job_id,),
        )
    }
    assert len(receipt_ids) == 1
    assert {
        int(row["invocation_count"])
        for row in db.fetchall(
            "SELECT invocation_count FROM import_batch_fact_source_receipts "
            "WHERE root_job_id=?",
            (root.job_id,),
        )
    } == {1}
    db.conn.close()


def test_crash_after_fact_write_replays_without_duplicate_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "fact-crash-replay.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    _complete_vector(db, tmp_path, document_count=1)
    real_complete = runner._complete_fact_source

    def crash_after_effect(*_args, **_kwargs):
        raise SystemExit("simulated crash after fact write")

    monkeypatch.setattr(runner, "_complete_fact_source", crash_after_effect)
    with pytest.raises(SystemExit):
        runner.process_next_import_batch_derivation_root(
            db,
            data_dir=tmp_path,
            worker_id="crashed-fact-worker",
            fact_extractor_factory=lambda *_args: _PipelineExtractor(db),
        )
    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 1
    db.execute(
        "UPDATE import_batch_derivation_runs SET lease_until=? WHERE root_job_id=?",
        (PAST, root.job_id),
    )
    assert runner.recover_expired_import_batch_derivation_claims(db) == 1
    monkeypatch.setattr(runner, "_complete_fact_source", real_complete)

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="recovered-fact-worker",
        fact_extractor_factory=lambda *_args: _PipelineExtractor(db),
    )

    assert result is not None and result["status"] == "blocked"
    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 1
    assert db.scalar("SELECT COUNT(1) FROM atomic_fact_source_evidence") == 1
    receipt = db.fetchone(
        "SELECT status, invocation_count, facts_skipped_duplicate "
        "FROM import_batch_fact_source_receipts WHERE root_job_id=?",
        (root.job_id,),
    )
    assert receipt["status"] == "completed"
    assert receipt["invocation_count"] == 2
    assert receipt["facts_skipped_duplicate"] == 1
    db.conn.close()


def test_batch_factory_disables_per_fact_global_fanout(tmp_path: Path) -> None:
    db = Database(tmp_path / "fact-no-fanout.db")
    extractor = runner._default_fact_extractor(db, object())
    assert extractor._pipeline._ai is None
    assert extractor._pipeline._v25_auto_derive is False
    assert extractor._pipeline._v25_auto_conflict is False
    assert runner.FACT_STAGE not in runner.BLOCKED_STAGES
    db.conn.close()


def test_batch_model_call_runs_outside_write_transaction_and_checks_lease_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "fact-network-boundary.db")
    _seed_batch(db, document_count=1)
    extractor = runner._default_fact_extractor(db, object())
    model_transaction_states: list[tuple[bool, bool]] = []
    guard_transaction_states: list[tuple[bool, bool]] = []

    def fake_model_call(**_kwargs):
        model_transaction_states.append((db._in_transaction, db.conn.in_transaction))
        return {
            "extracted_facts": [],
            "skipped_general_count": 0,
            "extraction_summary": "没有可写事实",
        }

    def authority_guard() -> None:
        guard_transaction_states.append((db._in_transaction, db.conn.in_transaction))

    monkeypatch.setattr(extractor, "_call_llm", fake_model_call)
    result = extractor.extract_from_document(
        v2_document_id="v2doc-1",
        ai_session_id="network-boundary-test",
        client_id_override="client-a",
        authoritative_source_registry_id="source-1",
        authoritative_source_lifecycle_version=1,
        authoritative_source_content_hash="source-content-1",
        authority_write_guard=authority_guard,
    )

    assert result.errors == []
    assert model_transaction_states == [(False, False)]
    assert guard_transaction_states[:2] == [(False, False), (False, False)]
    db.conn.close()


def test_document_extractor_rejects_cross_client_override_before_model_call(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "fact-cross-client.db")
    _seed_batch(db, document_count=1)
    extractor = DocumentLLMExtractor(db, None)

    result = extractor.extract_from_document(
        v2_document_id="v2doc-1",
        ai_session_id="cross-client-test",
        client_id_override="different-client",
    )

    assert result.facts_written == 0
    assert result.errors == ["v2_document does not belong to the requested client"]
    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 0
    db.conn.close()


def test_fact_remains_active_while_any_authoritative_evidence_is_active(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "fact-multi-source-lifecycle.db")
    _seed_batch(db, document_count=2)
    _register(db)
    _complete_vector(db, tmp_path, document_count=2)
    for index in (1, 2):
        runner.process_next_import_batch_derivation_root(
            db,
            data_dir=tmp_path,
            worker_id=f"fact-worker-{index}",
            fact_extractor_factory=lambda *_args: _PipelineExtractor(db),
        )
    fact_id = str(db.fetchone("SELECT id FROM atomic_facts")["id"])

    db.execute(
        "UPDATE source_registry SET status='revoked', lifecycle_version=2 "
        "WHERE source_id='source-1'"
    )
    db.run_in_transaction(
        lambda conn: source_lifecycle._revoke_facts_for_sources(
            conn, source_ids=["source-1"], command_id="revoke-1"
        ),
        mode="IMMEDIATE",
    )
    assert db.fetchone("SELECT status FROM atomic_facts WHERE id=?", (fact_id,))["status"] == "active"

    db.execute(
        "UPDATE source_registry SET status='revoked', lifecycle_version=2 "
        "WHERE source_id='source-2'"
    )
    db.run_in_transaction(
        lambda conn: source_lifecycle._revoke_facts_for_sources(
            conn, source_ids=["source-2"], command_id="revoke-2"
        ),
        mode="IMMEDIATE",
    )
    assert db.fetchone("SELECT status FROM atomic_facts WHERE id=?", (fact_id,))["status"] == "source_revoked"

    db.execute(
        "UPDATE source_registry SET status='active', lifecycle_version=3 "
        "WHERE source_id='source-1'"
    )
    db.run_in_transaction(
        lambda conn: source_lifecycle._restore_facts_for_sources(
            conn, source_ids=["source-1"], command_id="revoke-1", searchable=1
        ),
        mode="IMMEDIATE",
    )
    assert db.fetchone("SELECT status FROM atomic_facts WHERE id=?", (fact_id,))["status"] == "active"
    assert db.fetchone(
        "SELECT source_lifecycle_version FROM atomic_fact_source_evidence "
        "WHERE fact_id=? AND source_registry_id='source-1'",
        (fact_id,),
    )["source_lifecycle_version"] == 3
    db.conn.close()


def test_authoritative_same_value_at_different_times_remains_two_facts(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "fact-time-anchor.db")
    _seed_batch(db, document_count=2)
    pipeline = IngestPipeline(
        db, ai=None, v25_auto_derive=False, v25_auto_conflict=False
    )

    def ingest(number: int, time_anchor: str):
        return pipeline.ingest(
            IngestRequest(
                path="workbench_file",
                client_id="client-a",
                subject_text="示例仁慈基金会",
                attribute="年度目标",
                value_text="服务一万名儿童",
                metadata=IngestMetadata(
                    source_type="client_internal_doc",
                    content_role="plan",
                    actor_type="ai_agent",
                    actor_id=f"time-{number}",
                    time_anchor=time_anchor,
                ),
                source_v2_document_id=f"v2doc-{number}",
                authoritative_source_registry_id=f"source-{number}",
                authoritative_source_lifecycle_version=1,
                authoritative_source_content_hash=f"source-content-{number}",
            )
        )

    first = ingest(1, "2025")
    second = ingest(2, "2026")

    assert first.written is True and second.written is True
    assert first.fact_id != second.fact_id
    assert second.update_relation == "complement"
    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 2
    db.conn.close()


def test_authoritative_extractor_rolls_back_whole_document_on_mid_write_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "fact-document-atomic.db")
    _seed_batch(db, document_count=1)
    extractor = DocumentLLMExtractor(
        db,
        None,
        ingest_pipeline=IngestPipeline(
            db, ai=None, v25_auto_derive=False, v25_auto_conflict=False
        ),
    )
    monkeypatch.setattr(
        extractor,
        "_call_llm",
        lambda **_kwargs: {
            "extracted_facts": [
                {
                    "subject_text": "示例仁慈基金会",
                    "attribute": "目标一",
                        "value_text": "服务儿童",
                        "content_role": "plan",
                        "evidence_text": "原文一",
                        "time_anchor": "2026-07-21",
                },
                {
                    "subject_text": "示例仁慈基金会",
                    "attribute": "目标二",
                        "value_text": "培养教师",
                        "content_role": "plan",
                        "evidence_text": "原文二",
                        "time_anchor": "2026-07-22",
                },
            ],
            "skipped_general_count": 0,
            "extraction_summary": "两条事实",
        },
    )
    guard_calls = 0

    def guard() -> None:
        nonlocal guard_calls
        guard_calls += 1
        if guard_calls == 5:
            raise RuntimeError("lease replaced between facts")

    result = extractor.extract_from_document(
        v2_document_id="v2doc-1",
        ai_session_id="document-atomic",
        client_id_override="client-a",
        authoritative_source_registry_id="source-1",
        authoritative_source_lifecycle_version=1,
        authoritative_source_content_hash="source-content-1",
        authority_write_guard=guard,
    )

    assert result.facts_failed == 1
    assert result.facts_written == 0
    assert result.fact_ids == []
    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 0
    assert db.scalar("SELECT COUNT(1) FROM atomic_fact_source_evidence") == 0
    db.conn.close()


def test_batch_managed_document_never_uses_legacy_fact_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "fact-single-lane.db")
    _seed_batch(db, document_count=1)
    assert local_router.document_uses_batch_fact_derivation(db, "v2doc-1") is True
    routed = local_router.route_document_for_local_inference(db, "v2doc-1")
    assert routed["factExtract"] == 0

    called = False

    def forbidden_extract(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("legacy extractor must not run")

    monkeypatch.setattr(
        DocumentLLMExtractor, "extract_from_document", forbidden_extract
    )
    result = fact_extract_runner.process(
        db,
        None,
        {
            "knowledge_document_id": "kd-1",
            "client_id": "client-a",
            "payload_json": json.dumps(
                {
                    "source_v2_document_id": "v2doc-1",
                    "source_client_id": "client-a",
                }
            ),
        },
    )

    assert called is False
    assert result["status"] == "superseded_by_import_batch_derivation"
    assert result["factsWritten"] == 0
    db.conn.close()


def test_revoked_nonbatch_document_cannot_enter_legacy_fact_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revoked historical document must fail before any model invocation."""
    db = Database(tmp_path / "revoked-legacy-fact-lane.db")
    _seed_batch(db, document_count=1)
    db.execute(
        "UPDATE document_activation_outbox SET import_id='' WHERE v2_document_id='v2doc-1'"
    )
    db.execute(
        "UPDATE documents SET lifecycle_status='revoked', is_searchable=0 WHERE id='doc-1'"
    )
    db.execute(
        "UPDATE v2_documents SET lifecycle_status='revoked', is_searchable=0 WHERE id='v2doc-1'"
    )
    db.execute(
        "UPDATE source_registry SET status='revoked', lifecycle_version=2 "
        "WHERE source_id='source-1'"
    )

    called = False

    def forbidden_extract(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("revoked document must fail before extraction")

    monkeypatch.setattr(
        DocumentLLMExtractor, "extract_from_document", forbidden_extract
    )
    with pytest.raises(ActiveQueryableError, match="停止"):
        fact_extract_runner.process(
            db,
            None,
            {
                "knowledge_document_id": "kd-1",
                "client_id": "client-a",
                "payload_json": json.dumps(
                    {
                        "source_v2_document_id": "v2doc-1",
                        "source_client_id": "client-a",
                    }
                ),
            },
        )

    assert called is False
    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 0
    db.conn.close()


def test_reconciled_legacy_fact_lane_receives_frozen_authority_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "active-legacy-fact-lane.db")
    _seed_batch(db, document_count=1)
    db.execute(
        "UPDATE document_activation_outbox SET import_id='' WHERE v2_document_id='v2doc-1'"
    )
    db.execute("DELETE FROM import_activation_attempts WHERE document_id='doc-1'")
    db.execute("UPDATE knowledge_documents SET import_batch_id=NULL WHERE id='kd-1'")
    db.execute(
        """
        INSERT INTO legacy_document_authority_allowlist(
            document_id, client_id, contract_version, reason, approved_by, approved_at
        ) VALUES('doc-1', 'client-a', 'legacy-active-queryable-v1',
                 'test reconciliation', 'test', ?)
        """,
        (NOW,),
    )
    captured: dict[str, object] = {}

    def capture_extract(_self, **kwargs):
        captured.update(kwargs)
        kwargs["authority_write_guard"]()
        return SimpleNamespace(
            facts_written=0,
            facts_skipped_duplicate=0,
            facts_skipped_general=0,
            facts_failed=0,
            update_relations={},
            layer_coverage={},
            extraction_summary="no facts",
            errors=[],
        )

    monkeypatch.setattr(DocumentLLMExtractor, "extract_from_document", capture_extract)
    result = fact_extract_runner.process(
        db,
        None,
        {
            "knowledge_document_id": "kd-1",
            "client_id": "client-a",
            "payload_json": json.dumps(
                {
                    "source_v2_document_id": "v2doc-1",
                    "source_client_id": "client-a",
                }
            ),
        },
    )

    assert result["factsWritten"] == 0
    assert captured["authoritative_source_registry_id"] == "source-1"
    assert captured["authoritative_source_lifecycle_version"] == 1
    assert captured["authoritative_source_content_hash"] == "source-content-1"
    assert callable(captured["authority_write_guard"])
    db.conn.close()


def test_legacy_fact_guard_rejects_revoke_after_model_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "legacy-fact-midflight-revoke.db")
    _seed_batch(db, document_count=1)
    db.execute(
        "UPDATE document_activation_outbox SET import_id='' WHERE v2_document_id='v2doc-1'"
    )

    def revoke_then_attempt_write(_self, **kwargs):
        db.execute(
            "UPDATE documents SET lifecycle_status='revoked', is_searchable=0 "
            "WHERE id='doc-1'"
        )
        db.execute(
            "UPDATE v2_documents SET lifecycle_status='revoked', is_searchable=0 "
            "WHERE id='v2doc-1'"
        )
        db.execute(
            "UPDATE source_registry SET status='revoked', lifecycle_version=2 "
            "WHERE source_id='source-1'"
        )
        kwargs["authority_write_guard"]()
        raise AssertionError("authority guard must reject the revoked source")

    monkeypatch.setattr(
        DocumentLLMExtractor, "extract_from_document", revoke_then_attempt_write
    )
    with pytest.raises(ActiveQueryableError, match="停止"):
        fact_extract_runner.process(
            db,
            None,
            {
                "knowledge_document_id": "kd-1",
                "client_id": "client-a",
                "payload_json": json.dumps(
                    {
                        "source_v2_document_id": "v2doc-1",
                        "source_client_id": "client-a",
                    }
                ),
            },
        )

    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 0
    db.conn.close()


def test_fact_source_receipt_rejects_unbound_reported_fact(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "fact-ghost-receipt.db")
    _seed_batch(db, document_count=1)
    _register(db)
    _complete_vector(db, tmp_path, document_count=1)

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="ghost-fact-worker",
        fact_extractor_factory=lambda *_args: _StaticExtractor(
            _result(
                written=1,
                fact_ids=["af_ghost"],
                summary="伪造的事实完成回执",
            )
        ),
    )

    assert result is not None and result["status"] == "failed"
    assert result["errorCode"] == "batch_runner_fact_effect_receipt_invalid"
    receipt = db.fetchone(
        "SELECT status, error_code FROM import_batch_fact_source_receipts "
        "WHERE root_job_id=(SELECT id FROM knowledge_jobs LIMIT 1)"
    )
    assert receipt["status"] == "failed"
    assert receipt["error_code"] == "batch_runner_fact_effect_receipt_invalid"
    db.conn.close()


def test_expired_fact_worker_cannot_write_after_replacement_claims_root(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "fact-stale-write-fence.db")
    _seed_batch(db, document_count=1)
    root = _register(db)
    _complete_vector(db, tmp_path, document_count=1)

    result = runner.process_next_import_batch_derivation_root(
        db,
        data_dir=tmp_path,
        worker_id="stale-fact-worker",
        fact_extractor_factory=lambda *_args: _ExpiredThenReclaimedExtractor(
            db, root.job_id
        ),
    )

    assert result is not None and result["status"] == "stale"
    assert result["errorCode"] == "batch_runner_lease_lost"
    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 0
    assert db.scalar("SELECT COUNT(1) FROM atomic_fact_source_evidence") == 0
    current = db.fetchone(
        "SELECT state, lease_owner FROM import_batch_derivation_runs WHERE root_job_id=?",
        (root.job_id,),
    )
    assert current["state"] == "running"
    assert current["lease_owner"] == "replacement-fact-worker"
    db.conn.close()


def test_authoritative_fact_evidence_rejects_cross_client_document(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "fact-evidence-cross-client.db")
    _seed_batch(db, document_count=1)
    pipeline = IngestPipeline(
        db, ai=None, v25_auto_derive=False, v25_auto_conflict=False
    )
    db.execute(
        "INSERT INTO clients(id, sandbox_id, name, alias, domain, type, intro, stage, "
        "created_at, updated_at) VALUES('client-b', 'sandbox-a', 'B', '', '', '', '', "
        "'active', ?, ?)",
        (PAST, PAST),
    )
    db.execute(
        "UPDATE source_registry SET client_id='client-b' WHERE source_id='source-1'"
    )

    with pytest.raises(ValueError, match="证据文档不存在或不属于当前客户"):
        pipeline.ingest(
            IngestRequest(
                path="workbench_file",
                client_id="client-b",
                subject_text="客户隔离",
                attribute="验证",
                value_text="不能跨客户绑定",
                metadata=IngestMetadata(
                    source_type="client_internal_doc",
                    content_role="fact",
                    actor_type="ai_agent",
                    actor_id="scope-test",
                ),
                source_v2_document_id="v2doc-1",
                authoritative_source_registry_id="source-1",
                authoritative_source_lifecycle_version=1,
                authoritative_source_content_hash="source-content-1",
            )
        )
    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 0
    assert db.scalar("SELECT COUNT(1) FROM atomic_fact_source_evidence") == 0
    db.conn.close()


def test_concurrent_authoritative_fact_ingest_has_one_stable_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "fact-concurrent-dedup.db"
    db_one = Database(db_path)
    _seed_batch(db_one, document_count=2)
    db_two = Database(db_path)
    pipeline_one = IngestPipeline(
        db_one, ai=None, v25_auto_derive=False, v25_auto_conflict=False
    )
    pipeline_two = IngestPipeline(
        db_two, ai=None, v25_auto_derive=False, v25_auto_conflict=False
    )
    barrier = threading.Barrier(2)
    original_detect = ingest_module.detect_update_relation

    def synchronized_detect(**kwargs):
        verdict = original_detect(**kwargs)
        barrier.wait(timeout=5)
        return verdict

    monkeypatch.setattr(ingest_module, "detect_update_relation", synchronized_detect)

    def request(number: int) -> IngestRequest:
        return IngestRequest(
            path="workbench_file",
            client_id="client-a",
            subject_text="示例仁慈基金会",
            attribute="年度目标",
            value_text="服务一万名儿童",
            metadata=IngestMetadata(
                source_type="client_internal_doc",
                content_role="plan",
                actor_type="ai_agent",
                actor_id=f"concurrent-{number}",
            ),
            source_v2_document_id=f"v2doc-{number}",
            evidence_text=f"资料 {number}",
            authoritative_source_registry_id=f"source-{number}",
            authoritative_source_lifecycle_version=1,
            authoritative_source_content_hash=f"source-content-{number}",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(pipeline_one.ingest, request(1))
        second_future = pool.submit(pipeline_two.ingest, request(2))
        results = [first_future.result(timeout=10), second_future.result(timeout=10)]

    assert {result.written for result in results} == {True, False}
    assert len({result.fact_id for result in results}) == 1
    assert db_one.scalar("SELECT COUNT(1) FROM atomic_facts") == 1
    assert db_one.scalar("SELECT COUNT(1) FROM atomic_fact_source_evidence") == 2
    db_two.conn.close()
    db_one.conn.close()
