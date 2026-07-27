from __future__ import annotations

import json
import inspect
import multiprocessing
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from app.services import internet_pdf_page_pipeline as pipeline
from app.services import internet_pdf_worker
from app.services import knowledge_v2


class _Db:
    def __init__(self, path: Path) -> None:
        self.conn = sqlite3.connect(
            path,
            isolation_level=None,
            check_same_thread=False,
            timeout=2.0,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=2000")

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        return self.conn.execute(query, params)

    def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self.conn.execute(query, params).fetchone()

    def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(query, params).fetchall())

    def run_in_transaction(
        self,
        callback: Callable[[sqlite3.Connection], Any],
        *,
        mode: str = "IMMEDIATE",
    ) -> Any:
        self.conn.execute(f"BEGIN {mode}")
        try:
            result = callback(self.conn)
            self.conn.execute("COMMIT")
            return result
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self.conn.close()


class _HardCrash(BaseException):
    pass


def _hold_live_claim(
    db_path: str,
    job_id: str,
    ready: Any,
    release: Any,
) -> None:
    db = _Db(Path(db_path))
    claim = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:holder",
        lease_seconds=30,
    )
    ready.put(claim.fencing_token if claim else 0)
    release.wait(10)
    db.close()


def _attempt_competing_claim(db_path: str, job_id: str, result: Any) -> None:
    db = _Db(Path(db_path))
    claim = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:contender",
        lease_seconds=30,
    )
    result.put(claim.fencing_token if claim else 0)
    db.close()


def _commit_page_one_then_hard_exit(db_path: str, job_id: str) -> None:
    db = _Db(Path(db_path))
    claim = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:hard-crash",
        lease_seconds=1,
        now=_at(0),
    )
    if claim is None:
        os._exit(91)
    artifact_id = pipeline.commit_page_artifact(
        db,
        claim,
        page_number=1,
        draft=pipeline.PageDraft(content="子进程已提交第一页"),
        now=_at(0),
    )
    os._exit(17 if artifact_id else 92)


def _seed(tmp_path: Path) -> tuple[Path, Path, str]:
    db_path = tmp_path / "page-pipeline.sqlite3"
    pdf_path = tmp_path / "two-pages.pdf"
    pdf_path.write_bytes(b"%PDF-two-page-controlled-fixture")
    db = _Db(db_path)
    pipeline.ensure_pipeline_schema(db)
    job_id = pipeline.ensure_pdf_job(
        db,
        v2_document_id="v2-a",
        document_id="doc-a",
        client_id="client-a",
        sandbox_id="sandbox-a",
        organization_id="org-a",
        source_path=pdf_path,
        snapshot_path=pdf_path,
        source_version="sha256:fixture-v1",
        total_pages=2,
    )
    db.close()
    return db_path, pdf_path, job_id


def _seed_worker_db(tmp_path: Path) -> tuple[_Db, Path, dict[str, str]]:
    db = _Db(tmp_path / "worker.sqlite3")
    db.execute(
        """CREATE TABLE sandboxes(
               id TEXT PRIMARY KEY, status TEXT, organization_id TEXT
           )"""
    )
    db.execute(
        """CREATE TABLE clients(
               id TEXT PRIMARY KEY, sandbox_id TEXT
           )"""
    )
    db.execute(
        """CREATE TABLE documents(
               id TEXT PRIMARY KEY, client_id TEXT, title TEXT, path TEXT,
               kind TEXT, created_at TEXT
           )"""
    )
    db.execute(
        """CREATE TABLE v2_documents(
               id TEXT PRIMARY KEY, document_id TEXT, client_id TEXT,
               file_name TEXT, original_path TEXT, imported_at TEXT,
               updated_at TEXT, parse_status TEXT, parse_error TEXT,
               content_domain TEXT, kind TEXT, organization_id TEXT
           )"""
    )
    db.execute(
        """CREATE TABLE imports(
               id TEXT PRIMARY KEY, client_id TEXT, source_path TEXT,
               mode TEXT, status TEXT, imported_count INTEGER,
               skipped_count INTEGER, created_at TEXT
           )"""
    )
    pdf_path = tmp_path / "worker-two-pages.pdf"
    pdf_path.write_bytes(b"%PDF-controlled-worker-fixture")
    db.execute(
        "INSERT INTO sandboxes(id, status, organization_id) VALUES('sandbox-w', 'active', 'org-w')"
    )
    db.execute(
        "INSERT INTO clients(id, sandbox_id) VALUES('client-w', 'sandbox-w')"
    )
    db.execute(
        "INSERT INTO documents(id, client_id, title) VALUES('doc-w', 'client-w', '两页年报')"
    )
    db.execute(
        """INSERT INTO v2_documents(
               id, document_id, client_id, file_name, original_path,
               imported_at, updated_at, parse_status, content_domain, kind,
               organization_id
           ) VALUES('v2-w', 'doc-w', 'client-w', '两页年报.pdf', ?,
                    '2026-07-20T00:00:00+00:00', '2026-07-20T00:00:00+00:00',
                    'pending_ocr', 'internet_enrichment', 'pdf', 'org-w')""",
        (str(pdf_path),),
    )
    return db, pdf_path, {
        "v2_id": "v2-w",
        "document_id": "doc-w",
        "client_id": "client-w",
        "sandbox_id": "sandbox-w",
        "organization_id": "org-w",
        "document_organization_id": "org-w",
        "file_name": "两页年报.pdf",
        "original_path": str(pdf_path),
        "title": "两页年报",
    }


def _at(second: int) -> datetime:
    return datetime(2026, 7, 20, 0, 0, second, tzinfo=timezone.utc)


def test_real_pdf_page_extractor_reads_only_requested_native_text_page(
    tmp_path: Path,
) -> None:
    if not knowledge_v2.HAS_PYMUPDF or knowledge_v2.fitz is None:
        pytest.skip("PyMuPDF unavailable")
    pdf_path = tmp_path / "native-two-page.pdf"
    document = knowledge_v2.fitz.open()
    document.new_page().insert_text((72, 72), "PAGE ONE FACT")
    document.new_page().insert_text((72, 72), "PAGE TWO FACT")
    document.save(str(pdf_path))
    document.close()

    text, error = knowledge_v2.extract_pdf_page_text(
        pdf_path,
        page_number=2,
        title="native fixture",
        ai_service=None,
    )
    assert "PAGE TWO FACT" in text
    assert "PAGE ONE FACT" not in text
    assert error == ""
    assert "pre_extracted_document" in inspect.signature(
        knowledge_v2.ingest_document_knowledge
    ).parameters


def test_two_processes_cannot_steal_a_live_pdf_lease(tmp_path: Path) -> None:
    db_path, _pdf_path, job_id = _seed(tmp_path)
    context = multiprocessing.get_context("spawn")
    ready = context.Queue()
    result = context.Queue()
    release = context.Event()
    holder = context.Process(
        target=_hold_live_claim,
        args=(str(db_path), job_id, ready, release),
    )
    contender = context.Process(
        target=_attempt_competing_claim,
        args=(str(db_path), job_id, result),
    )
    holder.start()
    assert ready.get(timeout=10) == 1
    contender.start()
    assert result.get(timeout=10) == 0
    contender.join(timeout=10)
    release.set()
    holder.join(timeout=10)
    assert contender.exitcode == 0
    assert holder.exitcode == 0


def test_hard_crashed_process_resumes_at_page_two_with_higher_fence(
    tmp_path: Path,
) -> None:
    db_path, _pdf_path, job_id = _seed(tmp_path)
    context = multiprocessing.get_context("spawn")
    child = context.Process(
        target=_commit_page_one_then_hard_exit,
        args=(str(db_path), job_id),
    )
    child.start()
    child.join(timeout=10)
    assert child.exitcode == 17

    db = _Db(db_path)
    resumed = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:after-hard-crash",
        lease_seconds=30,
        now=_at(2),
    )
    assert resumed is not None and resumed.fencing_token == 2
    visited: list[int] = []
    result = pipeline.run_pdf_pages(
        db,
        resumed,
        total_pages=2,
        process_page=lambda page: (
            visited.append(page)
            or pipeline.PageDraft(content=f"恢复后第{page}页")
        ),
    )
    assert visited == [2]
    assert result.last_committed_page == 2
    assert pipeline.complete_pdf_job(db, resumed) is True
    assert [
        (int(row["page_number"]), str(row["content"]))
        for row in pipeline.load_page_artifacts(db, job_id=job_id)
    ] == [(1, "子进程已提交第一页"), (2, "恢复后第2页")]
    db.close()


def test_live_owner_is_not_stolen_but_expired_dead_owner_gets_higher_fence(
    tmp_path: Path,
) -> None:
    db_path, _pdf_path, job_id = _seed(tmp_path)
    db = _Db(db_path)
    try:
        live = pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner=f"pid:{os.getpid()}:live",
            lease_seconds=1,
            now=_at(0),
        )
        assert live is not None and live.fencing_token == 1
        assert pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner="pid:99999991:contender",
            lease_seconds=10,
            now=_at(2),
        ) is None

        assert pipeline.pause_pdf_job(db, live, reason="controlled handoff") is True
        dead = pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner="pid:99999991:dead",
            lease_seconds=1,
            now=_at(3),
        )
        assert dead is not None and dead.fencing_token == 2
        takeover = pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner=f"pid:{os.getpid()}:takeover",
            lease_seconds=10,
            now=_at(5),
        )
        assert takeover is not None and takeover.fencing_token == 3
        before_stale_writes = {
            "job": tuple(db.fetchone(
                "SELECT status, payload_json, processed_items, last_error FROM knowledge_jobs WHERE id=?",
                (job_id,),
            )),
            "artifacts": [tuple(row) for row in db.fetchall(
                "SELECT * FROM internet_pdf_page_artifacts WHERE job_id=? ORDER BY page_number",
                (job_id,),
            )],
            "events": [tuple(row) for row in db.fetchall(
                "SELECT * FROM knowledge_job_events WHERE job_id=? ORDER BY id",
                (job_id,),
            )],
        }
        assert pipeline.commit_page_artifact(
            db,
            dead,
            page_number=1,
            draft=pipeline.PageDraft(content="旧围栏不得落地"),
            now=_at(6),
        ) is None
        assert pipeline.pause_pdf_job(db, dead, reason="旧围栏不得暂停") is False
        assert pipeline.fail_pdf_job(db, dead, reason="旧围栏不得失败") is False
        assert pipeline.complete_pdf_job(db, dead) is False
        after_stale_writes = {
            "job": tuple(db.fetchone(
                "SELECT status, payload_json, processed_items, last_error FROM knowledge_jobs WHERE id=?",
                (job_id,),
            )),
            "artifacts": [tuple(row) for row in db.fetchall(
                "SELECT * FROM internet_pdf_page_artifacts WHERE job_id=? ORDER BY page_number",
                (job_id,),
            )],
            "events": [tuple(row) for row in db.fetchall(
                "SELECT * FROM knowledge_job_events WHERE job_id=? ORDER BY id",
                (job_id,),
            )],
        }
        assert after_stale_writes == before_stale_writes
        pipeline.run_pdf_pages(
            db,
            takeover,
            total_pages=2,
            process_page=lambda page: pipeline.PageDraft(content=f"围栏页{page}"),
        )
        assert pipeline.complete_pdf_job(db, takeover) is True
    finally:
        db.close()


def test_startup_recovery_releases_only_expired_dead_owner(tmp_path: Path) -> None:
    db_path, _pdf_path, job_id = _seed(tmp_path)
    db = _Db(db_path)
    live = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:still-live",
        lease_seconds=1,
        now=_at(0),
    )
    assert live is not None
    assert pipeline.recover_expired_dead_pdf_jobs(db, now=_at(2)) == []
    assert pipeline.pause_pdf_job(db, live, reason="handoff to dead fixture") is True
    dead = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner="pid:99999991:dead-for-recovery",
        lease_seconds=1,
        now=_at(3),
    )
    assert dead is not None
    recovered = pipeline.recover_expired_dead_pdf_jobs(db, now=_at(5))
    assert recovered == [{
        "_job_id": job_id,
        "client_id": "client-a",
        "document_id": "doc-a",
        "organization_id": "org-a",
        "sandbox_id": "sandbox-a",
        "snapshot_path": str(_pdf_path.resolve()),
        "source_path": str(_pdf_path.resolve()),
        "source_version": "sha256:fixture-v1",
        "total_pages": 2,
        "v2_document_id": "v2-a",
    }]
    assert db.fetchone(
        "SELECT status FROM knowledge_jobs WHERE id=?", (job_id,)
    )["status"] == "queued"
    db.close()


def test_page_effect_and_checkpoint_are_atomic_and_restart_begins_at_page_two(
    tmp_path: Path,
) -> None:
    db_path, _pdf_path, job_id = _seed(tmp_path)
    db = _Db(db_path)
    first = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner="pid:99999991:first",
        lease_seconds=1,
        now=_at(0),
    )
    assert first is not None

    def die_after_page_one(page_number: int, _artifact_id: str) -> None:
        assert page_number == 1
        raise _HardCrash()

    try:
        with pytest.raises(_HardCrash):
            pipeline.run_pdf_pages(
                db,
                first,
                total_pages=2,
                process_page=lambda page: pipeline.PageDraft(
                    content=f"第{page}页事实",
                    error="",
                ),
                after_page_commit=die_after_page_one,
                clock=lambda: _at(0),
            )
    finally:
        db.close()

    restarted = _Db(db_path)
    try:
        after_first_page = json.loads(str(restarted.fetchone(
            "SELECT payload_json FROM knowledge_jobs WHERE id=?", (job_id,)
        )["payload_json"]))
        assert after_first_page["transport"]["leaseExpiresAt"] == _at(1).isoformat()
        second = pipeline.claim_pdf_job(
            restarted,
            job_id=job_id,
            lease_owner=f"pid:{os.getpid()}:restart",
            lease_seconds=10,
            now=_at(2),
        )
        assert second is not None and second.fencing_token == 2
        visited: list[int] = []
        result = pipeline.run_pdf_pages(
            restarted,
            second,
            total_pages=2,
            process_page=lambda page: (
                visited.append(page)
                or pipeline.PageDraft(content=f"第{page}页事实", error="")
            ),
            clock=lambda: _at(2),
        )
        rows = restarted.fetchall(
            "SELECT id, page_number, content FROM internet_pdf_page_artifacts ORDER BY page_number"
        )
        envelope = json.loads(
            str(restarted.fetchone(
                "SELECT payload_json FROM knowledge_jobs WHERE id=?", (job_id,)
            )["payload_json"])
        )
        assert visited == [2]
        assert result.last_committed_page == 2
        assert [(row["page_number"], row["content"]) for row in rows] == [
            (1, "第1页事实"),
            (2, "第2页事实"),
        ]
        assert len({str(row["id"]) for row in rows}) == 2
        assert envelope["transport"]["checkpoint"]["lastCommittedPage"] == 2
    finally:
        restarted.close()


def test_page_commit_never_moves_lease_expiry_backward_when_clock_rewinds(
    tmp_path: Path,
) -> None:
    db_path, _pdf_path, job_id = _seed(tmp_path)
    db = _Db(db_path)
    try:
        claim = pipeline.claim_pdf_job(
            db,
            job_id=job_id,
            lease_owner=f"pid:{os.getpid()}:clock-rewind",
            lease_seconds=10,
            now=_at(3),
        )
        assert claim is not None
        assert pipeline.commit_page_artifact(
            db,
            claim,
            page_number=1,
            draft=pipeline.PageDraft(content="时钟回拨时仍保留租约"),
            now=_at(1),
        ) is not None
        payload = json.loads(str(db.fetchone(
            "SELECT payload_json FROM knowledge_jobs WHERE id=?", (job_id,)
        )["payload_json"]))
        assert payload["transport"]["leaseExpiresAt"] == _at(13).isoformat()
    finally:
        db.close()


def test_shutdown_pauses_only_after_page_commit_then_restart_completes_once(
    tmp_path: Path,
) -> None:
    db_path, _pdf_path, job_id = _seed(tmp_path)
    db = _Db(db_path)
    stop = threading.Event()
    claim = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:shutdown",
        lease_seconds=10,
        now=_at(0),
    )
    assert claim is not None

    def request_stop_after_commit(page_number: int, _artifact_id: str) -> None:
        assert page_number == 1
        stop.set()

    result = pipeline.run_pdf_pages(
        db,
        claim,
        total_pages=2,
        process_page=lambda page: pipeline.PageDraft(content=f"页{page}", error=""),
        stop_event=stop,
        after_page_commit=request_stop_after_commit,
    )
    assert result.stopped is True and result.last_committed_page == 1
    assert db.fetchone(
        "SELECT status FROM knowledge_jobs WHERE id=?", (job_id,)
    )["status"] == "queued"

    resumed = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:resumed",
        lease_seconds=10,
        now=_at(2),
    )
    assert resumed is not None
    result = pipeline.run_pdf_pages(
        db,
        resumed,
        total_pages=2,
        process_page=lambda page: pipeline.PageDraft(content=f"页{page}", error=""),
    )
    assert result.stopped is False and result.last_committed_page == 2
    assert pipeline.complete_pdf_job(db, resumed) is True
    assert pipeline.complete_pdf_job(db, resumed) is False
    terminal_count = int(db.fetchone(
        "SELECT COUNT(*) AS count FROM knowledge_job_events WHERE job_id=? AND message='internet pdf completed'",
        (job_id,),
    )["count"])
    assert terminal_count == 1
    db.close()


def test_page_insert_rolls_back_when_checkpoint_update_fails(tmp_path: Path) -> None:
    db_path, _pdf_path, job_id = _seed(tmp_path)
    db = _Db(db_path)
    claim = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:atomic",
        lease_seconds=10,
        now=_at(0),
    )
    assert claim is not None
    db.execute(
        """
        CREATE TRIGGER reject_page_checkpoint
        BEFORE UPDATE OF payload_json ON knowledge_jobs
        WHEN json_extract(NEW.payload_json, '$.transport.checkpoint.lastCommittedPage') = 1
        BEGIN
            SELECT RAISE(ABORT, 'checkpoint rejected');
        END
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="checkpoint rejected"):
        pipeline.commit_page_artifact(
            db,
            claim,
            page_number=1,
            draft=pipeline.PageDraft(content="不得留下的半页", error=""),
        )
    assert int(db.fetchone(
        "SELECT COUNT(*) AS count FROM internet_pdf_page_artifacts"
    )["count"]) == 0
    db.close()


def test_empty_page_and_failed_page_have_distinct_persisted_meaning(
    tmp_path: Path,
) -> None:
    db_path, _pdf_path, job_id = _seed(tmp_path)
    db = _Db(db_path)
    claim = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:empty-vs-failed",
        lease_seconds=30,
    )
    assert claim is not None
    result = pipeline.run_pdf_pages(
        db,
        claim,
        total_pages=2,
        process_page=lambda page: pipeline.PageDraft(
            content="",
            error="" if page == 1 else "受控视觉 OCR 失败",
        ),
    )
    rows = pipeline.load_page_artifacts(db, job_id=job_id)
    assert [(row["page_number"], row["artifact_status"]) for row in rows] == [
        (1, "empty"),
        (2, "failed"),
    ]
    assert rows[0]["error"] == ""
    assert rows[1]["error"] == "受控视觉 OCR 失败"
    assert result.failed_page == 2 and result.last_committed_page == 1
    payload = json.loads(str(db.fetchone(
        "SELECT payload_json FROM knowledge_jobs WHERE id=?", (job_id,)
    )["payload_json"]))
    assert payload["transport"]["checkpoint"]["lastCommittedPage"] == 1
    assert payload["transport"]["leaseOwner"] == ""
    db.close()


def test_mid_run_source_swap_fails_closed_without_mixing_pages(tmp_path: Path) -> None:
    source_path = tmp_path / "source.pdf"
    snapshot_path = tmp_path / "snapshot.pdf"
    source_path.write_bytes(b"frozen-version-one")
    snapshot_path.write_bytes(source_path.read_bytes())
    source_hash = knowledge_v2.hash_file_bytes(source_path)
    db = _Db(tmp_path / "source-swap.sqlite3")
    job_id = pipeline.ensure_pdf_job(
        db,
        v2_document_id="v2-swap",
        document_id="doc-swap",
        client_id="client-swap",
        sandbox_id="sandbox-swap",
        organization_id="org-swap",
        source_path=source_path,
        snapshot_path=snapshot_path,
        source_version=f"sha256:{source_hash}",
        total_pages=2,
    )
    claim = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:source-swap",
        lease_seconds=30,
    )
    assert claim is not None
    verification_count = 0

    def verify() -> None:
        nonlocal verification_count
        verification_count += 1
        if verification_count == 3:
            source_path.write_bytes(b"replacement-version-two")
        internet_pdf_worker._verify_frozen_pdf_source(
            source_path=source_path,
            snapshot_path=snapshot_path,
            source_version=f"sha256:{source_hash}",
        )

    result = pipeline.run_pdf_pages(
        db,
        claim,
        total_pages=2,
        process_page=lambda page: pipeline.PageDraft(content=f"旧来源第{page}页"),
        verify_source=verify,
    )
    rows = pipeline.load_page_artifacts(db, job_id=job_id)
    assert result.failed_page == 2 and result.last_committed_page == 1
    assert [(row["page_number"], row["artifact_status"], row["content"]) for row in rows] == [
        (1, "ready", "旧来源第1页"),
        (2, "failed", ""),
    ]
    assert "original source changed" in str(rows[1]["error"])
    db.close()


def test_real_worker_does_not_commit_page_after_stop_then_retries_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, pdf_path, pending = _seed_worker_db(tmp_path)
    stop = threading.Event()
    visited: list[int] = []
    ingested_sections: list[list[dict[str, str]]] = []

    monkeypatch.setattr(knowledge_v2, "inspect_pdf_page_count", lambda _path: 2)
    monkeypatch.setattr(knowledge_v2, "hash_file_bytes", lambda _path: "fixture-worker-v1")

    def extract_page(
        _path: Path,
        *,
        page_number: int,
        title: str,
        ai_service: Any,
        stop_event: Any | None = None,
    ) -> tuple[str, str]:
        del title, ai_service, stop_event
        visited.append(page_number)
        if page_number == 1 and len(visited) == 1:
            stop.set()
        return f"第{page_number}页真实资料", ""

    monkeypatch.setattr(knowledge_v2, "extract_pdf_page_text", extract_page)

    def ingest_stub(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        extracted = kwargs["pre_extracted_document"]
        assert extracted is not None
        ingested_sections.append(extracted.sections)
        db.execute(
            "UPDATE v2_documents SET parse_status='ready', parse_error=NULL WHERE id='v2-w'"
        )
        return {"knowledge_document_id": "knowledge-w"}

    monkeypatch.setattr(knowledge_v2, "ingest_document_knowledge", ingest_stub)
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
        pending,
        stop_event=stop,
    ) is False
    assert visited == [1]
    assert db.fetchone("SELECT parse_status FROM v2_documents WHERE id='v2-w'")[
        "parse_status"
    ] == "pending_ocr"

    stop.clear()
    assert internet_pdf_worker._process_one_pdf(
        db,
        object(),
        tmp_path,
        pending,
        stop_event=stop,
    ) is True
    assert visited == [1, 1, 2]
    assert ingested_sections == [[
        {"title": "第 1 页", "text": "第1页真实资料"},
        {"title": "第 2 页", "text": "第2页真实资料"},
    ]]
    job = db.fetchone(
        "SELECT id, status, processed_items FROM knowledge_jobs WHERE job_type=?",
        (pipeline.JOB_TYPE,),
    )
    assert job is not None
    assert (job["status"], job["processed_items"]) == ("completed", 2)
    assert [
        int(row["page_number"])
        for row in pipeline.load_page_artifacts(db, job_id=str(job["id"]))
    ] == [1, 2]
    assert pdf_path.exists()
    db.close()


def test_startup_reconciles_crash_after_ingest_before_terminal_event_once(
    tmp_path: Path,
) -> None:
    db, pdf_path, _pending = _seed_worker_db(tmp_path)
    expired_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
    job_id = pipeline.ensure_pdf_job(
        db,
        v2_document_id="v2-w",
        document_id="doc-w",
        client_id="client-w",
        sandbox_id="sandbox-w",
        organization_id="org-w",
        source_path=pdf_path,
        snapshot_path=pdf_path,
        source_version="sha256:terminal-window",
        total_pages=2,
    )
    claim = pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner="pid:99999991:crashed-after-ingest",
        lease_seconds=1,
        now=expired_at,
    )
    assert claim is not None
    for page in (1, 2):
        assert pipeline.commit_page_artifact(
            db,
            claim,
            page_number=page,
            draft=pipeline.PageDraft(content=f"已入库第{page}页"),
            now=expired_at,
        ) is not None
    db.execute("UPDATE v2_documents SET parse_status='ready' WHERE id='v2-w'")
    db.execute(
        """INSERT INTO imports(
               id, client_id, source_path, mode, status, imported_count,
               skipped_count, created_at
           ) VALUES('imp-terminal-window', 'client-w', ?,
                    'internet_pdf_worker', 'running', 0, 0, ?)""",
        (str(pdf_path), expired_at.isoformat()),
    )

    assert internet_pdf_worker.recover_interrupted_ocr_jobs(db) == 0
    assert db.fetchone(
        "SELECT status FROM knowledge_jobs WHERE id=?", (job_id,)
    )["status"] == "completed"
    assert internet_pdf_worker.recover_interrupted_ocr_jobs(db) == 0
    assert int(db.fetchone(
        """SELECT COUNT(*) AS count FROM knowledge_job_events
           WHERE job_id=? AND message='internet pdf completed'""",
        (job_id,),
    )["count"]) == 1
    assert db.fetchone(
        "SELECT status FROM imports WHERE id='imp-terminal-window'"
    )["status"] == "completed"
    db.close()
