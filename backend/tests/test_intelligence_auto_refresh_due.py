from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("YIYU_WORKBENCH_DATA_DIR", tempfile.mkdtemp(prefix="yiyu-auto-due-tests-"))

import app.main as app_main
from app.main import create_app
from app.services.sandbox_registry import get_active_sandbox_id, set_active_sandbox_setting


class _EmptyGeneration:
    intents: list[object] = []


class _EmptyRefresh:
    def as_payload(self) -> dict[str, object]:
        return {
            "fetchJobCount": 0,
            "candidateCount": 0,
            "promotedCount": 0,
            "effectiveLeadCount": 0,
            "successQueryCount": 0,
            "noResultQueryCount": 0,
            "rejectionCounts": {},
        }


def _dispatch_receipt(db, *, client_id: str, run_id: str, cycle_hours: int = 1) -> dict[str, str]:
    sandbox_id = get_active_sandbox_id(db)
    sandbox_row = db.fetchone("SELECT COALESCE(organization_id, '') AS organization_id FROM sandboxes WHERE id=?", (sandbox_id,))
    organization_id = str(sandbox_row["organization_id"] or "") if sandbox_row else ""
    window_number = int(datetime.now(timezone.utc).timestamp()) // (cycle_hours * 60 * 60)
    receipt = {
        "contractId": "INTEL-AUTO-001",
        "sandboxId": sandbox_id,
        "organizationId": organization_id,
        "clientId": client_id,
        "contentKind": "timely_intelligence",
        "requestGeneration": f"intel-auto-due:{window_number}",
        "runId": run_id,
        "attemptId": f"iattempt_test_{run_id}",
        "leaseNonce": f"lease_test_{run_id}",
        "fencingToken": "1",
    }
    canonical = json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    receipt["scopeReceiptSha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return receipt


def test_auto_refresh_due_queues_only_expired_content_kind(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "data")
    monkeypatch.setattr(app_main, "generate_intelligence_search_intents", lambda *_args, **_kwargs: _EmptyGeneration())
    monkeypatch.setattr(app_main, "run_intelligence_candidate_refresh", lambda *_args, **_kwargs: _EmptyRefresh())
    with TestClient(app) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT OR REPLACE INTO clients(id, name, alias, domain, type, intro, stage, color, created_at, updated_at)
            VALUES('client_due', '到期客户', '到期客户', '儿童心理健康', 'foundation', '关注儿童服务', 'active', '#5B7BFE',
                   '2026-05-18T08:00:00', '2026-05-18T08:00:00')
            """
        )
        set_active_sandbox_setting(db, "intelligence_timely_intelligence_cycle_hours", "1")
        db.execute(
            """
            INSERT INTO intelligence_refresh_runs(
                id, scope_type, scope_id, client_id, content_kind, trigger_source,
                status, stage, message, created_at, updated_at, started_at, finished_at
            )
            VALUES
              ('old_timely_run', 'client', 'client_due', 'client_due', 'timely_intelligence', 'manual',
               'completed', 'completed', 'old', '2020-01-01T00:00:00', '2020-01-01T00:00:00',
               '2020-01-01T00:00:00', '2020-01-01T00:00:00')
            """
        )

        response = client.post(
            "/api/v1/intelligence/auto-refresh-due",
            json={"contentKinds": ["timely_intelligence"], "scopeType": "client", "scopeId": "client_due"},
        )

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["queuedCount"] == 1
        queued = [item for item in payload["results"] if item["queued"]]
        assert queued[0]["contentKind"] == "timely_intelligence"
        assert queued[0]["receiptStatus"] == "running"
        assert queued[0]["reusedReceipt"] is False
        assert queued[0]["scopeReceiptHash"]
        assert queued[0]["requestGeneration"] == payload["requestGeneration"]
        assert payload["workspaceSandboxId"]
        assert queued[0]["queuedJobId"].startswith("irun_due_")
        row = db.fetchone(
            """
            SELECT trigger_source
            FROM intelligence_refresh_runs
            WHERE client_id='client_due' AND content_kind='timely_intelligence'
            ORDER BY created_at DESC
            LIMIT 1
            """
        )
        assert row["trigger_source"] == "auto_due"


def test_auto_refresh_due_skips_active_run(tmp_path: Path) -> None:
    app = create_app(tmp_path / "data")
    with TestClient(app) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT OR REPLACE INTO clients(id, name, alias, domain, type, intro, stage, color, created_at, updated_at)
            VALUES('client_active', '运行中客户', '运行中客户', '儿童心理健康', 'foundation', '关注儿童服务', 'active', '#5B7BFE',
                   '2026-05-18T08:00:00', '2026-05-18T08:00:00')
            """
        )
        db.execute(
            """
            INSERT INTO intelligence_refresh_runs(
                id, scope_type, scope_id, client_id, content_kind, trigger_source,
                status, stage, message, created_at, updated_at
            )
            VALUES('active_timely_run', 'client', 'client_active', 'client_active', 'timely_intelligence',
                   'manual', 'running', 'researching_sources', 'running', '2026-05-18T08:00:00', '2026-05-18T08:05:00')
            """
        )

        response = client.post(
            "/api/v1/intelligence/auto-refresh-due",
            json={"contentKinds": ["timely_intelligence"], "scopeType": "client", "scopeId": "client_active"},
        )

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["queuedCount"] == 0
        assert payload["results"][0]["skippedReason"] == "已有排队或运行中的刷新任务"


def test_auto_refresh_due_reuses_existing_auto_due_receipt_without_dispatching_duplicate(tmp_path: Path) -> None:
    app = create_app(tmp_path / "data")
    with TestClient(app) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT OR REPLACE INTO clients(id, name, alias, domain, type, intro, stage, color, created_at, updated_at)
            VALUES('client_reuse', '复用客户', '复用客户', '儿童心理健康', 'foundation', '关注儿童服务', 'active', '#5B7BFE',
                   '2026-05-18T08:00:00', '2026-05-18T08:00:00')
            """
        )
        set_active_sandbox_setting(db, "intelligence_timely_intelligence_cycle_hours", "1")
        receipt = _dispatch_receipt(db, client_id="client_reuse", run_id="irun_due_existing")
        db.execute(
            """
            INSERT INTO intelligence_refresh_runs(
                id, scope_type, scope_id, client_id, content_kind, trigger_source,
                status, stage, message, result_json, created_at, updated_at
            )
            VALUES('irun_due_existing', 'client', 'client_reuse', 'client_reuse', 'timely_intelligence',
                   'auto_due', 'running', 'researching_sources', 'running', ?, ?, ?)
            """,
            (json.dumps({"dispatchReceipt": receipt}), datetime.utcnow().isoformat(), datetime.utcnow().isoformat()),
        )

        response = client.post(
            "/api/v1/intelligence/auto-refresh-due",
            json={"contentKinds": ["timely_intelligence"], "scopeType": "client", "scopeId": "client_reuse"},
        )

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["queuedCount"] == 1
        assert payload["skippedCount"] == 0
        assert payload["results"][0]["queuedJobId"] == "irun_due_existing"
        assert payload["results"][0]["receiptStatus"] == "running"
        assert payload["results"][0]["reusedReceipt"] is True
        count = db.fetchone(
            "SELECT COUNT(*) AS count FROM intelligence_refresh_runs WHERE client_id='client_reuse'"
        )
        assert count["count"] == 1


def test_concurrent_auto_refresh_due_requests_share_one_atomic_receipt(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "data")
    generation_started = threading.Event()
    release_generation = threading.Event()

    def _blocked_generation(*_args, **_kwargs):
        generation_started.set()
        assert release_generation.wait(timeout=10), "测试未能及时释放后台生成任务"
        return _EmptyGeneration()

    monkeypatch.setattr(app_main, "generate_intelligence_search_intents", _blocked_generation)
    monkeypatch.setattr(app_main, "run_intelligence_candidate_refresh", lambda *_args, **_kwargs: _EmptyRefresh())

    with TestClient(app) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT OR REPLACE INTO clients(id, name, alias, domain, type, intro, stage, color, created_at, updated_at)
            VALUES('client_concurrent', '并发客户', '并发客户', '儿童心理健康', 'foundation', '关注儿童服务', 'active', '#5B7BFE',
                   '2026-05-18T08:00:00', '2026-05-18T08:00:00')
            """
        )

        request_payload = {
            "contentKinds": ["timely_intelligence"],
            "scopeType": "client",
            "scopeId": "client_concurrent",
        }
        with ThreadPoolExecutor(max_workers=1) as executor:
            first_future = executor.submit(
                client.post,
                "/api/v1/intelligence/auto-refresh-due",
                json=request_payload,
            )
            try:
                assert generation_started.wait(timeout=10), "首个请求没有进入后台执行阶段"
                second_response = client.post(
                    "/api/v1/intelligence/auto-refresh-due",
                    json=request_payload,
                )
                assert second_response.status_code == 200, second_response.text
                second_payload = second_response.json()
                assert second_payload["queuedCount"] == 1
                assert second_payload["results"][0]["reusedReceipt"] is True
                assert second_payload["results"][0]["receiptStatus"] == "running"
            finally:
                release_generation.set()

            first_response = first_future.result(timeout=15)

        assert first_response.status_code == 200, first_response.text
        first_payload = first_response.json()
        assert first_payload["queuedCount"] == 1
        assert first_payload["results"][0]["reusedReceipt"] is False
        assert (
            first_payload["results"][0]["queuedJobId"]
            == second_payload["results"][0]["queuedJobId"]
        )
        count = db.fetchone(
            """
            SELECT COUNT(*) AS count
            FROM intelligence_refresh_runs
            WHERE client_id='client_concurrent'
              AND content_kind='timely_intelligence'
              AND trigger_source='auto_due'
            """
        )
        assert count["count"] == 1


def test_pull_based_durable_outbox_recovers_queued_receipt_after_process_crash(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "data")
    monkeypatch.setattr(app_main, "generate_intelligence_search_intents", lambda *_args, **_kwargs: _EmptyGeneration())
    monkeypatch.setattr(app_main, "run_intelligence_candidate_refresh", lambda *_args, **_kwargs: _EmptyRefresh())
    with TestClient(app) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT OR REPLACE INTO clients(id, name, alias, domain, type, intro, stage, color, created_at, updated_at)
            VALUES('client_crash', '崩溃恢复客户', '崩溃恢复客户', '儿童心理健康', 'foundation', '', 'active', '#5B7BFE',
                   '2026-05-18T08:00:00', '2026-05-18T08:00:00')
            """
        )
        set_active_sandbox_setting(db, "intelligence_timely_intelligence_cycle_hours", "1")
        receipt = _dispatch_receipt(db, client_id="client_crash", run_id="irun_due_crash_receipt")
        db.execute(
            """
            INSERT INTO intelligence_refresh_runs(
                id, scope_type, scope_id, client_id, content_kind, trigger_source,
                status, stage, message, result_json, created_at, updated_at
            )
            VALUES('irun_due_crash_receipt', 'client', 'client_crash', 'client_crash', 'timely_intelligence',
                   'auto_due', 'queued', 'queued', '进程在派发前退出', ?, '2026-07-22T08:00:00Z', '2026-07-22T08:00:00Z')
            """,
            (json.dumps({"dispatchReceipt": receipt}),),
        )

        # 真实页面会先读取运行列表；该读取不得把耐久回执按旧死队列规则关闭。
        runs_response = client.get("/api/v1/intelligence/refresh-runs?activeOnly=true")
        assert runs_response.status_code == 200, runs_response.text
        before_recovery = db.fetchone(
            "SELECT status FROM intelligence_refresh_runs WHERE id='irun_due_crash_receipt'"
        )
        assert before_recovery["status"] == "queued"

        response = client.post(
            "/api/v1/intelligence/auto-refresh-due",
            json={"contentKinds": ["timely_intelligence"], "scopeType": "client", "scopeId": "client_crash"},
        )

        assert response.status_code == 200, response.text
        item = response.json()["results"][0]
        assert item["queuedJobId"] == "irun_due_crash_receipt"
        assert item["redispatchedReceipt"] is True
        assert item["reusedReceipt"] is False
        row = db.fetchone("SELECT status, stage FROM intelligence_refresh_runs WHERE id='irun_due_crash_receipt'")
        assert row["status"] == "completed"


def test_pull_based_durable_outbox_recovers_stale_running_lease(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "data")
    monkeypatch.setattr(app_main, "generate_intelligence_search_intents", lambda *_args, **_kwargs: _EmptyGeneration())
    monkeypatch.setattr(app_main, "run_intelligence_candidate_refresh", lambda *_args, **_kwargs: _EmptyRefresh())
    with TestClient(app) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT OR REPLACE INTO clients(id, name, alias, domain, type, intro, stage, color, created_at, updated_at)
            VALUES('client_stale', '过期租约客户', '过期租约客户', '儿童心理健康', 'foundation', '', 'active', '#5B7BFE',
                   '2026-05-18T08:00:00', '2026-05-18T08:00:00')
            """
        )
        set_active_sandbox_setting(db, "intelligence_timely_intelligence_cycle_hours", "1")
        receipt = _dispatch_receipt(db, client_id="client_stale", run_id="irun_due_stale_receipt")
        db.execute(
            """
            INSERT INTO intelligence_refresh_runs(
                id, scope_type, scope_id, client_id, content_kind, trigger_source,
                status, stage, message, result_json, started_at, created_at, updated_at
            )
            VALUES('irun_due_stale_receipt', 'client', 'client_stale', 'client_stale', 'timely_intelligence',
                   'auto_due', 'running', 'researching_sources', '旧进程已经退出', ?,
                   '2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z')
            """,
            (json.dumps({"dispatchReceipt": receipt}),),
        )

        runs_response = client.get("/api/v1/intelligence/refresh-runs?activeOnly=true")
        assert runs_response.status_code == 200, runs_response.text
        before_recovery = db.fetchone(
            "SELECT status FROM intelligence_refresh_runs WHERE id='irun_due_stale_receipt'"
        )
        assert before_recovery["status"] == "running"

        response = client.post(
            "/api/v1/intelligence/auto-refresh-due",
            json={"contentKinds": ["timely_intelligence"], "scopeType": "client", "scopeId": "client_stale"},
        )

        assert response.status_code == 200, response.text
        assert response.json()["results"][0]["redispatchedReceipt"] is True
        recovered = json.loads(db.fetchone(
            "SELECT result_json FROM intelligence_refresh_runs WHERE id='irun_due_stale_receipt'"
        )["result_json"])["dispatchReceipt"]
        assert recovered["fencingToken"] == "2"
        assert recovered["attemptId"] != receipt["attemptId"]
        assert recovered["leaseNonce"] != receipt["leaseNonce"]
        count = db.fetchone("SELECT COUNT(*) AS count FROM intelligence_refresh_runs WHERE client_id='client_stale'")
        assert count["count"] == 1


def test_recovered_lease_fences_old_worker_before_any_business_write(tmp_path: Path, monkeypatch) -> None:
    """旧、新工人同时存活时，只有新 fencing token 能提交业务写入。"""

    app = create_app(tmp_path / "data")
    old_worker_started = threading.Event()
    release_old_worker = threading.Event()
    old_write_rejected = threading.Event()
    call_lock = threading.Lock()
    refresh_calls = 0

    monkeypatch.setattr(app_main, "generate_intelligence_search_intents", lambda *_args, **_kwargs: _EmptyGeneration())

    def _controlled_refresh(db, *_args, **_kwargs):
        nonlocal refresh_calls
        with call_lock:
            refresh_calls += 1
            call_number = refresh_calls
        if call_number == 1:
            old_worker_started.set()
            assert release_old_worker.wait(timeout=10), "测试未能及时释放旧租约工人"
            try:
                db.execute("UPDATE clients SET intro='old-lease-write' WHERE id='client_fenced'")
            except Exception:
                old_write_rejected.set()
                raise
        else:
            db.execute("UPDATE clients SET intro='new-lease-write' WHERE id='client_fenced'")
        return _EmptyRefresh()

    monkeypatch.setattr(app_main, "run_intelligence_candidate_refresh", _controlled_refresh)

    with TestClient(app) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT OR REPLACE INTO clients(id, name, alias, domain, type, intro, stage, color, created_at, updated_at)
            VALUES('client_fenced', '围栏客户', '围栏客户', '儿童心理健康', 'foundation', 'initial', 'active', '#5B7BFE',
                   '2026-05-18T08:00:00', '2026-05-18T08:00:00')
            """
        )
        payload = {
            "contentKinds": ["timely_intelligence"],
            "scopeType": "client",
            "scopeId": "client_fenced",
        }
        with ThreadPoolExecutor(max_workers=1) as executor:
            first_future = executor.submit(client.post, "/api/v1/intelligence/auto-refresh-due", json=payload)
            assert old_worker_started.wait(timeout=10), "旧租约工人没有进入受控并发窗口"
            first_receipt_row = db.fetchone(
                "SELECT id, result_json FROM intelligence_refresh_runs WHERE client_id='client_fenced'"
            )
            first_receipt = json.loads(first_receipt_row["result_json"])["dispatchReceipt"]
            db.execute(
                "UPDATE intelligence_refresh_runs SET updated_at='2020-01-01T00:00:00Z' WHERE id=?",
                (first_receipt_row["id"],),
            )
            second_response = client.post("/api/v1/intelligence/auto-refresh-due", json=payload)
            assert second_response.status_code == 200, second_response.text
            second_receipt = json.loads(db.fetchone(
                "SELECT result_json FROM intelligence_refresh_runs WHERE id=?",
                (first_receipt_row["id"],),
            )["result_json"])["dispatchReceipt"]
            assert second_receipt["fencingToken"] == str(int(first_receipt["fencingToken"]) + 1)
            assert second_receipt["attemptId"] != first_receipt["attemptId"]
            release_old_worker.set()
            first_response = first_future.result(timeout=15)

        assert first_response.status_code == 200, first_response.text
        row = db.fetchone("SELECT intro FROM clients WHERE id='client_fenced'")
        assert row["intro"] == "new-lease-write"
        assert old_write_rejected.is_set(), "旧租约工人的业务写入没有被 fencing token 拒绝"
        assert refresh_calls >= 2


def test_inner_worker_threads_keep_frozen_sandbox_after_active_workspace_changes(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "data")
    observed_sandboxes: list[str] = []

    def _observe_frozen_scope(*_args, **_kwargs):
        state = app.state.app_state
        observed_sandboxes.append(state.ai._active_sandbox_id())
        state.db.set_setting("active_sandbox_id", "sbx_switched_after_queue")
        observed_sandboxes.append(state.ai._active_sandbox_id())
        return _EmptyGeneration()

    monkeypatch.setattr(app_main, "generate_intelligence_search_intents", _observe_frozen_scope)
    monkeypatch.setattr(app_main, "run_intelligence_candidate_refresh", lambda *_args, **_kwargs: _EmptyRefresh())
    with TestClient(app) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT OR REPLACE INTO clients(id, name, alias, domain, type, intro, stage, color, created_at, updated_at)
            VALUES('client_scope', '范围冻结客户', '范围冻结客户', '儿童心理健康', 'foundation', '', 'active', '#5B7BFE',
                   '2026-05-18T08:00:00', '2026-05-18T08:00:00')
            """
        )
        frozen_sandbox = get_active_sandbox_id(db)
        response = client.post(
            "/api/v1/intelligence/auto-refresh-due",
            json={"contentKinds": ["timely_intelligence"], "scopeType": "client", "scopeId": "client_scope"},
        )
        assert response.status_code == 200, response.text

    assert len(observed_sandboxes) >= 2
    assert set(observed_sandboxes) == {frozen_sandbox}


def test_wrong_scope_receipt_is_failed_closed_and_never_reused(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "data")
    monkeypatch.setattr(app_main, "generate_intelligence_search_intents", lambda *_args, **_kwargs: _EmptyGeneration())
    monkeypatch.setattr(app_main, "run_intelligence_candidate_refresh", lambda *_args, **_kwargs: _EmptyRefresh())
    with TestClient(app) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT OR REPLACE INTO clients(id, name, alias, domain, type, intro, stage, color, created_at, updated_at)
            VALUES('client_wrong_scope', '错误范围客户', '错误范围客户', '儿童心理健康', 'foundation', '', 'active', '#5B7BFE',
                   '2026-05-18T08:00:00', '2026-05-18T08:00:00')
            """
        )
        set_active_sandbox_setting(db, "intelligence_timely_intelligence_cycle_hours", "1")
        receipt = _dispatch_receipt(db, client_id="client_wrong_scope", run_id="irun_due_wrong_scope")
        receipt["sandboxId"] = "sbx_attacker_other_workspace"
        db.execute(
            """
            INSERT INTO intelligence_refresh_runs(
                id, scope_type, scope_id, client_id, content_kind, trigger_source,
                status, stage, message, result_json, created_at, updated_at
            )
            VALUES('irun_due_wrong_scope', 'client', 'client_wrong_scope', 'client_wrong_scope', 'timely_intelligence',
                   'auto_due', 'queued', 'queued', '错误范围回执', ?, '2026-07-22T08:00:00Z', '2026-07-22T08:00:00Z')
            """,
            (json.dumps({"dispatchReceipt": receipt}),),
        )

        response = client.post(
            "/api/v1/intelligence/auto-refresh-due",
            json={"contentKinds": ["timely_intelligence"], "scopeType": "client", "scopeId": "client_wrong_scope"},
        )

        assert response.status_code == 200, response.text
        item = response.json()["results"][0]
        assert item["queuedJobId"] != "irun_due_wrong_scope"
        rejected = db.fetchone(
            "SELECT status, stage FROM intelligence_refresh_runs WHERE id='irun_due_wrong_scope'"
        )
        assert rejected["status"] == "failed"
        assert rejected["stage"] == "invalid_scope_receipt"


def test_manual_refresh_reports_queued_until_background_completion_is_observed(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "data")
    monkeypatch.setattr(app_main, "generate_intelligence_search_intents", lambda *_args, **_kwargs: _EmptyGeneration())
    monkeypatch.setattr(app_main, "run_intelligence_candidate_refresh", lambda *_args, **_kwargs: _EmptyRefresh())
    with TestClient(app) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT OR REPLACE INTO clients(id, name, alias, domain, type, intro, stage, color, created_at, updated_at)
            VALUES('client_manual', '手动刷新客户', '手动刷新客户', '儿童心理健康', 'foundation', '', 'active', '#5B7BFE',
                   '2026-05-18T08:00:00', '2026-05-18T08:00:00')
            """
        )
        response = client.post(
            "/api/v1/intelligence/refresh",
            json={"contentKind": "timely_intelligence", "scopeType": "client", "scopeId": "client_manual"},
        )

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "queued"
        assert payload["totals"]["queuedCount"] == 1
        assert payload["totals"]["completedCount"] == 0
        assert payload["results"][0]["status"] == "queued"


def test_auto_refresh_due_rejects_retired_profile_completion_kind(tmp_path: Path) -> None:
    app = create_app(tmp_path / "data")
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/intelligence/auto-refresh-due",
            json={"contentKinds": ["profile_completion"], "scopeType": "all"},
        )

        assert response.status_code == 422
