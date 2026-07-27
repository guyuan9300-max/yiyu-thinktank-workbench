from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.import_batch_derivation_runner import (  # noqa: E402
    recover_expired_import_batch_derivation_claims,
)
from app.services.ingest_pipeline import IngestPipeline  # noqa: E402
from app.services.data_center_ingest_outbox import (  # noqa: E402
    recover_interrupted_data_center_ingest_outbox,
)
from app.services.data_center_schema import inspect_data_center_schema  # noqa: E402
from app.services.runtime_schema_contracts import (  # noqa: E402
    RUNTIME_SCHEMA_CONTRACTS,
    RuntimeSchemaContractError,
    assert_runtime_schema_contracts,
    require_runtime_schema_contract,
)
from app.services.team_sync_executor import get_sync_stats  # noqa: E402
from app.services.vector_projection import recover_expired_vector_projection_jobs  # noqa: E402
from app.services.workspace_context_refresh import (  # noqa: E402
    recover_stale_workspace_context_refresh_events,
)


DDL_ACTIONS = {
    getattr(sqlite3, name)
    for name in (
        "SQLITE_CREATE_INDEX",
        "SQLITE_CREATE_TABLE",
        "SQLITE_CREATE_TRIGGER",
        "SQLITE_CREATE_VIEW",
        "SQLITE_DROP_INDEX",
        "SQLITE_DROP_TABLE",
        "SQLITE_DROP_TRIGGER",
        "SQLITE_DROP_VIEW",
        "SQLITE_ALTER_TABLE",
    )
    if hasattr(sqlite3, name)
}


def _deny_ddl(action: int, *_args: object) -> int:
    return sqlite3.SQLITE_DENY if action in DDL_ACTIONS else sqlite3.SQLITE_OK


def test_fresh_database_bootstrap_declares_every_runtime_contract(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")

    assert_runtime_schema_contracts(db)
    assert len(RUNTIME_SCHEMA_CONTRACTS) >= 14


def test_sealed_runtime_recovery_and_status_paths_execute_zero_ddl(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.conn.set_authorizer(_deny_ddl)

    assert_runtime_schema_contracts(db)
    assert recover_expired_vector_projection_jobs(db) == 0
    assert recover_expired_import_batch_derivation_claims(db) == 0
    assert recover_stale_workspace_context_refresh_events(db) == {
        "runningRecoveredCompleted": 0,
        "runningRecoveredFailed": 0,
        "queuedRecoveredFailed": 0,
    }
    assert get_sync_stats(
        db,
        organization_id="org-contract-test",
        sandbox_id="sbx-contract-test",
        cloud_instance_id="cloud-contract-test",
    ) == {"pending": 0, "synced": 0, "failed": 0, "total": 0}
    assert recover_interrupted_data_center_ingest_outbox(db) == 0
    assert inspect_data_center_schema(db)["errors"] == []


def test_missing_runtime_structure_fails_closed_without_auto_repair(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    contract = next(
        item for item in RUNTIME_SCHEMA_CONTRACTS if item.name == "vector-projection.v1"
    )
    db.execute("DROP TABLE vector_projection_receipts")
    db.conn.set_authorizer(_deny_ddl)

    with pytest.raises(RuntimeSchemaContractError, match="missing-table"):
        require_runtime_schema_contract(db, contract)

    assert db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vector_projection_receipts'"
    ) is None


def test_missing_fact_authority_structure_fails_closed_without_auto_repair(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    contract = next(item for item in RUNTIME_SCHEMA_CONTRACTS if item.name == "fact-authority.v1")
    db.execute("DROP TABLE atomic_fact_source_evidence")
    db.conn.set_authorizer(_deny_ddl)

    with pytest.raises(RuntimeSchemaContractError, match="missing-table"):
        require_runtime_schema_contract(db, contract)

    assert db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='atomic_fact_source_evidence'"
    ) is None


def test_ingest_pipeline_schema_gate_executes_zero_ddl_after_seal(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.conn.set_authorizer(_deny_ddl)

    IngestPipeline(db, ensure_v23_schema=True, v25_auto_derive=False, v25_auto_conflict=False)


def test_application_startup_after_schema_seal_executes_zero_ddl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    monkeypatch.setenv("YIYU_LAB_MODE", "0")
    app = create_app(tmp_path / "runtime")
    db = app.state.app_state.db
    db.conn.set_authorizer(_deny_ddl)

    with TestClient(app) as client:
        response = client.get("/api/v1/health")

    assert response.status_code in {200, 404}
    assert_runtime_schema_contracts(db)


def test_import_worker_uses_require_gates_not_schema_installers() -> None:
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(
        encoding="utf-8"
    )
    worker_start = source.index("def process_knowledge_job(")
    worker_end = source.index("def knowledge_worker_loop(", worker_start)
    worker_source = source[worker_start:worker_end]

    forbidden = (
        "ensure_source_lifecycle_schema(state.db)",
        "ensure_source_versioning_schema(state.db)",
        "ensure_import_activation_attempt_schema(state.db)",
        "ensure_document_activation_outbox_schema(state.db)",
    )
    assert all(item not in worker_source for item in forbidden)
    assert "require_source_lifecycle_schema(state.db)" in worker_source
    assert "require_import_activation_attempt_schema(state.db)" in worker_source


def test_runtime_data_paths_do_not_reinstall_declared_data_center_schemas() -> None:
    services = Path(__file__).resolve().parents[1] / "app" / "services"
    expected_single_definition = {
        "data_center_ingest.py": "ensure_data_center_ingest_schema(",
        "data_center_proposal.py": "ensure_data_center_proposal_draft_schema(",
        "data_center_sync.py": "ensure_data_center_sync_schema(",
        "data_center_shadow.py": "ensure_data_center_shadow_schema(",
        "evidence_quality_store.py": "ensure_evidence_quality_annotation_schema(",
        "certified_corpus_import.py": "ensure_certified_import_authority_schema(",
    }
    for filename, installer_call in expected_single_definition.items():
        source = (services / filename).read_text(encoding="utf-8")
        assert source.count(installer_call) == 1, filename


def test_fact_runtime_paths_require_schema_instead_of_installing_it() -> None:
    services = Path(__file__).resolve().parents[1] / "app" / "services"
    runtime_files = (
        services / "ingest_pipeline.py",
        services / "smart_file_import.py",
        services / "contradiction_detector.py",
        services / "source_lifecycle.py",
    )
    forbidden = (
        "ALTER TABLE atomic_facts",
        "CREATE TABLE IF NOT EXISTS atomic_fact_source_evidence",
        "CREATE INDEX IF NOT EXISTS idx_atomic_fact_source_evidence",
        "ensure_confidence_schema(",
        "ensure_ch(",
        "ensure_source_schema(",
    )
    for path in runtime_files:
        source = path.read_text(encoding="utf-8")
        scanned_source = source
        if path.name == "source_lifecycle.py":
            scanned_source = source[source.index("def resolve_document_source_targets("):]
        assert all(item not in scanned_source for item in forbidden), path.name
        assert "require_fact_authority_schema" in source


def test_application_startup_requires_declared_support_schemas_instead_of_installing_them() -> None:
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(
        encoding="utf-8"
    )
    app_factory_start = source.index("def create_app(")
    app_factory_source = source[app_factory_start:]

    assert "ensure_bot_schema(state.db)" not in app_factory_source
    assert "module_dna_service.ensure_schema(state.db.conn)" not in app_factory_source
    assert "require_bot_schema(state.db)" in app_factory_source
    assert "module_dna_service.require_schema(state.db.conn)" in app_factory_source
