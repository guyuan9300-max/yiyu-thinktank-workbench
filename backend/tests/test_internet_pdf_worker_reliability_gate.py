from __future__ import annotations

import sqlite3
import threading
import os
import json
from pathlib import Path
from typing import Any, Callable

import pytest

from app.services import internet_pdf_page_pipeline as page_pipeline
from app.services import internet_pdf_worker
from app.services import knowledge_v2


class _SqliteDb:
    """只连接测试临时库；每个实例代表一个独立 backend/worker 连接。"""

    def __init__(self, path: Path) -> None:
        self.conn = sqlite3.connect(
            path,
            check_same_thread=False,
            isolation_level=None,
            timeout=2.0,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=2000")

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        self.conn.execute(query, params)

    def fetchone(
        self,
        query: str,
        params: tuple[Any, ...] = (),
    ) -> sqlite3.Row | None:
        return self.conn.execute(query, params).fetchone()

    def fetchall(
        self,
        query: str,
        params: tuple[Any, ...] = (),
    ) -> list[sqlite3.Row]:
        return list(self.conn.execute(query, params).fetchall())

    def run_in_transaction(self, callback: Callable[[sqlite3.Connection], Any]) -> Any:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            result = callback(self.conn)
            self.conn.execute("COMMIT")
            return result
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self.conn.close()


class _SimulatedProcessDeath(BaseException):
    """模拟进程被杀：故意绕过 worker 的 ``except Exception``。"""


def _seed_pdf_job(tmp_path: Path) -> tuple[Path, Path]:
    db_path = tmp_path / "ocr-reliability.sqlite3"
    pdf_path = tmp_path / "annual-report.pdf"
    pdf_path.write_bytes(b"%PDF-test")

    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE sandboxes (
            id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            organization_id TEXT
        );
        CREATE TABLE clients (
            id TEXT PRIMARY KEY,
            sandbox_id TEXT NOT NULL
        );
        CREATE TABLE documents (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL
        );
        CREATE TABLE v2_documents (
            id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            file_name TEXT NOT NULL,
            original_path TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            parse_status TEXT NOT NULL,
            parse_error TEXT,
            content_domain TEXT NOT NULL,
            kind TEXT NOT NULL,
            organization_id TEXT
        );
        CREATE TABLE imports (
            id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            source_path TEXT NOT NULL,
            mode TEXT NOT NULL,
            status TEXT NOT NULL,
            imported_count INTEGER NOT NULL DEFAULT 0,
            skipped_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE effect_probe (
            effect_token TEXT PRIMARY KEY,
            document_id TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO sandboxes(id, status, organization_id) VALUES('sandbox-a', 'active', 'org-a')"
    )
    conn.execute(
        "INSERT INTO clients(id, sandbox_id) VALUES('client-a', 'sandbox-a')"
    )
    conn.execute(
        "INSERT INTO documents(id, title) VALUES('doc-a', '公益年报')"
    )
    conn.execute(
        """
        INSERT INTO v2_documents(
            id, document_id, client_id, file_name, original_path,
            imported_at, updated_at, parse_status, parse_error,
            content_domain, kind, organization_id
        ) VALUES(
            'v2-a', 'doc-a', 'client-a', 'annual-report.pdf', ?,
            '2026-07-19T00:00:00+00:00', '2026-07-19T00:00:00+00:00',
            'pending_ocr', NULL, 'internet_enrichment', 'pdf', 'org-a'
        )
        """,
        (str(pdf_path),),
    )
    conn.close()
    return db_path, pdf_path


def _pending(db: _SqliteDb) -> dict[str, Any]:
    row = internet_pdf_worker._find_next_pending_pdf(db)
    assert row is not None
    return row


def test_two_independent_workers_must_atomically_claim_only_one_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个独立连接同时看到同一任务时，完整 OCR 最多只能执行一次。"""

    db_path, _pdf_path = _seed_pdf_job(tmp_path)
    db_a = _SqliteDb(db_path)
    db_b = _SqliteDb(db_path)
    both_selected = threading.Barrier(2)
    ingest_import_ids: list[str] = []
    ingest_lock = threading.Lock()
    errors: list[BaseException] = []

    def fake_ingest(*_args: Any, **kwargs: Any) -> None:
        with ingest_lock:
            ingest_import_ids.append(str(kwargs["import_id"]))

    monkeypatch.setattr(
        "app.services.knowledge_v2.ingest_document_knowledge",
        fake_ingest,
    )
    monkeypatch.setattr(
        internet_pdf_worker,
        "_trigger_stage3_increment",
        lambda *_args, **_kwargs: None,
    )

    def run_one(db: _SqliteDb) -> None:
        try:
            selected = _pending(db)
            both_selected.wait(timeout=2.0)
            internet_pdf_worker._process_one_pdf(
                db,
                object(),
                tmp_path,
                selected,
            )
        except BaseException as exc:  # 测试线程异常必须回传主线程
            errors.append(exc)

    threads = [
        threading.Thread(target=run_one, args=(db_a,)),
        threading.Thread(target=run_one, args=(db_b,)),
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3.0)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert len(ingest_import_ids) == 1, (
            "同一个 pending_ocr 被两个独立 worker 都执行了；"
            "SELECT 与 ocr_running 更新不是一次原子认领"
        )
    finally:
        db_a.close()
        db_b.close()


def test_startup_recovery_must_not_steal_a_live_workers_running_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仍在运行且租约有效的任务，另一进程启动时不得改回 pending。"""

    db_path, _pdf_path = _seed_pdf_job(tmp_path)
    worker_db = _SqliteDb(db_path)
    recovery_db = _SqliteDb(db_path)
    ingest_entered = threading.Event()
    release_ingest = threading.Event()
    worker_errors: list[BaseException] = []

    def blocking_ingest(*_args: Any, **_kwargs: Any) -> None:
        ingest_entered.set()
        if not release_ingest.wait(timeout=3.0):
            raise AssertionError("测试未能释放受控 OCR")

    monkeypatch.setattr(
        "app.services.knowledge_v2.ingest_document_knowledge",
        blocking_ingest,
    )
    monkeypatch.setattr(
        internet_pdf_worker,
        "_trigger_stage3_increment",
        lambda *_args, **_kwargs: None,
    )

    def run_worker() -> None:
        try:
            internet_pdf_worker._process_one_pdf(
                worker_db,
                object(),
                tmp_path,
                _pending(worker_db),
            )
        except BaseException as exc:
            worker_errors.append(exc)

    thread = threading.Thread(target=run_worker)
    thread.start()
    assert ingest_entered.wait(timeout=2.0)
    try:
        recovered = internet_pdf_worker.recover_interrupted_ocr_jobs(recovery_db)
        document_status = recovery_db.fetchone(
            "SELECT parse_status FROM v2_documents WHERE id='v2-a'"
        )["parse_status"]
        import_status = recovery_db.fetchone(
            "SELECT status FROM imports WHERE mode='internet_pdf_worker'"
        )["status"]
    finally:
        release_ingest.set()
        thread.join(timeout=3.0)
        worker_db.close()
        recovery_db.close()

    assert not thread.is_alive()
    assert worker_errors == []
    assert recovered == 0, "启动恢复把仍存活的 owner 当成了已死亡 worker"
    assert document_status == "ocr_running"
    assert import_status == "running"


def test_legacy_v2_recovery_cannot_steal_a_live_page_authority_job(
    tmp_path: Path,
) -> None:
    """即使旧 V2 心跳看似过期，只要页级权威租约存活就不得回收。"""
    db_path, pdf_path = _seed_pdf_job(tmp_path)
    db = _SqliteDb(db_path)
    try:
        job_id = _register_page_job(db, pdf_path, pages=1)
        claim = page_pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner=f"pid:{os.getpid()}:live-page-authority",
            lease_seconds=30,
        )
        assert claim is not None
        db.execute(
            "UPDATE v2_documents SET parse_status='ocr_running', updated_at=? WHERE id='v2-a'",
            ("1970-01-01T00:00:00+00:00",),
        )
        db.execute(
            """INSERT INTO imports(
                   id, client_id, source_path, mode, status,
                   imported_count, skipped_count, created_at
               ) VALUES('imp-live-page', 'client-a', ?, 'internet_pdf_worker',
                        'running', 0, 0, '1970-01-01T00:00:00+00:00')""",
            (str(pdf_path),),
        )

        assert internet_pdf_worker.recover_interrupted_ocr_jobs(
            db, stale_after_seconds=1
        ) == 0
        assert db.fetchone(
            "SELECT parse_status FROM v2_documents WHERE id='v2-a'"
        )["parse_status"] == "ocr_running"
        assert db.fetchone(
            "SELECT status FROM knowledge_jobs WHERE id=?", (job_id,)
        )["status"] == "running"
        assert db.fetchone(
            "SELECT status FROM imports WHERE id='imp-live-page'"
        )["status"] == "running"
    finally:
        db.close()


def test_startup_reconciles_queued_page_authority_after_split_crash(
    tmp_path: Path,
) -> None:
    """页租约已释放、V2 镜像尚未更新就崩溃时，下一次启动不能永久卡死。"""
    db_path, pdf_path = _seed_pdf_job(tmp_path)
    db = _SqliteDb(db_path)
    try:
        job_id = _register_page_job(db, pdf_path, pages=1)
        claim = page_pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner=f"pid:{os.getpid()}:split-crash",
            lease_seconds=30,
        )
        assert claim is not None
        assert page_pipeline.pause_pdf_job(db, claim, reason="split crash boundary")
        db.execute(
            "UPDATE v2_documents SET parse_status='ocr_running', updated_at=? WHERE id='v2-a'",
            ("1970-01-01T00:00:00+00:00",),
        )

        assert internet_pdf_worker.recover_interrupted_ocr_jobs(
            db, stale_after_seconds=1
        ) == 1
        assert db.fetchone(
            "SELECT parse_status FROM v2_documents WHERE id='v2-a'"
        )["parse_status"] == "pending_ocr"
        assert db.fetchone(
            "SELECT status FROM knowledge_jobs WHERE id=?", (job_id,)
        )["status"] == "queued"
        assert internet_pdf_worker._find_next_pending_pdf(db) is not None
    finally:
        db.close()


def test_startup_requeues_failed_page_authority_at_unchanged_checkpoint(
    tmp_path: Path,
) -> None:
    """失败页的 retryable 声明必须能经真实启动调度重新进入同一页。"""
    db_path, pdf_path = _seed_pdf_job(tmp_path)
    db = _SqliteDb(db_path)
    try:
        job_id = _register_page_job(db, pdf_path, pages=2)
        claim = page_pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner=f"pid:{os.getpid()}:failed-page",
            lease_seconds=30,
        )
        assert claim is not None
        result = page_pipeline.run_pdf_pages(
            db,
            claim,
            total_pages=2,
            process_page=lambda page: page_pipeline.PageDraft(
                content="第一页" if page == 1 else "",
                error="受控空白页 OCR 失败" if page == 2 else "",
            ),
        )
        assert (result.failed_page, result.last_committed_page) == (2, 1)
        db.execute(
            "UPDATE v2_documents SET parse_status='ocr_failed' WHERE id='v2-a'"
        )

        assert internet_pdf_worker.recover_interrupted_ocr_jobs(db) == 1
        retry = internet_pdf_worker._find_next_pending_pdf(db)
        assert retry is not None and retry["v2_id"] == "v2-a"
        payload = json.loads(str(db.fetchone(
            "SELECT payload_json FROM knowledge_jobs WHERE id=?", (job_id,)
        )["payload_json"]))
        assert payload["transport"]["checkpoint"]["lastCommittedPage"] == 1
    finally:
        db.close()


def test_restart_after_committed_effect_must_reuse_one_stable_effect_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """产物已落库、完成回执尚未写回就崩溃时，重跑不得制造第二份产物。"""

    db_path, _pdf_path = _seed_pdf_job(tmp_path)
    db = _SqliteDb(db_path)
    observed_tokens: list[str] = []

    def commit_effect_then_die(*_args: Any, **kwargs: Any) -> None:
        token = str(kwargs["import_id"])
        observed_tokens.append(token)
        db.execute(
            "INSERT INTO effect_probe(effect_token, document_id) VALUES(?, ?)",
            (token, str(kwargs["document_id"])),
        )
        raise _SimulatedProcessDeath()

    monkeypatch.setattr(
        "app.services.knowledge_v2.ingest_document_knowledge",
        commit_effect_then_die,
    )
    monkeypatch.setattr(
        internet_pdf_worker,
        "_trigger_stage3_increment",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        internet_pdf_worker,
        "_require_authoritative_worker_import",
        lambda *_args, **_kwargs: (True, ""),
    )

    try:
        with pytest.raises(_SimulatedProcessDeath):
            internet_pdf_worker._process_one_pdf(
                db,
                object(),
                tmp_path,
                _pending(db),
            )

        assert internet_pdf_worker.recover_interrupted_ocr_jobs(db) == 1

        def retry_effect(*_args: Any, **kwargs: Any) -> None:
            token = str(kwargs["import_id"])
            observed_tokens.append(token)
            db.execute(
                "INSERT OR IGNORE INTO effect_probe(effect_token, document_id) VALUES(?, ?)",
                (token, str(kwargs["document_id"])),
            )

        monkeypatch.setattr(
            "app.services.knowledge_v2.ingest_document_knowledge",
            retry_effect,
        )
        assert internet_pdf_worker._process_one_pdf(
            db,
            object(),
            tmp_path,
            _pending(db),
        )

        effect_count = int(
            db.fetchone("SELECT COUNT(*) AS count FROM effect_probe")["count"]
        )
        receipt_count = int(
            db.fetchone(
                "SELECT COUNT(*) AS count FROM imports WHERE mode='internet_pdf_worker'"
            )["count"]
        )
    finally:
        db.close()

    assert len(set(observed_tokens)) == 1, (
        "同一 document 重启后换了新的随机 import_id，无法作为 once-only 幂等键"
    )
    assert effect_count == 1
    assert receipt_count == 1


def _register_page_job(db: _SqliteDb, pdf_path: Path, *, pages: int = 2) -> str:
    return page_pipeline.ensure_pdf_job(
        db,
        v2_document_id="v2-a",
        document_id="doc-a",
        client_id="client-a",
        sandbox_id="sandbox-a",
        organization_id="org-a",
        source_path=pdf_path,
        snapshot_path=pdf_path,
        source_version="sha256:dynamic-gate",
        total_pages=pages,
    )


def test_claim_contract_persists_scope_owner_expiry_and_rejects_stale_fence(
    tmp_path: Path,
) -> None:
    """动态门：检查真实行、真实围栏，不读取声明常量。"""
    db_path, pdf_path = _seed_pdf_job(tmp_path)
    db = _SqliteDb(db_path)
    try:
        job_id = _register_page_job(db, pdf_path, pages=1)
        first = page_pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner="pid:99999991:first",
            lease_seconds=1,
        )
        assert first is not None and first.fencing_token == 1
        assert page_pipeline.pause_pdf_job(db, first, reason="dynamic handoff")
        second = page_pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner=f"pid:{os.getpid()}:second",
            lease_seconds=30,
        )
        assert second is not None and second.fencing_token == 2
        row = db.fetchone(
            "SELECT client_id, sandbox_id, status, payload_json FROM knowledge_jobs WHERE id=?",
            (job_id,),
        )
        payload = json.loads(str(row["payload_json"]))
        assert (row["client_id"], row["sandbox_id"], row["status"]) == (
            "client-a", "sandbox-a", "running"
        )
        assert payload["scope"]["organization_id"] == "org-a"
        assert payload["transport"]["leaseOwner"] == second.lease_owner
        assert payload["transport"]["leaseExpiresAt"]
        assert page_pipeline.complete_pdf_job(db, first) is False
    finally:
        db.close()


def test_failed_page_keeps_checkpoint_and_retries_same_page(
    tmp_path: Path,
) -> None:
    """动态门：失败页有原因、不前移检查点，下一围栏从原页重试。"""
    db_path, pdf_path = _seed_pdf_job(tmp_path)
    db = _SqliteDb(db_path)
    try:
        job_id = _register_page_job(db, pdf_path)
        first = page_pipeline.claim_pdf_job(
            db, job_id=job_id, lease_owner="pid:99999991:first", lease_seconds=30
        )
        assert first is not None
        result = page_pipeline.run_pdf_pages(
            db,
            first,
            total_pages=2,
            process_page=lambda page: page_pipeline.PageDraft(
                content="第一页" if page == 1 else "",
                error="受控 OCR 失败" if page == 2 else "",
            ),
        )
        assert (result.failed_page, result.last_committed_page) == (2, 1)
        failed = db.fetchone(
            "SELECT status, payload_json, last_error FROM knowledge_jobs WHERE id=?",
            (job_id,),
        )
        assert failed["status"] == "failed"
        assert "受控 OCR 失败" in str(failed["last_error"])
        assert json.loads(str(failed["payload_json"]))["transport"]["checkpoint"][
            "lastCommittedPage"
        ] == 1

        retry = page_pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner=f"pid:{os.getpid()}:retry",
            lease_seconds=30,
        )
        assert retry is not None and retry.fencing_token == 2
        visited: list[int] = []
        resumed = page_pipeline.run_pdf_pages(
            db,
            retry,
            total_pages=2,
            process_page=lambda page: (
                visited.append(page) or page_pipeline.PageDraft(content="第二页重试成功")
            ),
        )
        assert visited == [2]
        assert resumed.failed_page is None and resumed.last_committed_page == 2
        assert page_pipeline.complete_pdf_job(db, retry)
    finally:
        db.close()


def test_shutdown_is_passed_into_page_ocr_and_releases_live_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """动态门：真实 worker 把停止信号传进单页 OCR，并在未提交页前安全暂停。"""
    db_path, _pdf_path = _seed_pdf_job(tmp_path)
    db = _SqliteDb(db_path)
    stop = threading.Event()
    entered = threading.Event()
    seen_events: list[threading.Event] = []
    errors: list[BaseException] = []

    monkeypatch.setattr(knowledge_v2, "inspect_pdf_page_count", lambda _path: 1)

    def controlled_page(
        _path: Path,
        *,
        page_number: int,
        title: str,
        ai_service: Any,
        stop_event: threading.Event | None,
    ) -> tuple[str, str]:
        del page_number, title, ai_service
        assert stop_event is not None
        seen_events.append(stop_event)
        entered.set()
        stop_event.wait(timeout=2)
        return "不应提交的页", ""

    monkeypatch.setattr(knowledge_v2, "extract_pdf_page_text", controlled_page)

    def run_worker() -> None:
        try:
            internet_pdf_worker._process_one_pdf(
                db,
                object(),
                tmp_path,
                _pending(db),
                stop_event=stop,
            )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run_worker)
    thread.start()
    assert entered.wait(timeout=2)
    stop.set()
    thread.join(timeout=2)
    try:
        assert not thread.is_alive()
        assert errors == []
        assert seen_events == [stop]
        row = db.fetchone(
            "SELECT status, payload_json FROM knowledge_jobs WHERE job_type=?",
            (page_pipeline.JOB_TYPE,),
        )
        payload = json.loads(str(row["payload_json"]))
        assert row["status"] == "queued"
        assert payload["transport"]["leaseOwner"] == ""
        assert payload["transport"]["checkpoint"]["lastCommittedPage"] == 0
        assert db.fetchone(
            "SELECT COUNT(*) AS count FROM internet_pdf_page_artifacts"
        )["count"] == 0
    finally:
        stop.set()
        db.close()
