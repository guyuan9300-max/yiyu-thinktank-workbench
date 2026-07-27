from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from app.db import Database
from app.services.background_work_registry import BackgroundWorkRegistry
from app.services.template_fill_run_lifecycle import (
    cas_update_template_fill_run,
    fail_active_template_fill_runs,
)


NOW = "2026-07-19T12:00:00"


def _seed_run(db: Database, run_id: str, *, status: str = "running") -> None:
    db.execute(
        """
        INSERT INTO sandboxes(id, kind, name, status, created_at, updated_at)
        VALUES('sandbox-template-life', 'local', '模板生命周期', 'active', ?, ?)
        ON CONFLICT(id) DO NOTHING
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES('client-template-life', 'sandbox-template-life', '模板客户', '', '', '', '', '', ?, ?)
        ON CONFLICT(id) DO NOTHING
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO client_template_fill_runs(
            id, client_id, template_name, template_path, status, phase, progress,
            stage_label, elapsed_ms, field_count, processed_count, filled_count,
            missing_count, current_field_label, evidence_titles_json, fields_json,
            output_path, error_message, created_at, updated_at
        ) VALUES(?, 'client-template-life', '模板.docx', '/tmp/模板.docx', ?, 'writing', 80,
                 '旧 worker 正在写入', 1000, 2, 2, 2, 0, '机构简介', '["私密证据"]',
                 '[{"label":"机构简介","value":"私密结果"}]', '/tmp/old-output.docx', NULL, ?, ?)
        """,
        (run_id, status, NOW, NOW),
    )


def test_timeout_rotation_returns_failed_without_waiting_for_blocked_old_worker(tmp_path) -> None:
    db = Database(tmp_path / "bounded-timeout.db")
    _seed_run(db, "run-bounded-timeout")
    registry = BackgroundWorkRegistry()
    old = ThreadPoolExecutor(max_workers=1, thread_name_prefix="template-old")
    registry.register_executor("template-fill-executor", old)
    entered = threading.Event()
    release = threading.Event()

    def blocked() -> None:
        entered.set()
        release.wait(timeout=5.0)

    old.submit(blocked)
    assert entered.wait(timeout=1.0)
    replacement = ThreadPoolExecutor(max_workers=1, thread_name_prefix="template-new")
    started = time.monotonic()
    assert cas_update_template_fill_run(
        db,
        "run-bounded-timeout",
        {
            "status": "failed",
            "phase": "failed",
            "fields_json": "[]",
            "evidence_titles_json": "[]",
            "output_path": None,
            "error_message": "timeout",
            "updated_at": NOW,
        },
    )
    registry.replace_executor_nonblocking("template-fill-executor", replacement)
    elapsed = time.monotonic() - started

    try:
        assert elapsed < 0.25
        row = db.fetchone("SELECT status FROM client_template_fill_runs WHERE id = 'run-bounded-timeout'")
        assert row is not None and row["status"] == "failed"
        assert registry.submit_owned("template-fill-executor", lambda: "new").result(timeout=1.0) == "new"
    finally:
        release.set()
        registry.stop_and_join(join_timeout_seconds=1.0)


def test_timeout_terminal_state_rejects_late_worker_completion_and_publication(tmp_path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_run(db, "run-timeout")

    timeout_won = cas_update_template_fill_run(
        db,
        "run-timeout",
        {
            "status": "failed",
            "phase": "failed",
            "stage_label": "模板填写超时，已自动停止",
            "field_count": 0,
            "processed_count": 0,
            "filled_count": 0,
            "missing_count": 0,
            "current_field_label": None,
            "evidence_titles_json": "[]",
            "fields_json": "[]",
            "output_path": None,
            "error_message": "timeout",
            "updated_at": NOW,
        },
    )
    late_worker_won = cas_update_template_fill_run(
        db,
        "run-timeout",
        {
            "status": "completed",
            "phase": "completed",
            "fields_json": '[{"label":"机构简介","value":"旧 worker 翻案"}]',
            "output_path": "/tmp/late-output.docx",
            "updated_at": "2026-07-19T12:00:01",
        },
    )

    row = db.fetchone("SELECT * FROM client_template_fill_runs WHERE id = 'run-timeout'")
    assert timeout_won is True
    assert late_worker_won is False
    assert row is not None
    assert row["status"] == "failed"
    assert row["fields_json"] == "[]"
    assert row["evidence_titles_json"] == "[]"
    assert row["output_path"] is None


def test_sparse_update_from_stale_snapshot_preserves_concurrent_worker_progress(tmp_path) -> None:
    db = Database(tmp_path / "sparse-update.db")
    _seed_run(db, "run-sparse")

    # A observes an old row before B publishes newer progress and results.
    stale_a = db.fetchone(
        "SELECT * FROM client_template_fill_runs WHERE id = 'run-sparse'"
    )
    assert stale_a is not None
    assert cas_update_template_fill_run(
        db,
        "run-sparse",
        {
            "progress": 91.0,
            "processed_count": 7,
            "filled_count": 6,
            "current_field_label": "最新字段",
            "fields_json": '[{"label":"最新字段","value":"B 的新结果"}]',
            "updated_at": "2026-07-19T12:00:01",
        },
    )

    # A only owns status/stage.  Its stale snapshot must not be expanded into a
    # full-row update that rolls B's progress or result fields back.
    assert cas_update_template_fill_run(
        db,
        "run-sparse",
        {
            "status": str(stale_a["status"]),
            "stage_label": "A 只更新阶段说明",
            "updated_at": "2026-07-19T12:00:02",
        },
    )

    row = db.fetchone(
        "SELECT * FROM client_template_fill_runs WHERE id = 'run-sparse'"
    )
    assert row is not None
    assert row["status"] == "running"
    assert row["stage_label"] == "A 只更新阶段说明"
    assert row["progress"] == 91.0
    assert row["processed_count"] == 7
    assert row["filled_count"] == 6
    assert row["current_field_label"] == "最新字段"
    assert row["fields_json"] == '[{"label":"最新字段","value":"B 的新结果"}]'


def test_clock_rollback_never_regresses_run_version(tmp_path) -> None:
    db = Database(tmp_path / "clock-rollback.db")
    _seed_run(db, "run-clock-rollback")
    future_version = "2099-07-19T12:00:00.000000"
    db.execute(
        "UPDATE client_template_fill_runs SET updated_at = ? WHERE id = ?",
        (future_version, "run-clock-rollback"),
    )

    assert cas_update_template_fill_run(
        db,
        "run-clock-rollback",
        {
            "progress": 90.0,
            "stage_label": "系统时间回拨期间仍继续",
            "updated_at": "2026-07-19T11:59:59.000000",
        },
    )

    row = db.fetchone(
        "SELECT progress, stage_label, updated_at FROM client_template_fill_runs WHERE id = ?",
        ("run-clock-rollback",),
    )
    assert row is not None
    assert row["progress"] == 90.0
    assert row["stage_label"] == "系统时间回拨期间仍继续"
    assert datetime.fromisoformat(str(row["updated_at"])) > datetime.fromisoformat(future_version)


def test_concurrent_backdated_updates_each_advance_logical_version(tmp_path) -> None:
    db = Database(tmp_path / "concurrent-clock-rollback.db")
    _seed_run(db, "run-concurrent-rollback")
    future_version = "2099-07-19T12:00:00.000000"
    db.execute(
        "UPDATE client_template_fill_runs SET updated_at = ? WHERE id = ?",
        (future_version, "run-concurrent-rollback"),
    )
    ready = threading.Barrier(3)
    results: list[bool] = []

    def publish_progress(processed_count: int) -> None:
        ready.wait(timeout=5.0)
        results.append(
            cas_update_template_fill_run(
                db,
                "run-concurrent-rollback",
                {
                    "processed_count": processed_count,
                    "updated_at": "2026-07-19T11:59:59.000000",
                },
            )
        )

    workers = [
        threading.Thread(target=publish_progress, args=(count,))
        for count in (1, 2)
    ]
    for worker in workers:
        worker.start()
    ready.wait(timeout=5.0)
    for worker in workers:
        worker.join(timeout=5.0)

    row = db.fetchone(
        "SELECT processed_count, updated_at FROM client_template_fill_runs WHERE id = ?",
        ("run-concurrent-rollback",),
    )
    assert results == [True, True]
    assert row is not None
    assert row["processed_count"] in {1, 2}
    assert str(row["updated_at"]) == "2099-07-19T12:00:00.000002"
    assert (datetime.now() - datetime.fromisoformat(str(row["updated_at"]))).total_seconds() < 0


@pytest.mark.parametrize("mode", ["missing", "submit_error"])
def test_executor_admission_failure_never_creates_queued_zombie(tmp_path, mode: str) -> None:
    db = Database(tmp_path / f"{mode}.db")
    registry = BackgroundWorkRegistry()
    executor: ThreadPoolExecutor | None = None
    if mode == "submit_error":
        executor = ThreadPoolExecutor(max_workers=1)
        executor.shutdown(wait=True)
        registry.register_executor("template-fill-executor", executor)

    def create_row() -> None:
        _seed_run(db, f"run-{mode}", status="queued")

    with pytest.raises(RuntimeError):
        registry.submit_owned_batch(
            "template-fill-executor",
            [lambda: None],
            before_start=create_row,
        )

    assert db.scalar("SELECT COUNT(*) FROM client_template_fill_runs") == 0
    registry.stop_and_join(join_timeout_seconds=0.5)


def test_restart_recovery_fails_once_never_resubmits_and_remains_terminal(tmp_path) -> None:
    db = Database(tmp_path / "restart.db")
    _seed_run(db, "run-restart", status="queued")

    first = fail_active_template_fill_runs(
        db,
        updated_at="2026-07-19T12:00:01",
        stage_label="应用重启，原查看者权限已失效",
        error_message="请重新发起模板填写。",
    )
    second = fail_active_template_fill_runs(
        db,
        updated_at="2026-07-19T12:00:02",
        stage_label="不应重复覆盖",
        error_message="不应重复覆盖",
    )

    row = db.fetchone("SELECT * FROM client_template_fill_runs WHERE id = 'run-restart'")
    assert first == ["run-restart"]
    assert second == []
    assert row is not None
    assert row["status"] == "failed"
    assert row["stage_label"] == "应用重启，原查看者权限已失效"
    assert row["fields_json"] == "[]"
    assert row["output_path"] is None
