from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import main as app_main
from app.db import Database
from app.services import data_center_broadcast as broadcast
from app.services import data_center_broadcast_jobs as jobs
from app.services.sandbox_registry import set_sandbox_setting


def _seed_scope(db: Database) -> jobs.BroadcastScope:
    now = "2026-07-20T00:00:00+00:00"
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, identity_state, created_at, updated_at
        ) VALUES ('sandbox-restart', 'organization', 'Restart', 'active',
                  'org-restart', 'verified', ?, ?)
        """,
        (now, now),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES ('client-restart', 'sandbox-restart', 'Restart', '', '', '', '', '', ?, ?)
        """,
        (now, now),
    )
    return jobs.resolve_scope(
        db,
        client_id="client-restart",
        source_scope="startup-recovery",
        organization_id="org-restart",
        sandbox_id="sandbox-restart",
        project_id="project-restart",
        input_version="input-v1",
    )


def _seed_additional_scope(db: Database) -> jobs.BroadcastScope:
    now = "2026-07-20T00:00:00+00:00"
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, identity_state, created_at, updated_at
        ) VALUES ('sandbox-other', 'organization', 'Other', 'active',
                  'org-other', 'verified', ?, ?)
        """,
        (now, now),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES ('client-other', 'sandbox-other', 'Other', '', '', '', '', '', ?, ?)
        """,
        (now, now),
    )
    return jobs.resolve_scope(
        db,
        client_id="client-other",
        source_scope="startup-recovery-other",
        organization_id="org-other",
        sandbox_id="sandbox-other",
        project_id="project-other",
        input_version="input-v1",
    )


def _authorize_scope_as_active(db: Database, scope: jobs.BroadcastScope) -> None:
    now = "2026-07-20T00:00:00+00:00"
    db.execute(
        """
        UPDATE sandboxes
           SET cloud_api_url='http://127.0.0.1:47831',
               cloud_instance_id='cloud-restart',
               organization_name='Restart',
               identity_state='verified',
               identity_verified_at=?,
               updated_at=?
         WHERE id=?
        """,
        (now, now, scope.sandbox_id),
    )
    db.set_setting("active_sandbox_id", scope.sandbox_id)
    set_sandbox_setting(
        db,
        scope.sandbox_id,
        "cloud_api_url",
        "http://127.0.0.1:47831",
    )
    set_sandbox_setting(db, scope.sandbox_id, "cloud_access_token", "test-token")
    set_sandbox_setting(
        db,
        scope.sandbox_id,
        "cloud_session_user",
        json.dumps(
            {
                "id": "user-restart",
                "organizationId": scope.organization_id,
                "organizationName": "Restart",
                "email": "restart@example.test",
                "fullName": "Restart User",
            },
            ensure_ascii=False,
        ),
    )


def _register(db: Database, scope: jobs.BroadcastScope, branch: str) -> str:
    root, key = jobs.operation_identity(
        scope,
        job_id=f"dcb_restart_{branch}_{scope.client_id}",
        idempotency_key=f"restart-{branch}-{scope.client_id}",
    )
    job_id = jobs.branch_job_id(root, branch)
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=job_id,
            root_job_id=root,
            idempotency_key=key,
            branch=branch,
            scope=scope,
            checkpoint={"phase": "registered"},
        ),
        mode="IMMEDIATE",
    )
    return job_id


def _set_status(
    db: Database,
    job_id: str,
    status: str,
    *,
    updated_at: datetime | None = None,
    lease_owner: str = "",
    lease_expires_at: datetime | None = None,
) -> None:
    row = db.fetchone("SELECT payload_json FROM knowledge_jobs WHERE id=?", (job_id,))
    assert row is not None
    payload = json.loads(str(row["payload_json"] or "{}"))
    payload["transport"]["leaseOwner"] = lease_owner
    payload["transport"]["leaseExpiresAt"] = (
        lease_expires_at.isoformat() if lease_expires_at is not None else ""
    )
    db.execute(
        "UPDATE knowledge_jobs SET status=?, payload_json=?, updated_at=? WHERE id=?",
        (
            status,
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            (updated_at or datetime.now(timezone.utc)).isoformat(),
            job_id,
        ),
    )


def test_scan_only_returns_pending_due_failed_and_expired_dead_lease(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "startup-scan.db")
    scope = _seed_scope(db)
    now = datetime.now(timezone.utc)
    ids = {branch: _register(db, scope, branch) for branch in jobs.ALLOWED_BRANCHES}
    _set_status(db, ids["portrait"], "pending")
    _set_status(
        db,
        ids["verify"],
        "failed",
        updated_at=now - timedelta(minutes=10),
    )
    _set_status(
        db,
        ids["thoughts"],
        "running",
        lease_owner="pid:99999999:dead",
        lease_expires_at=now - timedelta(minutes=1),
    )
    _set_status(db, ids["narrative"], "completed")

    candidates = jobs.list_recoverable_jobs(
        db,
        now=now,
        failed_retry_after_seconds=30.0,
    )

    assert {item.job_id for item in candidates} == {
        ids["portrait"],
        ids["verify"],
        ids["thoughts"],
    }
    assert all(item.branch != "narrative" for item in candidates)
    db.conn.close()


def test_scan_excludes_not_due_failed_live_lease_and_canceled(tmp_path: Path) -> None:
    db = Database(tmp_path / "startup-exclusions.db")
    scope = _seed_scope(db)
    now = datetime.now(timezone.utc)
    ids = {branch: _register(db, scope, branch) for branch in jobs.ALLOWED_BRANCHES}
    _set_status(db, ids["portrait"], "failed", updated_at=now)
    _set_status(
        db,
        ids["verify"],
        "running",
        lease_owner="logical:still-owned",
        lease_expires_at=now + timedelta(minutes=5),
    )
    _set_status(db, ids["thoughts"], "canceled")
    _set_status(db, ids["narrative"], "completed")

    assert jobs.list_recoverable_jobs(
        db,
        now=now,
        failed_retry_after_seconds=30.0,
    ) == []
    db.conn.close()


def test_scan_filters_recovery_to_exact_authorized_workspace(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "startup-workspace-filter.db")
    active_scope = _seed_scope(db)
    other_scope = _seed_additional_scope(db)
    active_id = _register(db, active_scope, "portrait")
    other_id = _register(db, other_scope, "portrait")

    active = jobs.list_recoverable_jobs(
        db,
        authorized_sandbox_id=active_scope.sandbox_id,
        authorized_organization_id=active_scope.organization_id,
    )
    other = jobs.list_recoverable_jobs(
        db,
        authorized_sandbox_id=other_scope.sandbox_id,
        authorized_organization_id=other_scope.organization_id,
    )

    assert [item.job_id for item in active] == [active_id]
    assert [item.job_id for item in other] == [other_id]
    assert jobs.list_recoverable_jobs(
        db,
        authorized_sandbox_id=active_scope.sandbox_id,
        authorized_organization_id=other_scope.organization_id,
    ) == []
    db.conn.close()


def test_startup_recovery_waits_for_the_attested_backend_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatcher = broadcast.DataCenterBroadcastDispatcher(
        broadcast.BackgroundWorkRegistry(),
        backend_base_url="http://127.0.0.1:47831",
    )
    attempts: list[str] = []

    class _Response:
        status = 200

        def __init__(self, attestation: str) -> None:
            self.headers = {
                broadcast._INSTANCE_ATTESTATION_HEADER: attestation,
            }

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    def urlopen(request, *, timeout):
        attempts.append(request.full_url)
        if len(attempts) == 1:
            raise broadcast.urllib.error.URLError("not listening yet")
        challenge = next(
            value
            for key, value in request.header_items()
            if key.lower() == broadcast._INSTANCE_CHALLENGE_HEADER.lower()
        )
        return _Response(
            broadcast._attest_instance_challenge(
                dispatcher.instance_attestation_secret,
                challenge,
            )
        )

    monkeypatch.setattr(broadcast.urllib.request, "urlopen", urlopen)

    try:
        assert broadcast.wait_for_backend_instance_ready(
            dispatcher,
            threading.Event(),
            timeout_seconds=1.0,
            poll_interval_seconds=0.001,
        )
        assert attempts == [
            "http://127.0.0.1:47831/api/v1/system/health",
            "http://127.0.0.1:47831/api/v1/system/health",
        ]
    finally:
        dispatcher._registry.stop_and_join(join_timeout_seconds=1.0)


def test_strict_decoder_rejects_branch_identity_and_scope_drift(tmp_path: Path) -> None:
    db = Database(tmp_path / "strict-envelope.db")
    scope = _seed_scope(db)
    job_id = _register(db, scope, "portrait")
    row = db.fetchone(
        "SELECT client_id, sandbox_id, job_type, status, payload_json, updated_at "
        "FROM knowledge_jobs WHERE id=?",
        (job_id,),
    )
    assert row is not None
    payload = json.loads(str(row["payload_json"] or "{}"))
    payload["branch"] = "narrative"

    with pytest.raises(jobs.InvalidBroadcastJob, match="branch"):
        jobs.decode_job_envelope(
            job_id=job_id,
            row_client_id=str(row["client_id"] or ""),
            row_sandbox_id=str(row["sandbox_id"] or ""),
            row_job_type=str(row["job_type"] or ""),
            row_status=str(row["status"] or ""),
            payload_json=json.dumps(payload),
            row_updated_at=str(row["updated_at"] or ""),
        )
    db.conn.close()


class _ImmediateDispatcher:
    lease_owner = "pid:99999999:startup-recovery"
    backend_base_url = "http://127.0.0.1:47831"

    def __init__(self) -> None:
        self.submitted: list[str] = []

    def submit_batch(self, submissions: list[tuple[str, str, Any, tuple[Any, ...]]]) -> None:
        for branch, _client_id, target, args in submissions:
            self.submitted.append(branch)
            target(*args)


def test_recovery_reconstructs_portrait_and_receipts_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "recover-once.db")
    scope = _seed_scope(db)
    job_id = _register(db, scope, "portrait")
    effects: list[str] = []
    monkeypatch.setattr(
        broadcast,
        "_execute_persisted_portrait",
        lambda *_args: effects.append("portrait"),
    )
    dispatcher = _ImmediateDispatcher()

    report = broadcast.recover_persisted_broadcast_jobs(
        db,
        object(),
        dispatcher=dispatcher,
        failed_retry_after_seconds=0.0,
    )
    second_report = broadcast.recover_persisted_broadcast_jobs(
        db,
        object(),
        dispatcher=dispatcher,
        failed_retry_after_seconds=0.0,
    )

    assert report == {"scheduled": [job_id], "blocked": [], "invalid": []}
    assert second_report == {"scheduled": [], "blocked": [], "invalid": []}
    assert effects == ["portrait"]
    row = db.fetchone("SELECT status FROM knowledge_jobs WHERE id=?", (job_id,))
    assert row is not None and row["status"] == "completed"
    db.conn.close()


def test_recovery_leaves_inactive_workspace_jobs_untouched(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "recover-active-workspace-only.db")
    active_scope = _seed_scope(db)
    other_scope = _seed_additional_scope(db)
    active_id = _register(db, active_scope, "portrait")
    other_id = _register(db, other_scope, "portrait")
    effects: list[str] = []
    monkeypatch.setattr(
        broadcast,
        "_execute_persisted_portrait",
        lambda _db, _ai, scope, _claim: effects.append(scope.client_id),
    )
    dispatcher = _ImmediateDispatcher()

    report = broadcast.recover_persisted_broadcast_jobs(
        db,
        object(),
        dispatcher=dispatcher,
        failed_retry_after_seconds=0.0,
        authorized_sandbox_id=active_scope.sandbox_id,
        authorized_organization_id=active_scope.organization_id,
    )

    assert report == {"scheduled": [active_id], "blocked": [], "invalid": []}
    assert effects == [active_scope.client_id]
    active_row = db.fetchone(
        "SELECT status FROM knowledge_jobs WHERE id=?",
        (active_id,),
    )
    other_row = db.fetchone(
        "SELECT status FROM knowledge_jobs WHERE id=?",
        (other_id,),
    )
    assert active_row is not None and active_row["status"] == "completed"
    assert other_row is not None and other_row["status"] == "pending"
    db.conn.close()


def test_recovery_schedules_durable_narrative_once_and_blocks_unsafe_branches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "blocked-http-replay.db")
    scope = _seed_scope(db)
    narrative_id = _register(db, scope, "narrative")
    thoughts_id = _register(db, scope, "thoughts")
    verify_id = _register(db, scope, "verify")
    dispatcher = _ImmediateDispatcher()
    narrative_calls: list[tuple[str, str, str, str, str, int]] = []

    def narrative(
        client_id: str,
        source_scope: str,
        backend_base_url: str,
        operation_id: str,
        job_id: str,
        lease_owner: str,
        fencing_token: int,
    ) -> None:
        narrative_calls.append(
            (
                client_id,
                source_scope,
                backend_base_url,
                operation_id,
                lease_owner,
                fencing_token,
            )
        )
        assert operation_id == job_id

    monkeypatch.setattr(broadcast, "_bg_regen_narrative", narrative)

    report = broadcast.recover_persisted_broadcast_jobs(
        db,
        object(),
        dispatcher=dispatcher,
        failed_retry_after_seconds=0.0,
    )
    second_report = broadcast.recover_persisted_broadcast_jobs(
        db,
        object(),
        dispatcher=dispatcher,
        failed_retry_after_seconds=0.0,
    )

    assert report["scheduled"] == [narrative_id]
    assert set(report["blocked"]) == {thoughts_id, verify_id}
    assert second_report == {
        "scheduled": [],
        "blocked": [thoughts_id, verify_id],
        "invalid": [],
    }
    assert dispatcher.submitted == ["narrative"]
    assert narrative_calls == [
        (
            "client-restart",
            "startup-recovery",
            dispatcher.backend_base_url,
            narrative_id,
            dispatcher.lease_owner,
            1,
        )
    ]
    db.conn.close()


def test_recovery_holds_narrative_when_no_app_owned_backend_url(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "narrative-no-backend-url.db")
    scope = _seed_scope(db)
    narrative_id = _register(db, scope, "narrative")
    dispatcher = _ImmediateDispatcher()
    dispatcher.backend_base_url = None

    report = broadcast.recover_persisted_broadcast_jobs(
        db,
        object(),
        dispatcher=dispatcher,
        failed_retry_after_seconds=0.0,
    )

    assert report == {
        "scheduled": [],
        "blocked": [narrative_id],
        "invalid": [],
    }
    assert dispatcher.submitted == []
    row = db.fetchone("SELECT status FROM knowledge_jobs WHERE id=?", (narrative_id,))
    assert row is not None and row["status"] == "pending"
    db.conn.close()


def test_recovery_reports_invalid_envelope_without_submitting(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "invalid-envelope.db")
    scope = _seed_scope(db)
    job_id = _register(db, scope, "portrait")
    row = db.fetchone("SELECT payload_json FROM knowledge_jobs WHERE id=?", (job_id,))
    assert row is not None
    payload = json.loads(str(row["payload_json"] or "{}"))
    payload["scope"]["client_id"] = "client-other"
    db.execute(
        "UPDATE knowledge_jobs SET payload_json=? WHERE id=?",
        (json.dumps(payload, ensure_ascii=False, sort_keys=True), job_id),
    )
    dispatcher = _ImmediateDispatcher()

    report = broadcast.recover_persisted_broadcast_jobs(
        db,
        object(),
        dispatcher=dispatcher,
        failed_retry_after_seconds=0.0,
    )

    assert report == {"scheduled": [], "blocked": [], "invalid": [job_id]}
    assert dispatcher.submitted == []
    db.conn.close()


def test_semantic_portrait_and_self_verify_failures_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Db:
        def scalar(self, *_args: Any) -> int:
            return 10

    from app.services import data_center_self_verify
    from app.services import project_portrait_builder

    monkeypatch.setattr(project_portrait_builder, "backfill_task_glossary_links", lambda *_: None)
    monkeypatch.setattr(
        project_portrait_builder,
        "build_portrait",
        lambda *_: {"status": "llm_failed", "error": "provider unavailable"},
    )
    with pytest.raises(RuntimeError, match="llm_failed"):
        broadcast._bg_portrait_build(_Db(), object(), "client-restart", "startup")

    monkeypatch.setattr(
        data_center_self_verify,
        "run_self_verify",
        lambda *_: {"canonicalize": {"error": "write failed"}},
    )
    with pytest.raises(RuntimeError, match="canonicalize"):
        broadcast._bg_self_verify(object(), object(), "client-restart")


def test_real_app_restart_recovers_a_persisted_portrait_job(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The real FastAPI startup hook, not a direct helper call, must resume work."""

    data_dir = tmp_path / "restart-runtime"
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    first_app = app_main.create_app(data_dir)
    first_state = first_app.state.app_state
    scope = _seed_scope(first_state.db)
    _authorize_scope_as_active(first_state.db, scope)
    job_id = _register(first_state.db, scope, "portrait")
    first_state.background_work_registry.stop_and_join(join_timeout_seconds=1.0)
    first_state.db.conn.close()

    effect_applied = threading.Event()
    monkeypatch.setattr(
        broadcast,
        "_execute_persisted_portrait",
        lambda *_args: effect_applied.set(),
    )
    monkeypatch.delenv("YIYU_DISABLE_STARTUP_WORKERS", raising=False)
    restarted_app = app_main.create_app(data_dir)
    restarted_state = restarted_app.state.app_state
    try:
        with TestClient(restarted_app):
            assert effect_applied.wait(timeout=5.0)
            deadline = time.monotonic() + 5.0
            status = ""
            while time.monotonic() < deadline:
                row = restarted_state.db.fetchone(
                    "SELECT status FROM knowledge_jobs WHERE id=?",
                    (job_id,),
                )
                status = str(row["status"] or "") if row else ""
                if status == "completed":
                    break
                time.sleep(0.02)
            assert status == "completed"
    finally:
        restarted_state.background_work_registry.stop_and_join(
            join_timeout_seconds=2.0,
        )
        restarted_state.db.conn.close()


def test_real_app_restart_defers_active_workspace_recovery_in_read_only_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "restart-read-only-runtime"
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    first_app = app_main.create_app(data_dir)
    first_state = first_app.state.app_state
    scope = _seed_scope(first_state.db)
    _authorize_scope_as_active(first_state.db, scope)
    job_id = _register(first_state.db, scope, "portrait")
    first_state.background_work_registry.stop_and_join(join_timeout_seconds=1.0)
    first_state.db.conn.close()

    effect_applied = threading.Event()
    monkeypatch.setattr(
        broadcast,
        "_execute_persisted_portrait",
        lambda *_args: effect_applied.set(),
    )
    monkeypatch.delenv("YIYU_DISABLE_STARTUP_WORKERS", raising=False)
    monkeypatch.setenv("YIYU_READ_ONLY_CLOUD_SESSION", "1")
    restarted_app = app_main.create_app(data_dir)
    restarted_state = restarted_app.state.app_state
    try:
        with TestClient(restarted_app):
            time.sleep(0.2)
            row = restarted_state.db.fetchone(
                "SELECT status FROM knowledge_jobs WHERE id=?",
                (job_id,),
            )
            assert row is not None and row["status"] == "pending"
            assert not effect_applied.is_set()
    finally:
        restarted_state.background_work_registry.stop_and_join(
            join_timeout_seconds=2.0,
        )
        restarted_state.db.conn.close()
