"""Import/job terminal recovery contracts.

These gates use only disposable TestClient databases.  They intentionally do
not reproduce the reconciliation algorithm in the test: the production
service must derive terminal counts from durable per-document receipts and the
shared active/queryable authority.
"""

from __future__ import annotations

import importlib
import importlib.util
import time
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


_SERVICE_MODULE = "app.services.import_terminal_recovery"
_SERVICE_AVAILABLE = importlib.util.find_spec(_SERVICE_MODULE) is not None
_requires_terminal_recovery = pytest.mark.xfail(
    not _SERVICE_AVAILABLE,
    reason=(
        "P0 red gate: import_terminal_recovery service has not landed; "
        "the import/job terminal state still has no authoritative reconciler"
    ),
    strict=True,
)


def _service() -> ModuleType:
    return importlib.import_module(_SERVICE_MODULE)


def _create_client(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": name,
            "domain": "导入终态恢复验收",
            "type": "内部陪伴",
            "intro": "一次性测试数据",
            "stage": "推进中",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _wait_for_import_terminal(
    client: TestClient,
    import_id: str,
    *,
    timeout_seconds: float = 15.0,
) -> dict[str, object]:
    db = client.app.state.app_state.db
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        row = db.fetchone(
            "SELECT status, imported_count, skipped_count FROM imports WHERE id=?",
            (import_id,),
        )
        if row is not None and str(row["status"] or "") in {"completed", "failed"}:
            return dict(row)
        time.sleep(0.05)
    row = db.fetchone(
        "SELECT status, imported_count, skipped_count FROM imports WHERE id=?",
        (import_id,),
    )
    raise AssertionError(f"import did not settle: {dict(row) if row is not None else None}")


def _insert_import(
    db,
    *,
    import_id: str,
    client_id: str,
    status: str,
    imported_count: int = 0,
) -> None:
    db.execute(
        """
        INSERT INTO imports(
            id, client_id, source_path, mode, status,
            imported_count, skipped_count, created_at
        ) VALUES(?, ?, ?, 'file', ?, ?, 0, ?)
        """,
        (
            import_id,
            client_id,
            f"/disposable/{import_id}.md",
            status,
            imported_count,
            "2026-07-20T08:00:00+00:00",
        ),
    )


def _insert_job(
    db,
    *,
    job_id: str,
    import_id: str,
    client_id: str,
    sandbox_id: str,
    status: str,
    processed_items: int,
) -> None:
    db.execute(
        """
        INSERT INTO knowledge_jobs(
            id, client_id, sandbox_id, job_type, status, payload_json,
            total_items, processed_items, last_error,
            created_at, started_at, finished_at, updated_at
        ) VALUES(?, ?, ?, 'ingest_import', ?, ?, 1, ?, NULL, ?, ?, ?, ?)
        """,
        (
            job_id,
            client_id,
            sandbox_id,
            status,
            '{"clientId":"%s","importId":"%s","documents":[]}'
            % (client_id, import_id),
            processed_items,
            "2026-07-20T08:00:00+00:00",
            "2026-07-20T08:00:01+00:00",
            "2026-07-20T08:00:02+00:00" if status in {"completed", "failed"} else None,
            "2026-07-20T08:00:02+00:00",
        ),
    )


@_requires_terminal_recovery
def test_committed_active_document_reconciles_from_receipt_not_stale_job_counter(
    tmp_path: Path,
) -> None:
    service = _service()
    reconcile = getattr(service, "reconcile_import_terminal_state")

    with TestClient(
        create_app(tmp_path / "committed-recovery"),
        raise_server_exceptions=False,
    ) as client:
        client_id = _create_client(client, "已提交资料终态恢复")
        source = tmp_path / "committed.md"
        source.write_text(
            "# 已提交资料\n文档权威提交后，旧的任务计数无权把成功降级。",
            encoding="utf-8",
        )
        response = client.post(
            "/api/v1/imports",
            json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
        )
        assert response.status_code == 200, response.text
        record = response.json()[0]
        import_id = str(record["id"])
        job_id = str(record["jobId"])
        settled = _wait_for_import_terminal(client, import_id)
        assert settled["status"] == "completed", settled
        assert int(settled["imported_count"] or 0) == 1

        db = client.app.state.app_state.db
        receipt = db.fetchone(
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
        assert receipt is not None
        assert str(receipt["attempt_state"]) == "committed"
        assert str(receipt["ownership_state"]) == "committed"

        # Reproduce the crash window: activation committed, but the mutable job
        # counter and import summary were not durably advanced.
        db.execute(
            """
            UPDATE knowledge_jobs
               SET status='running', processed_items=0,
                   finished_at=NULL, last_error=NULL
             WHERE id=?
            """,
            (job_id,),
        )
        db.execute(
            "UPDATE imports SET status='processing', imported_count=0 WHERE id=?",
            (import_id,),
        )

        result = reconcile(
            db,
            import_id=import_id,
            job_id=job_id,
            timestamp="2026-07-20T08:10:00+00:00",
        )

        assert result["importStatus"] == "completed"
        assert result["jobStatus"] == "completed"
        assert result["importedCount"] == 1
        assert result["skippedCount"] == 0
        assert result["failedCount"] == 0
        assert result["unresolvedCount"] == 0
        assert result["changed"] is True
        assert dict(
            db.fetchone(
                "SELECT status, imported_count FROM imports WHERE id=?",
                (import_id,),
            )
        ) == {"status": "completed", "imported_count": 1}
        assert dict(
            db.fetchone(
                "SELECT status, processed_items FROM knowledge_jobs WHERE id=?",
                (job_id,),
            )
        ) == {"status": "completed", "processed_items": 1}
        assert str(
            db.fetchone(
                "SELECT state FROM import_activation_attempts WHERE import_id=?",
                (import_id,),
            )["state"]
        ) == "committed"
        assert str(
            db.fetchone(
                "SELECT state FROM import_document_ownership WHERE import_id=?",
                (import_id,),
            )["state"]
        ) == "committed"


@_requires_terminal_recovery
def test_queued_import_without_job_fails_closed_instead_of_remaining_queued(
    tmp_path: Path,
) -> None:
    service = _service()
    reconcile = getattr(service, "reconcile_import_terminal_state")

    with TestClient(
        create_app(tmp_path / "orphan-import"),
        raise_server_exceptions=False,
    ) as client:
        client_id = _create_client(client, "无任务孤儿批次")
        db = client.app.state.app_state.db
        import_id = "imp_orphan_without_job"
        _insert_import(
            db,
            import_id=import_id,
            client_id=client_id,
            status="queued",
        )

        result = reconcile(
            db,
            import_id=import_id,
            job_id=None,
            timestamp="2026-07-20T08:10:00+00:00",
        )

        assert result["importStatus"] == "failed"
        assert result["jobStatus"] == "missing"
        assert result["importedCount"] == 0
        assert result["changed"] is True
        row = db.fetchone(
            "SELECT status, imported_count FROM imports WHERE id=?",
            (import_id,),
        )
        assert row is not None
        assert str(row["status"]) == "failed"
        assert int(row["imported_count"] or 0) == 0


@_requires_terminal_recovery
def test_completed_job_cannot_be_demoted_by_late_failed_finish(
    tmp_path: Path,
) -> None:
    service = _service()
    transition = getattr(service, "transition_knowledge_job_terminal")

    with TestClient(
        create_app(tmp_path / "terminal-cas"),
        raise_server_exceptions=False,
    ) as client:
        client_id = _create_client(client, "任务终态不可降级")
        db = client.app.state.app_state.db
        sandbox_id = str(
            db.fetchone("SELECT sandbox_id FROM clients WHERE id=?", (client_id,))[
                "sandbox_id"
            ]
            or ""
        )
        import_id = "imp_already_completed"
        job_id = "job_already_completed"
        _insert_import(
            db,
            import_id=import_id,
            client_id=client_id,
            status="completed",
            imported_count=1,
        )
        _insert_job(
            db,
            job_id=job_id,
            import_id=import_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            status="completed",
            processed_items=1,
        )

        result = transition(
            db,
            job_id=job_id,
            status="failed",
            processed_items=0,
            last_error="late_event_failure",
            expected_sandbox_id=sandbox_id,
            timestamp="2026-07-20T08:10:00+00:00",
        )

        assert result == {"changed": False, "currentStatus": "completed"}
        row = db.fetchone(
            """
            SELECT status, processed_items, last_error
              FROM knowledge_jobs
             WHERE id=?
            """,
            (job_id,),
        )
        assert row is not None
        assert str(row["status"]) == "completed"
        assert int(row["processed_items"] or 0) == 1
        assert row["last_error"] is None
        import_row = db.fetchone(
            "SELECT status, imported_count FROM imports WHERE id=?",
            (import_id,),
        )
        assert import_row is not None
        assert str(import_row["status"]) == "completed"
        assert int(import_row["imported_count"] or 0) == 1
