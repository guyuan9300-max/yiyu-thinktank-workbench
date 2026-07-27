from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import main as app_main
from app.services import team_sync_executor
from app.services.background_work_registry import BackgroundWorkRegistry


_LONG_LIVED_WORKER_NAMES = {
    "bg-reap-chat-runs",
    "bg-exp-wall-sync",
    "internet_pdf_ocr_worker",
    "deep-read-worker",
    "team-sync-worker",
    "knowledge-worker",
    "analysis-job-worker",
}


def _thread_ids() -> set[int]:
    return {
        thread.ident
        for thread in threading.enumerate()
        if thread.ident is not None
    }


def test_create_app_does_not_start_business_threads_before_lifespan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Object construction must not create an ownerless database worker."""

    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    before = _thread_ids()
    app = app_main.create_app(tmp_path / "construction-only")
    state = app.state.app_state
    try:
        time.sleep(0.05)
        leaked = [
            thread.name
            for thread in threading.enumerate()
            if thread.ident not in before and thread.name in _LONG_LIVED_WORKER_NAMES
        ]
        assert leaked == []
        assert state.background_work_registry.alive_thread_names() == []
    finally:
        state.background_work_registry.stop_and_join(join_timeout_seconds=1.0)
        state.db.conn.close()


def test_isolated_test_mode_can_start_only_the_dna_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    monkeypatch.setenv("YIYU_START_DNA_WORKER_ONLY_FOR_TESTS", "1")
    app = app_main.create_app(tmp_path / "dna-only")
    state = app.state.app_state
    with TestClient(app):
        assert state.background_work_registry.alive_thread_names() == [
            "client-dna-worker-test-only"
        ]
    assert state.background_work_registry.alive_thread_names() == []
    state.db.conn.close()


def test_isolated_test_mode_can_start_only_the_vector_projection_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    monkeypatch.delenv("YIYU_START_DNA_WORKER_ONLY_FOR_TESTS", raising=False)
    monkeypatch.setenv(
        "YIYU_START_VECTOR_PROJECTION_WORKER_ONLY_FOR_TESTS",
        "1",
    )
    app = app_main.create_app(tmp_path / "vector-only")
    state = app.state.app_state
    with TestClient(app):
        assert state.background_work_registry.alive_thread_names() == [
            "vector-projection-worker-test-only"
        ]
    assert state.background_work_registry.alive_thread_names() == []
    state.db.conn.close()


def test_isolated_test_mode_can_start_only_the_knowledge_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    monkeypatch.delenv("YIYU_START_DNA_WORKER_ONLY_FOR_TESTS", raising=False)
    monkeypatch.delenv(
        "YIYU_START_VECTOR_PROJECTION_WORKER_ONLY_FOR_TESTS",
        raising=False,
    )
    monkeypatch.delenv(
        "YIYU_START_ANALYSIS_WORKER_ONLY_FOR_TESTS",
        raising=False,
    )
    monkeypatch.setenv(
        "YIYU_START_KNOWLEDGE_WORKER_ONLY_FOR_TESTS",
        "1",
    )
    app = app_main.create_app(tmp_path / "knowledge-only")
    state = app.state.app_state
    with TestClient(app):
        assert state.background_work_registry.alive_thread_names() == [
            "knowledge-worker-test-only"
        ]
        assert state.job_thread is not None
        assert state.job_thread.is_alive()
    assert state.background_work_registry.alive_thread_names() == []
    state.db.conn.close()


def test_isolated_test_mode_can_start_only_the_analysis_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    monkeypatch.delenv("YIYU_START_DNA_WORKER_ONLY_FOR_TESTS", raising=False)
    monkeypatch.delenv(
        "YIYU_START_VECTOR_PROJECTION_WORKER_ONLY_FOR_TESTS",
        raising=False,
    )
    monkeypatch.setenv(
        "YIYU_START_ANALYSIS_WORKER_ONLY_FOR_TESTS",
        "1",
    )
    app = app_main.create_app(tmp_path / "analysis-only")
    state = app.state.app_state
    with TestClient(app):
        assert state.background_work_registry.alive_thread_names() == [
            "analysis-job-worker-test-only"
        ]
    assert state.background_work_registry.alive_thread_names() == []
    state.db.conn.close()


def test_two_apps_stop_only_their_own_workers_before_database_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Same-process A/B apps must not share a worker or an old Database handle."""

    monkeypatch.delenv("YIYU_DISABLE_STARTUP_WORKERS", raising=False)
    app_a = app_main.create_app(tmp_path / "app-a")
    app_b = app_main.create_app(tmp_path / "app-b")
    state_a = app_a.state.app_state
    state_b = app_b.state.app_state
    client_a = TestClient(app_a)
    client_b = TestClient(app_b)
    client_a.__enter__()
    client_b.__enter__()
    client_b_closed = False
    required_registry_workers = {
        "bg-reap-chat-runs",
        "bg-exp-wall-sync",
        "internet_pdf_ocr_worker",
        "team-sync-worker",
    }
    try:
        assert required_registry_workers <= set(
            state_a.background_work_registry.alive_thread_names()
        )
        assert required_registry_workers <= set(
            state_b.background_work_registry.alive_thread_names()
        )

        client_b.__exit__(None, None, None)
        client_b_closed = True
        assert state_b.background_work_registry.alive_thread_names() == []
        for thread in (
            state_b.job_thread,
            state_b.analysis_job_thread,
            state_b.deep_read_thread,
        ):
            assert thread is None or not thread.is_alive()

        # B can now be closed without affecting A, whose own workers and DB remain live.
        state_b.db.conn.close()
        assert state_a.db.fetchone("SELECT 1") is not None
        assert required_registry_workers <= set(
            state_a.background_work_registry.alive_thread_names()
        )
        time.sleep(0.1)
        assert "Cannot operate on a closed database" not in caplog.text
    finally:
        if not client_b_closed:
            client_b.__exit__(None, None, None)
        client_a.__exit__(None, None, None)
        assert state_a.background_work_registry.alive_thread_names() == []
        for thread in (
            state_a.job_thread,
            state_a.analysis_job_thread,
            state_a.deep_read_thread,
        ):
            assert thread is None or not thread.is_alive()
        state_a.db.conn.close()


class _ImmediateFirstWaitEvent:
    """Let a periodic worker run one iteration, then behave like Event."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._first_wait = True

    def is_set(self) -> bool:
        return self._event.is_set()

    def set(self) -> None:
        self._event.set()

    def wait(self, timeout: float | None = None) -> bool:
        with self._lock:
            if self._first_wait:
                self._first_wait = False
                return False
        return self._event.wait(timeout=timeout)


def test_shutdown_waits_for_reaper_already_inside_database_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Closing the app must join a reaper that crossed its stop-check boundary."""

    monkeypatch.delenv("YIYU_DISABLE_STARTUP_WORKERS", raising=False)
    app = app_main.create_app(tmp_path / "reaper-barrier")
    state = app.state.app_state
    registry = state.background_work_registry
    reaper_stop = _ImmediateFirstWaitEvent()
    original_start_thread = registry.start_thread

    def start_thread_with_reaper_barrier(
        name: str,
        target: Any,
        **kwargs: Any,
    ) -> threading.Thread:
        if name == "bg-reap-chat-runs":
            kwargs["stop_event"] = reaper_stop
        return original_start_thread(name, target, **kwargs)

    monkeypatch.setattr(registry, "start_thread", start_thread_with_reaper_barrier)
    original_fetchall = state.db.fetchall
    query_entered = threading.Event()
    allow_query = threading.Event()

    def fetchall_with_reaper_barrier(
        query: str,
        params: tuple[Any, ...] = (),
    ) -> Any:
        if (
            threading.current_thread().name == "bg-reap-chat-runs"
            and "FROM chat_messages" in query
            and "status = 'loading'" in query
        ):
            query_entered.set()
            assert allow_query.wait(timeout=3.0)
        return original_fetchall(query, params)

    monkeypatch.setattr(state.db, "fetchall", fetchall_with_reaper_barrier)
    client = TestClient(app)
    client.__enter__()
    assert query_entered.wait(timeout=2.0)

    shutdown_done = threading.Event()
    shutdown_errors: list[BaseException] = []

    def close_client() -> None:
        try:
            client.__exit__(None, None, None)
        except BaseException as exc:
            shutdown_errors.append(exc)
        finally:
            shutdown_done.set()

    shutdown_thread = threading.Thread(target=close_client, name="reaper-close-gate")
    shutdown_thread.start()
    time.sleep(0.05)
    assert not shutdown_done.is_set(), "shutdown escaped while reaper owned a DB query"

    allow_query.set()
    shutdown_thread.join(timeout=3.0)
    assert shutdown_done.is_set()
    assert shutdown_errors == []
    assert registry.alive_thread_names() == []

    state.db.conn.close()
    time.sleep(0.05)
    assert "Cannot operate on a closed database" not in caplog.text


def test_registry_timeout_still_drains_registered_executors() -> None:
    """A failed thread join may block DB close, but must not strand executors too."""

    registry = BackgroundWorkRegistry()
    release = threading.Event()
    registry.start_thread("non-cooperative", lambda _stop: release.wait(timeout=5.0))
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="timeout-gate")
    registry.register_executor("timeout-executor", executor)

    with pytest.raises(RuntimeError, match="non-cooperative"):
        registry.stop_and_join(join_timeout_seconds=0.02)

    assert registry.snapshot()["timeout-executor"]["status"] == "stopped"
    with pytest.raises(RuntimeError):
        executor.submit(lambda: None)

    release.set()
    for thread in threading.enumerate():
        if thread.name == "non-cooperative":
            thread.join(timeout=1.0)


class _BlockingShutdownExecutor:
    """Expose the replace-vs-shutdown window without timing-based sleeps."""

    def __init__(self) -> None:
        self.first_shutdown_entered = threading.Event()
        self.allow_first_shutdown_to_finish = threading.Event()
        self._lock = threading.Lock()
        self.shutdown_calls = 0

    def shutdown(self, *, wait: bool, cancel_futures: bool) -> None:
        assert wait is True
        assert cancel_futures is True
        with self._lock:
            self.shutdown_calls += 1
            call_number = self.shutdown_calls
        if call_number == 1:
            self.first_shutdown_entered.set()
            assert self.allow_first_shutdown_to_finish.wait(timeout=3.0)


def test_replace_executor_cannot_escape_concurrent_registry_shutdown() -> None:
    """A replacement created before shutdown must not register after its snapshot."""

    registry = BackgroundWorkRegistry()
    old_executor = _BlockingShutdownExecutor()
    replacement = ThreadPoolExecutor(max_workers=1, thread_name_prefix="escape-gate")
    replace_errors: list[BaseException] = []
    registry.register_executor("replace-race", old_executor)  # type: ignore[arg-type]

    def replace() -> None:
        try:
            registry.replace_executor("replace-race", replacement)
        except BaseException as exc:  # capture the required shutdown rejection
            replace_errors.append(exc)

    replace_thread = threading.Thread(target=replace, name="replace-race-gate")
    replace_thread.start()
    assert old_executor.first_shutdown_entered.wait(timeout=1.0)

    # stop_and_join snapshots the old pool while replace_executor is deliberately
    # paused after its first _shutting_down check.
    registry.stop_and_join(join_timeout_seconds=1.0)
    old_executor.allow_first_shutdown_to_finish.set()
    replace_thread.join(timeout=1.0)

    try:
        assert not replace_thread.is_alive()
        assert len(replace_errors) == 1
        assert isinstance(replace_errors[0], RuntimeError)
        assert "shutting down" in str(replace_errors[0])
        # Rejection alone is insufficient: this exact caller creates the new
        # pool before replace_executor, so the registry must also close it.
        with pytest.raises(RuntimeError):
            replacement.submit(lambda: None)
        assert registry.snapshot()["replace-race"]["status"] == "stopped"
    finally:
        replacement.shutdown(wait=True, cancel_futures=True)


class _SqliteDb:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.fail_next_synced_writeback = False

    def executescript(self, sql: str) -> None:
        self.conn.executescript(sql)

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        if self.fail_next_synced_writeback and "SET status = 'synced'" in query:
            self.fail_next_synced_writeback = False
            raise RuntimeError("simulated crash after cloud receipt")
        self.conn.execute(query, params)

    def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(query, params).fetchall())

    def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self.conn.execute(query, params).fetchone()


def _seed_one_team_sync_item(db: _SqliteDb) -> None:
    db.executescript(
        """
        CREATE TABLE source_registry (
            source_id TEXT PRIMARY KEY, source_type TEXT NOT NULL,
            source_channel TEXT NOT NULL, source_owner TEXT, client_id TEXT,
            user_id TEXT, org_id TEXT, sandbox_id TEXT NOT NULL DEFAULT '',
            cloud_instance_id TEXT NOT NULL DEFAULT '', source_time TEXT,
            capture_time TEXT NOT NULL, visibility_scope TEXT NOT NULL,
            content_hash TEXT NOT NULL, version_id TEXT, source_role TEXT,
            initial_confidence REAL, raw_reference TEXT, status TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE v2_documents (
            id TEXT PRIMARY KEY, document_id TEXT, file_name TEXT, kind TEXT,
            content_hash TEXT, preview_text TEXT, markdown_content TEXT,
            section_count INTEGER, chunk_count INTEGER, parse_status TEXT,
            organization_id TEXT, owner_user_id TEXT, department_id TEXT,
            department_ids_json TEXT, visibility_scope TEXT, content_domain TEXT,
            lifecycle_status TEXT, imported_at TEXT, updated_at TEXT
        );
        """
    )
    now = "2026-07-19T00:00:00+00:00"
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, source_owner, client_id,
            user_id, org_id, sandbox_id, cloud_instance_id, source_time,
            capture_time, visibility_scope, content_hash, version_id,
            source_role, initial_confidence, raw_reference, status,
            created_at, updated_at
        ) VALUES(
            'source-a', 'manual', 'upload', 'owner', 'client-a', 'user-a',
            'org-a', 'sandbox-a', 'cloud-a', ?, ?, 'org', 'hash-a', 'v1',
            'member', 1.0, NULL, 'active', ?, ?
        )
        """,
        (now, now, now, now),
    )
    team_sync_executor.ensure_team_sync_schema(db)
    db.execute(
        """
        INSERT INTO team_sync_state(
            source_id, client_id, organization_id, sandbox_id, cloud_instance_id,
            content_hash, status, attempts, last_error, created_at, updated_at
        ) VALUES(
            'source-a', 'client-a', 'org-a', 'sandbox-a', 'cloud-a',
            'hash-a', 'pending', 0, '', ?, ?
        )
        """,
        (now, now),
    )


def test_team_sync_cloud_accept_then_local_crash_converges_via_duplicate_receipt() -> None:
    """Cloud acceptance without local writeback must remain reconcilable on restart."""

    db = _SqliteDb()
    _seed_one_team_sync_item(db)
    responses = iter(
        [
            {
                "accepted": [{"sourceId": "source-a", "teamDocId": "team-a"}],
                "duplicates": [],
                "rejected": [],
            },
            {
                "accepted": [],
                "duplicates": [{"sourceId": "source-a", "teamDocId": "team-a"}],
                "rejected": [],
            },
        ]
    )

    def fake_cloud(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return next(responses)

    db.fail_next_synced_writeback = True
    with pytest.raises(RuntimeError, match="after cloud receipt"):
        team_sync_executor.run_team_sync_once(
            db,
            fake_cloud,
            organization_id="org-a",
            sandbox_id="sandbox-a",
            cloud_instance_id="cloud-a",
        )

    interrupted = db.fetchone(
        "SELECT status, attempts FROM team_sync_state WHERE source_id='source-a'"
    )
    assert interrupted is not None
    assert dict(interrupted) == {"status": "pending", "attempts": 0}

    result = team_sync_executor.run_team_sync_once(
        db,
        fake_cloud,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        cloud_instance_id="cloud-a",
    )
    reconciled = db.fetchone(
        """SELECT status, cloud_team_doc_id, last_error
             FROM team_sync_state WHERE source_id='source-a'"""
    )
    assert result["duplicates"] == 1
    assert reconciled is not None
    assert dict(reconciled) == {
        "status": "synced",
        "cloud_team_doc_id": "team-a",
        "last_error": "cloud_dedup_reused",
    }


def test_app_shutdown_waits_for_running_executor_and_cancels_pending_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown may return only after running DB work ends and queued work is canceled."""

    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    app = app_main.create_app(tmp_path / "executor-shutdown")
    state = app.state.app_state
    client = TestClient(app)
    client.__enter__()
    running = threading.Event()
    release = threading.Event()
    pending_ran = threading.Event()
    shutdown_done = threading.Event()

    def running_job() -> None:
        running.set()
        assert release.wait(timeout=5.0)
        assert state.db.fetchone("SELECT 1") is not None

    assert state.template_fill_executor is not None
    first = state.template_fill_executor.submit(running_job)
    second = state.template_fill_executor.submit(pending_ran.set)
    assert running.wait(timeout=1.0)

    def close_client() -> None:
        client.__exit__(None, None, None)
        shutdown_done.set()

    shutdown_thread = threading.Thread(target=close_client, name="lifecycle-gate-close")
    shutdown_thread.start()
    time.sleep(0.05)
    assert not shutdown_done.is_set()

    release.set()
    shutdown_thread.join(timeout=3.0)
    assert shutdown_done.is_set()
    assert first.done()
    assert second.cancelled()
    assert not pending_ran.is_set()
    assert state.background_work_registry.alive_thread_names() == []
    executor_states = {
        name: value["status"]
        for name, value in state.background_work_registry.snapshot().items()
        if value["kind"] == "executor"
    }
    assert executor_states
    assert set(executor_states.values()) == {"stopped"}

    state.db.conn.close()
