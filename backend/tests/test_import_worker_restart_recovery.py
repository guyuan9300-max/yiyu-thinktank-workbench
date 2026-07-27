from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
import time

from fastapi.testclient import TestClient
import pytest

from app.main import create_app
from app.services import import_activation_attempts
from tests.test_revoked_reimport_contract import (
    _import_one,
    _wait_for_import_terminal,
)
from tests.test_workspace_chat_legacy_value_recovery import (
    _create_client,
    _make_client,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore::pytest.PytestUnhandledThreadExceptionWarning"
)


class _SimulatedProcessExit(BaseException):
    """Leave the worker ledger untouched, like a process dying mid-document."""


def _wait_for_attempt_state(
    db,
    import_id: str,
    expected_state: str,
    *,
    timeout_seconds: float = 8.0,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_seconds
    latest: dict[str, object] = {}
    while time.monotonic() < deadline:
        row = db.fetchone(
            """
            SELECT a.document_id, a.state AS attempt_state,
                   o.state AS ownership_state
              FROM import_activation_attempts a
              JOIN import_document_ownership o
                ON o.import_id=a.import_id AND o.document_id=a.document_id
             WHERE a.import_id=?
            """,
            (import_id,),
        )
        latest = dict(row) if row is not None else {}
        if str(latest.get("attempt_state") or "") == expected_state:
            return latest
        time.sleep(0.05)
    raise AssertionError(
        f"attempt did not reach {expected_state}: {latest}"
    )


def _assert_restart_completed_without_compensation(
    data_dir: Path,
    import_id: str,
) -> None:
    with TestClient(
        create_app(data_dir),
        raise_server_exceptions=False,
    ) as restarted:
        db = restarted.app.state.app_state.db
        settled = _wait_for_import_terminal(
            db,
            import_id,
            timeout_seconds=18.0,
        )
        assert settled == {
            "status": "completed",
            "imported_count": 1,
            "skipped_count": 0,
        }
        state = db.fetchone(
            """
            SELECT a.state AS attempt_state, o.state AS ownership_state
              FROM import_activation_attempts a
              JOIN import_document_ownership o
                ON o.import_id=a.import_id AND o.document_id=a.document_id
             WHERE a.import_id=?
            """,
            (import_id,),
        )
        assert state is not None
        assert dict(state) == {
            "attempt_state": "committed",
            "ownership_state": "committed",
        }
        job = db.fetchone(
            """
            SELECT status, last_error
              FROM knowledge_jobs
             WHERE job_type='ingest_import' AND payload_json LIKE ?
             ORDER BY created_at DESC LIMIT 1
            """,
            (f'%"{import_id}"%',),
        )
        assert job is not None
        assert str(job["status"] or "") == "completed"
        assert job["last_error"] is None
        assert int(
            db.scalar(
                """
                SELECT COUNT(1)
                  FROM knowledge_job_events
                 WHERE job_id=(
                     SELECT id FROM knowledge_jobs
                      WHERE job_type='ingest_import' AND payload_json LIKE ?
                      ORDER BY created_at DESC LIMIT 1
                 )
                   AND detail_json LIKE '%import_attempt_ownership_not_queued%'
                """,
                (f'%"{import_id}"%',),
            )
            or 0
        ) == 0


def test_restart_resumes_attempt_interrupted_while_preparing(
    monkeypatch,
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    source = tmp_path / "preparing-restart.md"
    source.write_text(
        "# 准备态重启\n工作线程中断后必须继续同一份暂存资料，不能把它误补偿。",
        encoding="utf-8",
    )
    client = _make_client(tmp_path)
    crashed = Event()
    original_begin = import_activation_attempts.begin_import_activation_attempt

    def crash_after_claim(*args, **kwargs):
        original_begin(*args, **kwargs)
        crashed.set()
        raise _SimulatedProcessExit("crash_after_import_claim")

    monkeypatch.setattr(
        import_activation_attempts,
        "begin_import_activation_attempt",
        crash_after_claim,
    )
    try:
        client_id = _create_client(client, "准备态重启恢复")
        queued = _import_one(client, client_id, source)
        import_id = str(queued["id"])
        assert crashed.wait(timeout=8.0)
        _wait_for_attempt_state(
            client.app.state.app_state.db,
            import_id,
            "preparing",
        )
    finally:
        monkeypatch.setattr(
            import_activation_attempts,
            "begin_import_activation_attempt",
            original_begin,
        )
        client.__exit__(None, None, None)

    _assert_restart_completed_without_compensation(data_dir, import_id)


def test_restart_resumes_attempt_interrupted_after_preparation(
    monkeypatch,
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    source = tmp_path / "prepared-restart.md"
    source.write_text(
        "# 已准备重启\n解析投影已经准备完成时，重启必须复用同一权威尝试并继续提交。",
        encoding="utf-8",
    )
    client = _make_client(tmp_path)
    crashed = Event()
    original_record = (
        import_activation_attempts.record_prepared_import_activation_attempt
    )

    def crash_after_preparation(*args, **kwargs):
        original_record(*args, **kwargs)
        crashed.set()
        raise _SimulatedProcessExit("crash_after_import_preparation")

    monkeypatch.setattr(
        import_activation_attempts,
        "record_prepared_import_activation_attempt",
        crash_after_preparation,
    )
    try:
        client_id = _create_client(client, "已准备重启恢复")
        queued = _import_one(client, client_id, source)
        import_id = str(queued["id"])
        assert crashed.wait(timeout=8.0)
        _wait_for_attempt_state(
            client.app.state.app_state.db,
            import_id,
            "prepared",
        )
    finally:
        monkeypatch.setattr(
            import_activation_attempts,
            "record_prepared_import_activation_attempt",
            original_record,
        )
        client.__exit__(None, None, None)

    _assert_restart_completed_without_compensation(data_dir, import_id)


def test_restart_rejects_tampered_prepared_receipt_and_fails_closed(
    monkeypatch,
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    source = tmp_path / "prepared-restart-tamper.md"
    source.write_text(
        "# 已准备回执篡改\n重启只能复用身份完全一致的准备结果。",
        encoding="utf-8",
    )
    client = _make_client(tmp_path)
    crashed = Event()
    original_record = (
        import_activation_attempts.record_prepared_import_activation_attempt
    )

    def crash_after_preparation(*args, **kwargs):
        original_record(*args, **kwargs)
        crashed.set()
        raise _SimulatedProcessExit("crash_after_import_preparation")

    monkeypatch.setattr(
        import_activation_attempts,
        "record_prepared_import_activation_attempt",
        crash_after_preparation,
    )
    try:
        client_id = _create_client(client, "已准备回执篡改拒绝")
        queued = _import_one(client, client_id, source)
        import_id = str(queued["id"])
        assert crashed.wait(timeout=8.0)
        prepared = _wait_for_attempt_state(
            client.app.state.app_state.db,
            import_id,
            "prepared",
        )
        document_id = str(prepared["document_id"])
        client.app.state.app_state.db.execute(
            """
            UPDATE import_activation_attempts
               SET source_content_hash='tampered-prepared-receipt'
             WHERE import_id=? AND document_id=? AND state='prepared'
            """,
            (import_id, document_id),
        )
    finally:
        monkeypatch.setattr(
            import_activation_attempts,
            "record_prepared_import_activation_attempt",
            original_record,
        )
        client.__exit__(None, None, None)

    with TestClient(
        create_app(data_dir),
        raise_server_exceptions=False,
    ) as restarted:
        db = restarted.app.state.app_state.db
        settled = _wait_for_import_terminal(
            db,
            import_id,
            timeout_seconds=18.0,
        )
        assert settled == {
            "status": "failed",
            "imported_count": 0,
            "skipped_count": 0,
        }
        state = db.fetchone(
            """
            SELECT a.state AS attempt_state,
                   o.state AS ownership_state,
                   d.is_searchable,
                   COALESCE(vd.is_searchable, 0) AS v2_is_searchable
              FROM import_activation_attempts a
              JOIN import_document_ownership o
                ON o.import_id=a.import_id AND o.document_id=a.document_id
              JOIN documents d ON d.id=a.document_id
              LEFT JOIN v2_documents vd
                ON vd.document_id=d.id AND vd.client_id=d.client_id
             WHERE a.import_id=? AND a.document_id=?
            """,
            (import_id, document_id),
        )
        assert state is not None
        assert dict(state) == {
            # The receipt itself is untrusted, so recovery must not guess
            # deletion targets or rewrite it into a false compensation.
            "attempt_state": "prepared",
            "ownership_state": "claimed",
            "is_searchable": 0,
            "v2_is_searchable": 0,
        }
        assert int(
            db.scalar(
                """
                SELECT COUNT(1)
                  FROM v_searchable_knowledge
                 WHERE client_id=? AND title=?
                """,
                (client_id, source.name),
            )
            or 0
        ) == 0
        terminal = db.fetchone(
            """
            SELECT status, failure_count, result_kind
              FROM imports WHERE id=?
            """,
            (import_id,),
        )
        assert terminal is not None
        assert dict(terminal) == {
            "status": "failed",
            "failure_count": 0,
            "result_kind": "incomplete_activation_receipts",
        }
        start_events = int(
            db.scalar(
                """
                SELECT COUNT(1)
                  FROM knowledge_job_events
                 WHERE job_id=(
                     SELECT id FROM knowledge_jobs
                      WHERE job_type='ingest_import' AND payload_json LIKE ?
                      ORDER BY created_at DESC LIMIT 1
                 )
                   AND message='知识加工任务开始执行'
                """,
                (f'%"{import_id}"%',),
            )
            or 0
        )

    # A later restart must keep the quarantined batch terminal instead of
    # silently requeueing the same untrusted receipt forever.
    with TestClient(
        create_app(data_dir),
        raise_server_exceptions=False,
    ) as restarted_again:
        db = restarted_again.app.state.app_state.db
        time.sleep(0.8)
        assert str(
            db.fetchone("SELECT status FROM imports WHERE id=?", (import_id,))[
                "status"
            ]
        ) == "failed"
        assert int(
            db.scalar(
                """
                SELECT COUNT(1)
                  FROM knowledge_job_events
                 WHERE job_id=(
                     SELECT id FROM knowledge_jobs
                      WHERE job_type='ingest_import' AND payload_json LIKE ?
                      ORDER BY created_at DESC LIMIT 1
                 )
                   AND message='知识加工任务开始执行'
                """,
                (f'%"{import_id}"%',),
            )
            or 0
        ) == start_events


def test_one_model_timeout_is_compensated_without_losing_sibling_document(
    monkeypatch,
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "mixed-timeout"
    source_dir.mkdir()
    good_source = source_dir / "good.md"
    timed_out_source = source_dir / "model-timeout.md"
    good_source.write_text(
        "# 正常资料\n即使相邻文件的模型调用超时，这份资料也必须提交。",
        encoding="utf-8",
    )
    timed_out_source.write_text(
        "# 超时资料\n该文件用于模拟模型读取超时。",
        encoding="utf-8",
    )
    client = _make_client(tmp_path)
    import app.main as main_module

    original_ingest = main_module.ingest_document_knowledge

    def ingest_with_one_timeout(*args, **kwargs):
        if Path(str(kwargs.get("source_path") or "")).name == timed_out_source.name:
            raise TimeoutError("model_read_timeout")
        return original_ingest(*args, **kwargs)

    monkeypatch.setattr(
        main_module,
        "ingest_document_knowledge",
        ingest_with_one_timeout,
    )
    try:
        client_id = _create_client(client, "单文件模型超时隔离")
        response = client.post(
            "/api/v1/imports",
            json={
                "clientId": client_id,
                "mode": "folder",
                "paths": [str(source_dir)],
            },
        )
        assert response.status_code == 200, response.text
        import_id = str(response.json()[0]["id"])
        settled = _wait_for_import_terminal(
            client.app.state.app_state.db,
            import_id,
            timeout_seconds=18.0,
        )
        assert settled == {
            "status": "failed",
            "imported_count": 1,
            "skipped_count": 0,
        }
        db = client.app.state.app_state.db
        terminal = db.fetchone(
            """
            SELECT failure_count, result_kind
              FROM imports WHERE id=?
            """,
            (import_id,),
        )
        assert terminal is not None
        assert dict(terminal) == {
            "failure_count": 1,
            "result_kind": "partial_failure",
        }
        rows = db.fetchall(
            """
            SELECT d.title, d.lifecycle_status, d.is_searchable,
                   a.state AS attempt_state, o.state AS ownership_state
              FROM documents d
              JOIN import_document_ownership o
                ON o.document_id=d.id AND o.client_id=d.client_id
              JOIN import_activation_attempts a
                ON a.import_id=o.import_id AND a.document_id=o.document_id
             WHERE o.import_id=?
             ORDER BY d.title
            """,
            (import_id,),
        )
        assert [dict(row) for row in rows] == [
            {
                "title": good_source.name,
                "lifecycle_status": "active",
                "is_searchable": 1,
                "attempt_state": "committed",
                "ownership_state": "committed",
            },
            {
                "title": timed_out_source.name,
                "lifecycle_status": "error",
                "is_searchable": 0,
                "attempt_state": "compensated",
                "ownership_state": "compensated",
            },
        ]
    finally:
        client.__exit__(None, None, None)


def test_competing_worker_can_create_only_one_import_attempt(
    monkeypatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "worker-competition.md"
    source.write_text(
        "# 工作线程竞争\n两个处理者不能为同一导入文件创建两次激活尝试。",
        encoding="utf-8",
    )
    worker_entered = Event()
    release_worker = Event()
    original_begin = import_activation_attempts.begin_import_activation_attempt

    def blocked_worker_begin(*args, **kwargs):
        worker_entered.set()
        assert release_worker.wait(timeout=8.0)
        return original_begin(*args, **kwargs)

    monkeypatch.setattr(
        import_activation_attempts,
        "begin_import_activation_attempt",
        blocked_worker_begin,
    )
    client = _make_client(tmp_path)
    try:
        client_id = _create_client(client, "导入工作线程竞争")
        queued = _import_one(client, client_id, source)
        import_id = str(queued["id"])
        assert worker_entered.wait(timeout=8.0)
        db = client.app.state.app_state.db
        row = db.fetchone(
            """
            SELECT o.document_id, c.sandbox_id,
                   COALESCE(s.organization_id, '') AS organization_id
              FROM import_document_ownership o
              JOIN clients c ON c.id=o.client_id
              JOIN sandboxes s ON s.id=c.sandbox_id
             WHERE o.import_id=?
            """,
            (import_id,),
        )
        assert row is not None
        document_id = str(row["document_id"])

        # A second contender wins the exact same CAS while the normal worker is
        # paused immediately before it.  Releasing the normal worker must not
        # create another generation or publish anything twice.
        original_begin(
            db,
            import_id=import_id,
            client_id=client_id,
            document_id=document_id,
            organization_id=str(row["organization_id"] or ""),
            sandbox_id=str(row["sandbox_id"] or ""),
            actor_id="system:competition-probe",
        )
        release_worker.set()
        settled = _wait_for_import_terminal(
            db,
            import_id,
            timeout_seconds=18.0,
        )
        assert settled == {
            "status": "failed",
            "imported_count": 0,
            "skipped_count": 0,
        }
        attempts = db.fetchall(
            """
            SELECT generation, state
              FROM import_activation_attempts
             WHERE import_id=? AND document_id=?
             ORDER BY generation
            """,
            (import_id, document_id),
        )
        assert [dict(item) for item in attempts] == [
            {"generation": 1, "state": "compensated"}
        ]
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM document_activation_outbox WHERE import_id=?",
                (import_id,),
            )
            or 0
        ) == 0
        assert int(
            db.scalar(
                """
                SELECT COUNT(1) FROM documents
                 WHERE id=? AND lifecycle_status='active' AND is_searchable=1
                """,
                (document_id,),
            )
            or 0
        ) == 0
    finally:
        release_worker.set()
        monkeypatch.setattr(
            import_activation_attempts,
            "begin_import_activation_attempt",
            original_begin,
        )
        client.__exit__(None, None, None)


def test_restart_waits_for_committed_workspace_publication_instead_of_restarting_attempt(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    source = tmp_path / "post-commit-restart.md"
    source.write_text(
        "# 提交后重启\n数据库已经提交时，只能续跑文件发布，不能重新开始或补偿。",
        encoding="utf-8",
    )
    client = _make_client(tmp_path)
    try:
        client_id = _create_client(client, "提交后文件发布恢复")
        queued = _import_one(client, client_id, source)
        import_id = str(queued["id"])
        db = client.app.state.app_state.db
        assert _wait_for_import_terminal(
            db,
            import_id,
            timeout_seconds=12.0,
        )["status"] == "completed"
        row = db.fetchone(
            """
            SELECT j.id AS job_id, a.document_id, o.outbox_id
              FROM import_activation_attempts a
              JOIN knowledge_jobs j
                ON j.job_type='ingest_import'
               AND j.payload_json LIKE ?
              JOIN document_activation_outbox o
                ON o.attempt_id=a.attempt_id
               AND o.branch='workspace_files_publish'
             WHERE a.import_id=?
            """,
            (f'%"{import_id}"%', import_id),
        )
        assert row is not None
        lease_expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=8)
        ).isoformat()
        db.run_in_transaction(
            lambda conn: (
                conn.execute(
                    """
                    UPDATE document_activation_outbox
                       SET state='leased', lease_owner='dead-process',
                           lease_expires_at=?, completed_at=NULL,
                           next_attempt_at=NULL,
                           last_error='simulated_crash_after_database_commit'
                     WHERE outbox_id=?
                    """,
                    (lease_expires_at, str(row["outbox_id"])),
                ),
                conn.execute(
                    """
                    UPDATE knowledge_jobs
                       SET status='running', processed_items=0,
                           finished_at=NULL, last_error=NULL
                     WHERE id=?
                    """,
                    (str(row["job_id"]),),
                ),
                conn.execute(
                    """
                    UPDATE imports
                       SET status='processing', imported_count=0,
                           failure_count=0, result_kind='in_progress'
                     WHERE id=?
                    """,
                    (import_id,),
                ),
            ),
            mode="IMMEDIATE",
        )
    finally:
        client.__exit__(None, None, None)

    _assert_restart_completed_without_compensation(data_dir, import_id)
