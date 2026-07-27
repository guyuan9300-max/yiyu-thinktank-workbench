from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from app.services import internet_pdf_worker


class _FakeDb:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.transaction_calls = 0

    def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        return self.rows

    def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> None:
        self.calls.append((query, params))
        return None

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        self.calls.append((query, params))

    def run_in_transaction(self, callback: Any) -> Any:
        self.transaction_calls += 1
        return callback(object())


def test_worker_does_not_touch_database_when_already_stopped(tmp_path: Path) -> None:
    db = _FakeDb()
    stop_event = threading.Event()
    stop_event.set()

    internet_pdf_worker._worker_loop(
        db,
        object(),
        tmp_path,
        stop_event=stop_event,
        sleep_secs=0.01,
    )

    assert db.calls == []


def test_idle_worker_exits_promptly_when_stop_is_signalled(tmp_path: Path) -> None:
    db = _FakeDb()
    stop_event = threading.Event()
    thread = threading.Thread(
        target=internet_pdf_worker._worker_loop,
        args=(db, object(), tmp_path),
        kwargs={"stop_event": stop_event, "sleep_secs": 30.0},
    )
    thread.start()

    stop_event.set()
    thread.join(timeout=0.5)

    assert not thread.is_alive()


def test_startup_requeues_interrupted_ocr_rows() -> None:
    db = _FakeDb(rows=[{"id": "v2-stuck"}])

    recovered = internet_pdf_worker.recover_interrupted_ocr_jobs(db)

    assert recovered == 1
    assert db.transaction_calls == 1
    assert any(
        "SET parse_status='pending_ocr'" in query and params[-1] == "v2-stuck"
        for query, params in db.calls
    )


def test_startup_recovery_always_closes_stale_worker_imports_and_is_idempotent() -> None:
    db = _FakeDb(rows=[])

    assert internet_pdf_worker.recover_interrupted_ocr_jobs(db) == 0
    assert internet_pdf_worker.recover_interrupted_ocr_jobs(db) == 0

    import_updates = [
        query
        for query, _params in db.calls
        if "UPDATE imports SET status='failed'" in query
    ]
    assert len(import_updates) == 2
    assert db.transaction_calls == 2


def test_successful_ocr_closes_its_import_receipt(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    pdf_path = tmp_path / "annual-report.pdf"
    pdf_path.write_bytes(b"%PDF-test")
    db = _FakeDb()
    monkeypatch.setattr(
        "app.services.knowledge_v2.ingest_document_knowledge",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(internet_pdf_worker, "_trigger_stage3_increment", lambda *_args: None)
    monkeypatch.setattr(
        internet_pdf_worker,
        "_require_authoritative_worker_import",
        lambda *_args, **_kwargs: (True, ""),
    )

    assert internet_pdf_worker._process_one_pdf(
        db,
        object(),
        tmp_path,
        {
            "v2_id": "v2-ok",
            "document_id": "doc-ok",
            "client_id": "client-ok",
            "file_name": pdf_path.name,
            "original_path": str(pdf_path),
            "title": "Annual report",
        },
    )

    assert any(
        "UPDATE imports" in query and params[0] == "completed" and params[1] == 1
        for query, params in db.calls
    )


def test_ocr_prepared_without_active_queryable_receipt_is_not_import_success(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    pdf_path = tmp_path / "prepared-only.pdf"
    pdf_path.write_bytes(b"%PDF-test")
    db = _FakeDb()
    monkeypatch.setattr(
        "app.services.knowledge_v2.ingest_document_knowledge",
        lambda *_args, **_kwargs: {"knowledge_document_id": "kd-prepared"},
    )
    monkeypatch.setattr(internet_pdf_worker, "_trigger_stage3_increment", lambda *_args: None)
    monkeypatch.setattr(
        internet_pdf_worker,
        "_require_authoritative_worker_import",
        lambda *_args, **_kwargs: (False, "active_queryable_import_not_committed"),
    )

    assert not internet_pdf_worker._process_one_pdf(
        db,
        object(),
        tmp_path,
        {
            "v2_id": "v2-prepared",
            "document_id": "doc-prepared",
            "client_id": "client-prepared",
            "file_name": pdf_path.name,
            "original_path": str(pdf_path),
            "title": "Prepared only",
        },
    )

    assert any(
        "UPDATE imports" in query and params[0] == "failed" and params[1] == 0
        for query, params in db.calls
    )


def test_failed_ocr_closes_its_import_receipt(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    pdf_path = tmp_path / "broken.pdf"
    pdf_path.write_bytes(b"%PDF-test")
    db = _FakeDb()

    def fail_ingest(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("controlled OCR failure")

    monkeypatch.setattr(
        "app.services.knowledge_v2.ingest_document_knowledge",
        fail_ingest,
    )

    assert not internet_pdf_worker._process_one_pdf(
        db,
        object(),
        tmp_path,
        {
            "v2_id": "v2-fail",
            "document_id": "doc-fail",
            "client_id": "client-fail",
            "file_name": pdf_path.name,
            "original_path": str(pdf_path),
            "title": "Broken report",
        },
    )

    assert any(
        "UPDATE imports" in query and params[0] == "failed" and params[2] == 1
        for query, params in db.calls
    )
