"""P0 smart-import runtime gates.

These tests pin the executable counterexample from the 2026-07-20 candidate
runtime review: a copied file must never outlive a failed authoritative write,
and zero successful document rows must never be translated into frontend
success.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID, ensure_sandbox_registry
from app.services.smart_file_import import (
    SmartImportActivationUnavailable,
    commit_session,
)
from app.services.smart_import_postprocess import run_smart_import_postprocess
from tests.verified_workspace import bind_verified_organization_identity


NOW = "2026-07-20T00:00:00+00:00"
REQUIRED_DOCUMENT_COLUMNS = {
    "document_role",
    "subject_entity_name",
    "import_story_session_id",
}


def _database(path: Path) -> Database:
    db = Database(path)
    ensure_sandbox_registry(db)
    return db


def _insert_client(db: Database, *, client_id: str = "client_smart_gate") -> None:
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '智能导入红门客户', '红门', '测试', '公益组织', '',
                 'active', ?, ?)
        """,
        (client_id, DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
    )


def _insert_session_and_file(
    db: Database,
    *,
    source_path: Path,
    client_id: str = "client_smart_gate",
    session_id: str = "session_smart_gate",
) -> None:
    db.execute(
        """
        INSERT INTO import_story_sessions(
            id, sandbox_id, client_id, narrator_user_id, title, status,
            total_chunks, total_files, created_at, updated_at
        ) VALUES(?, ?, ?, 'user_smart_gate', '智能导入红门', 'ready_for_review',
                 0, 1, ?, ?)
        """,
        (session_id, DEFAULT_LOCAL_SANDBOX_ID, client_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO import_staged_files(
            id, session_id, original_filename, storage_path, size_bytes,
            mime_type, role_override, upload_at
        ) VALUES('staged_smart_gate', ?, '真实资料.txt', ?, ?, 'text/plain',
                 'client_owned', ?)
        """,
        (session_id, str(source_path), source_path.stat().st_size, NOW),
    )


def _empty_import_plan() -> dict:
    return {
        "entities": [],
        "opinions": [],
        "commitments": [],
        "risk_signals": [],
        "events": [],
        "files_classified": [],
    }


def _make_api_client(data_dir: Path) -> TestClient:
    return TestClient(create_app(data_dir), raise_server_exceptions=False)


def _create_verified_workspace(client: TestClient) -> None:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": "smart-import-runtime-red-gate",
            "cloudApiUrl": "https://smart-import-runtime-red-gate.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id="org_smart_import_runtime_red_gate",
        user_id="user_smart_import_runtime_red_gate",
        online=False,
    )


def _create_api_client_record(client: TestClient) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "智能导入 API 红门客户",
            "alias": "",
            "domain": "smart-import-runtime-red-gate",
            "type": "公益组织",
            "intro": "只用于一次性测试",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_api_session(client: TestClient, client_id: str) -> str:
    response = client.post(
        "/api/v1/smart-import/sessions",
        json={"clientId": client_id, "title": "错误不得伪装成功"},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["session"]["id"])


def test_startup_migration_adds_required_smart_import_document_columns(
    tmp_path: Path,
) -> None:
    """A database born before the contract must become writable at startup."""

    db_path = tmp_path / "legacy-smart-import.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE documents(
                id TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                folder_id TEXT,
                title TEXT NOT NULL,
                path TEXT NOT NULL,
                original_source_path TEXT,
                kind TEXT NOT NULL,
                source TEXT NOT NULL,
                excerpt TEXT NOT NULL,
                tags_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO documents(
                id, client_id, title, path, kind, source, excerpt, tags_json, created_at
            ) VALUES('legacy_doc', 'legacy_client', '旧资料', '/legacy.txt', 'file',
                     'file', '', '[]', ?)
            """,
            (NOW,),
        )

    db = Database(db_path)
    try:
        columns = {
            str(row["name"]): row
            for row in db.fetchall("PRAGMA table_info(documents)")
        }
        assert REQUIRED_DOCUMENT_COLUMNS.issubset(columns)
        assert columns["document_role"]["notnull"] == 1
        assert columns["document_role"]["dflt_value"] == "'unknown'"
        assert columns["subject_entity_name"]["notnull"] == 1
        assert columns["subject_entity_name"]["dflt_value"] == "''"
        legacy = db.fetchone(
            """
            SELECT document_role, subject_entity_name, import_story_session_id
              FROM documents WHERE id='legacy_doc'
            """
        )
        assert legacy is not None
        assert tuple(legacy) == ("unknown", "", None)
    finally:
        db.conn.close()


def test_missing_standard_activation_adapter_preserves_retryable_session_and_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw parser injection must never substitute for the authority pipeline."""

    db = _database(tmp_path / "insert-failure.db")
    source_path = tmp_path / "upload" / "真实资料.txt"
    source_path.parent.mkdir(parents=True)
    source_path.write_text("用于智能导入原子性测试", encoding="utf-8")
    _insert_client(db)
    _insert_session_and_file(db, source_path=source_path)
    monkeypatch.setattr(
        "app.services.smart_file_import.aggregate_session_to_plan",
        lambda *_args, **_kwargs: _empty_import_plan(),
    )

    try:
        with pytest.raises(SmartImportActivationUnavailable, match="统一资料激活服务"):
            commit_session(
                db,
                None,
                sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
                session_id="session_smart_gate",
                data_dir=tmp_path / "runtime-data",
                background_work_dispatcher=object(),
                background_work_registry=object(),
                ingest_document_fn=lambda *_args, **_kwargs: {"legacy": True},
            )

        session = db.fetchone(
            "SELECT status, imported_at FROM import_story_sessions WHERE id='session_smart_gate'"
        )
        staged = db.fetchone(
            """
            SELECT document_id, document_inserted_at
              FROM import_staged_files WHERE id='staged_smart_gate'
            """
        )
        copied_files = list((tmp_path / "runtime-data" / "client_workspace").rglob("*"))
        assert session is not None
        assert tuple(session) == ("ready_for_review", None)
        assert staged is not None
        assert tuple(staged) == (None, None)
        assert db.scalar("SELECT COUNT(*) FROM documents") == 0
        assert db.scalar("SELECT COUNT(*) FROM knowledge_jobs") == 0
        assert [path for path in copied_files if path.is_file()] == []
        assert source_path.exists(), "失败补偿不得误删用户上传的源文件"
    finally:
        db.conn.close()


def test_staged_file_without_document_is_not_postprocess_not_required(
    tmp_path: Path,
) -> None:
    """A non-empty import denominator cannot collapse to the successful zero."""

    db = _database(tmp_path / "postprocess-denominator.db")
    source_path = tmp_path / "staged" / "未落库资料.txt"
    source_path.parent.mkdir(parents=True)
    source_path.write_text("待落库", encoding="utf-8")
    _insert_client(db)
    _insert_session_and_file(db, source_path=source_path)
    expected_documents = int(
        db.scalar(
            "SELECT COUNT(*) FROM import_staged_files WHERE session_id='session_smart_gate'"
        )
        or 0
    )

    try:
        result = run_smart_import_postprocess(
            db,
            session_id="session_smart_gate",
            client_id="client_smart_gate",
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            expected_documents=expected_documents,
        )
        assert expected_documents == 1
        assert result.complete is False
        assert result.status != "not_required"
        assert result.status == "queued"
        assert "0/1" in str(result.error)
    finally:
        db.conn.close()


def test_commit_api_never_returns_or_caches_success_when_stats_have_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The HTTP contract must reject a non-empty per-file error list."""

    with _make_api_client(tmp_path / "api") as client:
        _create_verified_workspace(client)
        client_id = _create_api_client_record(client)
        session_id = _create_api_session(client, client_id)

        monkeypatch.setattr(
            "app.services.smart_file_import.commit_session",
            lambda *_args, **_kwargs: {
                "entities_created": 0,
                "atomic_facts_created": 0,
                "commitments_created": 0,
                "risk_signals_created": 0,
                "events_created": 0,
                "documents_created": 0,
                "errors": ["file '真实资料.txt': injected INSERT failure"],
                "ingest_job_id": "",
                "ingest_pending_count": 0,
            },
        )

        response = client.post(
            f"/api/v1/smart-import/sessions/{session_id}/commit",
            headers={"Idempotency-Key": "stats-errors-must-fail"},
        )
        payload = response.json()
        db = client.app.state.app_state.db
        session = db.fetchone(
            "SELECT status, imported_at FROM import_story_sessions WHERE id=?",
            (session_id,),
        )
        cached_successes = int(
            db.scalar(
                """
                SELECT COUNT(*) FROM idempotency_keys_v25
                 WHERE key LIKE '%stats-errors-must-fail%'
                   AND outcome_json LIKE '%\"ok\": true%'
                """
            )
            or 0
        )

        assert response.status_code >= 500, response.text
        assert payload.get("ok") is not True
        assert session is not None
        assert session["status"] != "imported"
        assert session["imported_at"] is None
        assert cached_successes == 0
