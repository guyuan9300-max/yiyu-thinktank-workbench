"""Focused gates for the smart-import -> standard activation hand-off."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest

from app.db import Database
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID, ensure_sandbox_registry
from app.services.smart_file_import import (
    SmartImportActivationReceiptError,
    SmartImportActivationUnavailable,
    _run_bg_activation_files_scoped,
    _require_authoritative_activation_receipt,
    commit_session,
)


NOW = "2026-07-22T00:00:00+00:00"


class _CapturedRegistry:
    def __init__(self) -> None:
        self.target = None

    def start_thread(self, *, name, target, daemon):  # noqa: ANN001
        assert name.startswith("smart-import-activate-")
        assert daemon is True
        self.target = target


class _ScopedAI:
    @contextmanager
    def use_sandbox(self, sandbox_id: str):
        assert sandbox_id == DEFAULT_LOCAL_SANDBOX_ID
        yield


def _db_with_pending_file(tmp_path: Path) -> tuple[Database, Path]:
    db = Database(tmp_path / "app.db")
    ensure_sandbox_registry(db)
    db.execute(
        """INSERT INTO clients(
               id, sandbox_id, name, alias, domain, type, intro, stage,
               created_at, updated_at
           ) VALUES('client_adapter', ?, '适配器客户', '', '', '公益组织', '',
                    'active', ?, ?)""",
        (DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
    )
    db.execute(
        """INSERT INTO import_story_sessions(
               id, sandbox_id, client_id, narrator_user_id, title, status,
               total_chunks, total_files, created_at, updated_at
           ) VALUES('session_adapter', ?, 'client_adapter', 'user_adapter',
                    '适配器会话', 'ready_for_review', 0, 1, ?, ?)""",
        (DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
    )
    source = tmp_path / "staging" / "真实资料.txt"
    source.parent.mkdir(parents=True)
    source.write_text("真实资料仍留在暂存区", encoding="utf-8")
    db.execute(
        """INSERT INTO import_staged_files(
               id, session_id, original_filename, storage_path, size_bytes,
               mime_type, role_override, upload_at
           ) VALUES('staged_adapter', 'session_adapter', '真实资料.txt', ?, ?,
                    'text/plain', 'client_owned', ?)""",
        (str(source), source.stat().st_size, NOW),
    )
    db.conn.commit()
    return db, source


def _empty_plan() -> dict:
    return {
        "entities": [],
        "opinions": [],
        "commitments": [],
        "risk_signals": [],
        "events": [],
        "files_classified": [],
    }


def _authority_receipt(request: dict) -> dict:
    return {
        "import_id": request["import_id"],
        "attempt_id": request["attempt_id"],
        "document_id": request["doc_id"],
        "state": "committed",
        "lifecycle_status": "active",
        "queryable": True,
        "authoritative": True,
        "authoritative_document_count": 1,
        "projection_status": "ready",
        "dedup_skipped": False,
    }


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"dedup_skipped": True}, "去重跳过"),
        ({"dedup_skipped": "true"}, "类型不合法"),
        ({"projection_status": "ready_empty"}, "空投影"),
        ({"projection_status": "failed"}, "失败投影"),
        ({"authoritative_document_count": 0}, "没有权威文档"),
        ({"authoritative_document_count": True}, "没有权威文档"),
        ({"state": "in_progress"}, "尚未提交"),
        ({"lifecycle_status": "revoked"}, "生命周期"),
        ({"queryable": False}, "尚未成为可查询"),
        ({"import_id": 1}, "import_id 不匹配"),
        ({"attempt_id": "iatt_other"}, "attempt_id 不匹配"),
        ({"document_id": None}, "document_id 不匹配"),
    ],
)
def test_terminal_receipt_rejects_false_success(override: dict, message: str) -> None:
    item = {
        "import_id": "imp_1",
        "attempt_id": "iatt_1",
        "doc_id": "doc_1",
    }
    receipt = _authority_receipt(item)
    receipt.update(override)
    with pytest.raises(SmartImportActivationReceiptError, match=message):
        _require_authoritative_activation_receipt(item, receipt)


@pytest.mark.parametrize("field", ["projection_status", "document_id"])
def test_terminal_receipt_rejects_missing_required_field(field: str) -> None:
    item = {"import_id": "imp_1", "attempt_id": "iatt_1", "doc_id": "doc_1"}
    receipt = _authority_receipt(item)
    receipt.pop(field)

    with pytest.raises(SmartImportActivationReceiptError, match="字段不完整"):
        _require_authoritative_activation_receipt(item, receipt)


def test_terminal_receipt_rejects_unknown_field() -> None:
    item = {"import_id": "imp_1", "attempt_id": "iatt_1", "doc_id": "doc_1"}
    receipt = _authority_receipt(item)
    receipt["looks_harmless"] = "but is not in the frozen contract"

    with pytest.raises(SmartImportActivationReceiptError, match="字段不完整"):
        _require_authoritative_activation_receipt(item, receipt)


def _insert_activation_job(db: Database, job_id: str) -> None:
    db.execute(
        """INSERT INTO knowledge_jobs(
               id, client_id, sandbox_id, job_type, status, payload_json,
               total_items, processed_items, created_at, updated_at
           ) VALUES(?, 'client_adapter', ?, 'smart_import_story', 'running', '{}',
                    1, 0, ?, ?)""",
        (job_id, DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
    )
    db.conn.commit()


def _activation_queue() -> list[dict]:
    return [
        {
            "import_id": "imp_adapter",
            "attempt_id": "iatt_adapter",
            "doc_id": "doc_adapter",
            "staged_file_id": "staged_adapter",
            "title": "真实资料.txt",
        }
    ]


def _run_activation_worker(db: Database, job_id: str) -> None:
    _run_bg_activation_files_scoped(
        db,
        lambda **kwargs: _authority_receipt(kwargs["request"]),
        object(),
        "/disposable",
        "client_adapter",
        "session_adapter",
        DEFAULT_LOCAL_SANDBOX_ID,
        object(),
        job_id,
        _activation_queue(),
        object(),
    )


@pytest.mark.parametrize("staged_state", ["missing", "already_bound", "wrong_session"])
def test_worker_invalid_staged_binding_never_becomes_success(
    tmp_path: Path,
    staged_state: str,
) -> None:
    db, _source = _db_with_pending_file(tmp_path)
    _insert_activation_job(db, "job_invalid_binding")
    if staged_state == "missing":
        db.execute("DELETE FROM import_staged_files WHERE id='staged_adapter'")
    elif staged_state == "already_bound":
        db.execute(
            "UPDATE import_staged_files SET document_id='doc_already_bound' "
            "WHERE id='staged_adapter'"
        )
    else:
        db.execute(
            """INSERT INTO import_story_sessions(
                   id, sandbox_id, client_id, narrator_user_id, title, status,
                   total_chunks, total_files, created_at, updated_at
               ) VALUES('session_other', ?, 'client_adapter', 'user_adapter',
                        '其他会话', 'ready_for_review', 0, 1, ?, ?)""",
            (DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
        )
        db.execute(
            "UPDATE import_staged_files SET session_id='session_other' "
            "WHERE id='staged_adapter'"
        )
    db.conn.commit()

    try:
        _run_activation_worker(db, "job_invalid_binding")
        job = db.fetchone(
            "SELECT status, processed_items FROM knowledge_jobs WHERE id='job_invalid_binding'"
        )
        session = db.fetchone(
            "SELECT status, imported_at FROM import_story_sessions WHERE id='session_adapter'"
        )
        assert tuple(job) == ("failed", 0)
        assert tuple(session) == ("ready_for_review", None)
    finally:
        db.conn.close()


def test_worker_replayed_receipt_cannot_complete_twice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, _source = _db_with_pending_file(tmp_path)
    _insert_activation_job(db, "job_first")
    monkeypatch.setattr(
        "app.services.smart_file_import.enqueue_vector_projection",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.data_center_broadcast.broadcast_data_changed",
        lambda *_args, **_kwargs: None,
    )

    try:
        _run_activation_worker(db, "job_first")
        assert tuple(
            db.fetchone(
                "SELECT status, processed_items FROM knowledge_jobs WHERE id='job_first'"
            )
        ) == ("completed", 1)

        _insert_activation_job(db, "job_replay")
        _run_activation_worker(db, "job_replay")
        replay = db.fetchone(
            "SELECT status, processed_items FROM knowledge_jobs WHERE id='job_replay'"
        )
        session = db.fetchone(
            "SELECT status, imported_at FROM import_story_sessions WHERE id='session_adapter'"
        )
        assert tuple(replay) == ("failed", 0)
        assert tuple(session) == ("ready_for_review", None)
        assert db.fetchone(
            "SELECT document_id FROM import_staged_files WHERE id='staged_adapter'"
        )["document_id"] == "doc_adapter"
    finally:
        db.conn.close()


def test_candidate_adapter_cannot_bypass_persistent_dispatch_no_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, source = _db_with_pending_file(tmp_path)
    registry = _CapturedRegistry()
    monkeypatch.setattr(
        "app.services.smart_file_import.aggregate_session_to_plan",
        lambda *_args, **_kwargs: pytest.fail("NO-GO gate must run before aggregation"),
    )
    try:
        with pytest.raises(SmartImportActivationUnavailable, match="持久派发"):
            commit_session(
                db,
                _ScopedAI(),
                sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
                session_id="session_adapter",
                data_dir=tmp_path / "runtime",
                background_work_dispatcher=object(),
                background_work_registry=registry,
                activation_adapter=lambda **_kwargs: pytest.fail("candidate adapter ran"),
            )
        session = db.fetchone(
            "SELECT status, imported_at FROM import_story_sessions WHERE id='session_adapter'"
        )
        assert tuple(session) == ("ready_for_review", None)
        assert registry.target is None
        for table in (
            "entities",
            "atomic_facts",
            "event_line_activities",
            "documents",
            "knowledge_jobs",
        ):
            assert db.scalar(f"SELECT COUNT(*) FROM {table}") == 0
        assert source.exists()
    finally:
        db.conn.close()


def test_no_adapter_fails_before_any_business_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, source = _db_with_pending_file(tmp_path)
    monkeypatch.setattr(
        "app.services.smart_file_import.aggregate_session_to_plan",
        lambda *_args, **_kwargs: pytest.fail("adapter gate must run before aggregation"),
    )
    try:
        with pytest.raises(SmartImportActivationUnavailable):
            commit_session(
                db,
                None,
                sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
                session_id="session_adapter",
                data_dir=tmp_path / "runtime",
                background_work_dispatcher=object(),
                background_work_registry=object(),
                ingest_document_fn=lambda **_kwargs: {"legacy": "must not run"},
            )
        assert tuple(
            db.fetchone(
                "SELECT status, imported_at FROM import_story_sessions WHERE id='session_adapter'"
            )
        ) == ("ready_for_review", None)
        assert db.scalar("SELECT COUNT(*) FROM documents") == 0
        assert db.scalar("SELECT COUNT(*) FROM knowledge_jobs") == 0
        assert db.scalar("SELECT COUNT(*) FROM entities") == 0
        assert db.scalar("SELECT COUNT(*) FROM atomic_facts") == 0
        assert db.scalar("SELECT COUNT(*) FROM event_line_activities") == 0
        assert source.exists()
    finally:
        db.conn.close()
