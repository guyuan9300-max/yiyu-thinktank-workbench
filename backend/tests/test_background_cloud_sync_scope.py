from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as app_main  # noqa: E402
from app.services import (  # noqa: E402
    exp_wall_service,
    growth_sync,
    handbook_sync,
    internet_pdf_worker,
    team_sync_executor,
)
from app.services.sandbox_registry import (  # noqa: E402
    activate_sandbox,
    build_cloud_offline_local_access_marker,
    ensure_organization_sandbox_for_session,
    get_sandbox_setting,
    set_sandbox_setting,
)


class _CapturedThread:
    targets: dict[str, Any] = {}

    def __init__(
        self,
        *args: Any,
        target: Any = None,
        name: str | None = None,
        **kwargs: Any,
    ) -> None:
        del args, kwargs
        self.target = target
        self.name = name or ""
        if self.name:
            self.targets[self.name] = target

    def start(self) -> None:
        return None

    def is_alive(self) -> bool:
        return False

    def join(self, timeout: float | None = None) -> None:
        del timeout


class _OneRoundStop:
    def __init__(self) -> None:
        self._done = False

    def wait(self, timeout: float | None = None) -> bool:
        if timeout == 60.0:
            return False
        self._done = True
        return True

    def is_set(self) -> bool:
        return self._done

    def set(self) -> None:
        self._done = True


class _JsonResponse:
    status_code = 200
    content = b"{}"
    text = "{}"
    headers: dict[str, str] = {}

    def json(self) -> dict[str, Any]:
        return {}


class _PayloadResponse:
    headers: dict[str, str] = {}

    def __init__(self, payload: object, *, status_code: int = 200) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)
        self.content = self.text.encode("utf-8")

    def json(self) -> object:
        return self._payload


class _StopWorker(BaseException):
    pass


def _seed_org_workspace(
    db: Any,
    *,
    org_id: str,
    cloud_url: str,
    cloud_instance_id: str | None = None,
) -> str:
    workspace = ensure_organization_sandbox_for_session(
        db,
        organization_id=org_id,
        organization_name=org_id,
        cloud_api_url=cloud_url,
        cloud_instance_id=cloud_instance_id or f"cloud-{org_id}",
    )
    sandbox_id = workspace.id
    set_sandbox_setting(db, sandbox_id, "cloud_access_token", f"token-{org_id}")
    set_sandbox_setting(db, sandbox_id, "cloud_refresh_token", f"refresh-{org_id}")
    session_payload = json.dumps(
        {
            "id": f"user-{org_id}",
            "organizationId": org_id,
            "organizationName": org_id,
            "email": f"{org_id}@example.test",
            "fullName": f"User {org_id}",
            "primaryRole": "admin",
            "accountStatus": "approved",
            "membershipStatus": "approved",
        },
        ensure_ascii=False,
    )
    set_sandbox_setting(db, sandbox_id, "cloud_session_user", session_payload)
    set_sandbox_setting(db, sandbox_id, "cloud_session_user_snapshot", session_payload)
    return sandbox_id


def test_verified_legacy_public_http_workspace_keeps_local_data_visible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CapturedThread.targets = {}
    monkeypatch.setattr(app_main, "Thread", _CapturedThread)
    monkeypatch.setattr(
        internet_pdf_worker,
        "start_worker_if_not_running",
        lambda *_args: None,
    )
    monkeypatch.delenv("YIYU_DISABLE_STARTUP_WORKERS", raising=False)
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    sandbox_id = _seed_org_workspace(
        state.db,
        org_id="legacy-http-org",
        cloud_url="https://203.0.113.42",
        cloud_instance_id="legacy-http-cloud",
    )
    legacy_url = "http://203.0.113.42"
    state.db.execute(
        "UPDATE sandboxes SET cloud_api_url = ? WHERE id = ?",
        (legacy_url, sandbox_id),
    )
    set_sandbox_setting(state.db, sandbox_id, "cloud_api_url", legacy_url)
    set_sandbox_setting(
        state.db,
        sandbox_id,
        "cloud_offline_local_access",
        build_cloud_offline_local_access_marker(
            sandbox_id=sandbox_id,
            organization_id="legacy-http-org",
            cloud_instance_id="legacy-http-cloud",
            cloud_api_url=legacy_url,
            user_id="user-legacy-http-org",
        ),
    )
    local_client_id = "client-legacy-http-local"
    state.db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, color,
            created_at, updated_at
        ) VALUES(?, ?, ?, '', '', '', '', 'active', '#5B7BFE', ?, ?)
        """,
        (
            local_client_id,
            sandbox_id,
            "历史 HTTP 工作空间的本地客户",
            "2026-07-16T00:00:00+00:00",
            "2026-07-16T00:00:00+00:00",
        ),
    )
    activate_sandbox(state.db, sandbox_id)

    network_calls: list[str] = []

    def matching_membership_request(method: str, url: str, **kwargs: Any) -> _PayloadResponse:
        network_calls.append(f"{method} {url}")
        assert method == "GET"
        assert kwargs.get("headers", {}).get("Authorization") == "Bearer token-legacy-http-org"
        path = url.removeprefix(legacy_url)
        if path == "/api/v1/me/org-membership":
            return _PayloadResponse(
                {
                    "hasOrganization": True,
                    "organizationId": "legacy-http-org",
                    "organizationName": "legacy-http-org",
                    "accountStatus": "approved",
                    "membershipStatus": "approved",
                }
            )
        if path == "/api/v1/auth/me":
            return _PayloadResponse(
                {
                    "id": "user-legacy-http-org",
                    "organizationId": "legacy-http-org",
                    "accountStatus": "approved",
                    "membershipStatus": "approved",
                }
            )
        if path == "/api/v1/tasks":
            return _PayloadResponse({"lists": [], "tags": [], "tasks": []})
        if path == "/api/v1/employees/directory":
            return _PayloadResponse({"employees": []})
        raise AssertionError(f"unexpected legacy HTTP request: {path}")

    monkeypatch.setattr(app_main.httpx, "request", matching_membership_request)

    with TestClient(app) as client:
        health_response = client.get("/api/v1/system/health")
        clients_response = client.get("/api/v1/clients")

    assert health_response.status_code == 200, health_response.text
    assert clients_response.status_code == 200, clients_response.text
    assert local_client_id in {item["id"] for item in clients_response.json()}
    assert f"GET {legacy_url}/api/v1/me/org-membership" in network_calls
    assert all(call.startswith(f"GET {legacy_url}/api/v1/") for call in network_calls)
    assert "cloud-probe" not in _CapturedThread.targets
    assert get_sandbox_setting(state.db, sandbox_id, "cloud_api_url", "") == legacy_url
    assert get_sandbox_setting(state.db, sandbox_id, "cloud_access_token", "") == (
        "token-legacy-http-org"
    )
    assert get_sandbox_setting(state.db, sandbox_id, "cloud_refresh_token", "") == (
        "refresh-legacy-http-org"
    )


def test_cloud_task_pull_does_not_rebuild_data_center_projection_inline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CapturedThread.targets = {}
    monkeypatch.setattr(app_main, "Thread", _CapturedThread)
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    org_id = "projection-org"
    cloud_url = "https://projection-cloud.example.test"
    sandbox_id = _seed_org_workspace(state.db, org_id=org_id, cloud_url=cloud_url)
    activate_sandbox(state.db, sandbox_id)

    projection_calls: list[str] = []

    def unexpected_projection_rebuild(_db: Any, _data_dir: Path, task_id: str) -> None:
        projection_calls.append(task_id)
        raise AssertionError("cloud task mirror pull must not rebuild projections inline")

    def fake_http_request(method: str, url: str, **_kwargs: Any) -> _PayloadResponse:
        assert method == "GET"
        if url == f"{cloud_url}/api/v1/auth/me":
            return _PayloadResponse(
                {
                    "id": f"user-{org_id}",
                    "organizationId": org_id,
                    "accountStatus": "approved",
                    "membershipStatus": "approved",
                }
            )
        assert url == f"{cloud_url}/api/v1/tasks"
        return _PayloadResponse(
            {
                "lists": [],
                "tags": [],
                "tasks": [
                    {
                        "id": "cloud-task-without-inline-projection",
                        "organizationId": org_id,
                        "title": "Cloud authority task",
                        "progressStatus": "todo",
                        "listId": "list-0",
                        "listName": "收集箱",
                        "creatorId": f"user-{org_id}",
                        "eventLineId": "event-line-authority-id",
                        "eventLineName": "Authority event line",
                        "updatedAt": "2026-07-28T00:00:00Z",
                    }
                ],
            }
        )

    class _RunOnlyBlockingPullThread(_CapturedThread):
        starts = 0

        def start(self) -> None:
            type(self).starts += 1
            if type(self).starts == 2 and self.target is not None:
                self.target()

    monkeypatch.setattr(app_main, "ingest_task_by_id", unexpected_projection_rebuild)
    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)
    monkeypatch.setattr(app_main, "Thread", _RunOnlyBlockingPullThread)

    response = TestClient(app).get("/api/v1/tasks?syncMode=blocking&projection=summary")

    assert response.status_code == 200, response.text
    assert projection_calls == []
    assert state.db.fetchone(
        """
        SELECT id
        FROM tasks
        WHERE cloud_id = ?
          AND event_line_id = 'event-line-authority-id'
          AND COALESCE(sandbox_id, '') = ?
        """,
        ("cloud-task-without-inline-projection", sandbox_id),
    ) is not None


def test_cloud_task_pull_discards_response_after_same_sandbox_cloud_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CapturedThread.targets = {}
    monkeypatch.setattr(app_main, "Thread", _CapturedThread)
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    org_id = "shared-org"
    url_a = "https://cloud-a.example.test"
    url_b = "https://cloud-b.example.test"
    sandbox_id = _seed_org_workspace(state.db, org_id=org_id, cloud_url=url_a)
    activate_sandbox(state.db, sandbox_id)

    user_b = json.dumps(
        {
            "id": "user-b",
            "organizationId": org_id,
            "organizationName": org_id,
            "email": "user-b@example.test",
            "fullName": "User B",
            "primaryRole": "admin",
            "accountStatus": "approved",
            "membershipStatus": "approved",
        },
        ensure_ascii=False,
    )
    rebound = False

    def rebind_same_sandbox_to_cloud_b() -> None:
        nonlocal rebound
        if rebound:
            return
        rebound = True
        state.db.execute(
            """
            UPDATE sandboxes
               SET cloud_api_url = ?, cloud_instance_id = ?, identity_state = 'verified'
             WHERE id = ?
            """,
            (url_b, "cloud-shared-org-b", sandbox_id),
        )
        set_sandbox_setting(state.db, sandbox_id, "cloud_api_url", url_b)
        set_sandbox_setting(state.db, sandbox_id, "cloud_access_token", "token-b")
        set_sandbox_setting(state.db, sandbox_id, "cloud_refresh_token", "refresh-b")
        set_sandbox_setting(state.db, sandbox_id, "cloud_session_user", user_b)
        set_sandbox_setting(state.db, sandbox_id, "cloud_session_user_snapshot", user_b)

    def fake_http_request(method: str, url: str, **_kwargs: Any) -> _PayloadResponse:
        assert method == "GET"
        if url == f"{url_a}/api/v1/auth/me":
            return _PayloadResponse(
                {
                    "id": f"user-{org_id}",
                    "organizationId": org_id,
                    "accountStatus": "approved",
                    "membershipStatus": "approved",
                }
            )
        assert url == f"{url_a}/api/v1/tasks"
        rebind_same_sandbox_to_cloud_b()
        return _PayloadResponse(
            {
                "lists": [],
                "tags": [],
                "tasks": [
                    {
                        "id": "cloud-task-from-a",
                        "organizationId": org_id,
                        "title": "Cloud A task must be discarded",
                        "progressStatus": "todo",
                        "listId": "list-0",
                        "listName": "收集箱",
                        "creatorId": f"user-{org_id}",
                        "updatedAt": "2026-07-16T00:00:00Z",
                    }
                ],
            }
        )

    class _RunOnlyBlockingPullThread(_CapturedThread):
        starts = 0

        def start(self) -> None:
            type(self).starts += 1
            if type(self).starts == 2 and self.target is not None:
                self.target()

    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)
    monkeypatch.setattr(app_main, "Thread", _RunOnlyBlockingPullThread)

    response = TestClient(app).get("/api/v1/tasks?syncMode=blocking")
    assert response.status_code == 200, response.text
    assert rebound is True
    assert state.db.fetchone(
        "SELECT id FROM tasks WHERE cloud_id = ? AND COALESCE(sandbox_id, '') = ?",
        ("cloud-task-from-a", sandbox_id),
    ) is None
    assert state.db.fetchone(
        "SELECT value FROM sandbox_settings WHERE sandbox_id = ? AND key = 'cloud_access_token'",
        (sandbox_id,),
    )["value"] == "token-b"


def test_exp_wall_sync_round_keeps_one_scoped_cloud_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CapturedThread.targets = {}
    monkeypatch.setattr(app_main, "Thread", _CapturedThread)
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    registry_targets: dict[str, Any] = {}

    def capture_registry_worker(name: str, target: Any, **_kwargs: Any) -> _CapturedThread:
        registry_targets[name] = target
        return _CapturedThread(target=target, name=name)

    monkeypatch.setattr(
        state.background_work_registry,
        "start_thread",
        capture_registry_worker,
    )
    startup = next(
        handler
        for handler in app.router.on_startup
        if getattr(handler, "__name__", "") == "_startup_worker"
    )
    startup()
    worker = registry_targets["bg-exp-wall-sync"]

    url_a = "https://org-a.example.test"
    sandbox_a = _seed_org_workspace(state.db, org_id="org-a", cloud_url=url_a)
    sandbox_b = _seed_org_workspace(
        state.db,
        org_id="org-b",
        cloud_url="https://org-b.example.test",
    )
    activate_sandbox(state.db, sandbox_a)
    state.cloud_api_url = url_a

    original_get_active = app_main.get_active_sandbox_id
    switched_by_legacy_read = False

    def switch_during_legacy_split_read(db: Any) -> str:
        nonlocal switched_by_legacy_read
        if not switched_by_legacy_read:
            switched_by_legacy_read = True
            activate_sandbox(db, sandbox_b)
        return original_get_active(db)

    monkeypatch.setattr(app_main, "get_active_sandbox_id", switch_during_legacy_split_read)

    calls: list[tuple[str, str, str]] = []
    switched_during_round = False

    def push_stub(*args: Any, **kwargs: Any) -> dict[str, int]:
        nonlocal switched_during_round
        del args
        calls.append(
            (
                str(kwargs["cloud_base_url"]),
                str(kwargs["cloud_token"]),
                str(kwargs["sandbox_id"]),
            )
        )
        if not switched_during_round:
            switched_during_round = True
            activate_sandbox(state.db, sandbox_b)
        return {"pushed": 0, "failed": 0}

    def pull_stub(*args: Any, **kwargs: Any) -> dict[str, int]:
        del args
        calls.append(
            (
                str(kwargs["cloud_base_url"]),
                str(kwargs["cloud_token"]),
                str(kwargs["sandbox_id"]),
            )
        )
        return {"merged": 0}

    for module, name in (
        (exp_wall_service, "push_pending_quotes_to_cloud"),
        (exp_wall_service, "push_pending_reactions_to_cloud"),
        (handbook_sync, "push_pending_entries_to_cloud"),
        (growth_sync, "push_pending_signals_to_cloud"),
        (growth_sync, "push_pending_evidence_to_cloud"),
        (growth_sync, "push_pending_validation_events_to_cloud"),
    ):
        monkeypatch.setattr(module, name, push_stub)
    for module, name in (
        (exp_wall_service, "pull_quotes_from_cloud"),
        (handbook_sync, "pull_entries_from_cloud"),
        (growth_sync, "pull_signals_from_cloud"),
        (growth_sync, "pull_evidence_from_cloud"),
        (growth_sync, "pull_validation_events_from_cloud"),
    ):
        monkeypatch.setattr(module, name, pull_stub)

    state.job_stop = _OneRoundStop()
    worker(state.job_stop)

    assert len(calls) == 11
    assert calls == [(url_a, "token-org-a", sandbox_a)] * 11


def test_team_sync_worker_binds_request_and_queue_to_captured_organization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CapturedThread.targets = {}
    monkeypatch.setattr(app_main, "Thread", _CapturedThread)
    monkeypatch.delenv("YIYU_DISABLE_STARTUP_WORKERS", raising=False)
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    registry_targets: dict[str, Any] = {}

    def capture_registry_worker(name: str, target: Any, **_kwargs: Any) -> _CapturedThread:
        registry_targets[name] = target
        return _CapturedThread(target=target, name=name)

    monkeypatch.setattr(
        state.background_work_registry,
        "start_thread",
        capture_registry_worker,
    )
    url_a = "https://team-a.example.test"
    sandbox_a = _seed_org_workspace(state.db, org_id="team-a", cloud_url=url_a)
    sandbox_b = _seed_org_workspace(
        state.db,
        org_id="team-b",
        cloud_url="https://team-b.example.test",
    )
    activate_sandbox(state.db, sandbox_a)

    startup = next(
        handler
        for handler in app.router.on_startup
        if getattr(handler, "__name__", "") == "_startup_worker"
    )
    startup()
    worker = registry_targets["team-sync-worker"]

    stats_scopes: list[tuple[str, str, str]] = []
    run_scopes: list[tuple[str, str, str]] = []
    requests: list[tuple[str, str]] = []

    monkeypatch.setattr(team_sync_executor, "ensure_team_sync_schema", lambda _db: None)

    def fake_stats(
        _db: Any,
        *,
        organization_id: str,
        sandbox_id: str,
        cloud_instance_id: str,
    ) -> dict[str, int]:
        stats_scopes.append((organization_id, sandbox_id, cloud_instance_id))
        return {"pending": 1}

    def fake_run(
        _db: Any,
        cloud_request: Any,
        *,
        batch_size: int,
        organization_id: str,
        sandbox_id: str,
        cloud_instance_id: str,
    ) -> dict[str, Any]:
        assert batch_size == 100
        run_scopes.append((organization_id, sandbox_id, cloud_instance_id))
        activate_sandbox(state.db, sandbox_b)
        cloud_request(
            "POST",
            "/api/v1/data-center/items/batch",
            json_body={"items": []},
            timeout=30.0,
        )
        return {"count": 1, "accepted": 0, "duplicates": 0, "rejected": 0}

    def fake_http_request(method: str, url: str, **kwargs: Any) -> _JsonResponse:
        requests.append((url, str(kwargs["headers"]["Authorization"])))
        assert method == "POST"
        return _JsonResponse()

    monkeypatch.setattr(team_sync_executor, "get_sync_stats", fake_stats)
    monkeypatch.setattr(team_sync_executor, "run_team_sync_once", fake_run)
    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)

    class _StopAfterOneTeamRound:
        def __init__(self) -> None:
            self.wait_calls = 0

        def is_set(self) -> bool:
            return False

        def wait(self, timeout: float | None = None) -> bool:
            self.wait_calls += 1
            if self.wait_calls == 1 and timeout == 30.0:
                return False
            raise _StopWorker()

    with pytest.raises(_StopWorker):
        worker(_StopAfterOneTeamRound())

    assert stats_scopes == [("team-a", sandbox_a, "cloud-team-a")]
    assert run_scopes == [("team-a", sandbox_a, "cloud-team-a")]
    assert requests == [(f"{url_a}/api/v1/data-center/items/batch", "Bearer token-team-a")]


def test_manual_team_sync_routes_use_one_captured_organization_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CapturedThread.targets = {}
    monkeypatch.setattr(app_main, "Thread", _CapturedThread)
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    url_a = "https://manual-a.example.test"
    sandbox_a = _seed_org_workspace(state.db, org_id="manual-a", cloud_url=url_a)
    sandbox_b = _seed_org_workspace(
        state.db,
        org_id="manual-b",
        cloud_url="https://manual-b.example.test",
    )
    activate_sandbox(state.db, sandbox_a)

    enqueue_scopes: list[tuple[str, str, str]] = []
    stats_scopes: list[tuple[str, str, str]] = []
    run_scopes: list[tuple[str, str, str]] = []
    requests: list[tuple[str, str]] = []

    def fake_enqueue(
        _db: Any,
        *,
        organization_id: str,
        sandbox_id: str,
        cloud_instance_id: str,
    ) -> dict[str, int]:
        enqueue_scopes.append((organization_id, sandbox_id, cloud_instance_id))
        return {"inserted": 0, "total_scanned": 0}

    def fake_stats(
        _db: Any,
        *,
        organization_id: str,
        sandbox_id: str,
        cloud_instance_id: str,
    ) -> dict[str, int]:
        stats_scopes.append((organization_id, sandbox_id, cloud_instance_id))
        return {"pending": 0, "synced": 0, "failed": 0, "total": 0}

    def fake_run(
        _db: Any,
        cloud_request: Any,
        *,
        organization_id: str,
        sandbox_id: str,
        cloud_instance_id: str,
        batch_size: int,
        dry_run: bool,
    ) -> dict[str, Any]:
        del batch_size, dry_run
        run_scopes.append((organization_id, sandbox_id, cloud_instance_id))
        activate_sandbox(state.db, sandbox_b)
        cloud_request(
            "POST",
            "/api/v1/data-center/items/batch",
            json_body={"items": []},
            timeout=30.0,
        )
        return {"status": "ok", "count": 0}

    def fake_http_request(method: str, url: str, **kwargs: Any) -> _JsonResponse:
        assert method == "POST"
        requests.append((url, str(kwargs["headers"]["Authorization"])))
        return _JsonResponse()

    monkeypatch.setattr(team_sync_executor, "enqueue_all_unsynced", fake_enqueue)
    monkeypatch.setattr(team_sync_executor, "get_sync_stats", fake_stats)
    monkeypatch.setattr(team_sync_executor, "run_team_sync_once", fake_run)
    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)

    client = TestClient(app)
    assert client.post("/api/v1/data-center/team-sync/enqueue-all").status_code == 200
    activate_sandbox(state.db, sandbox_a)
    assert client.get("/api/v1/data-center/team-sync/stats").status_code == 200
    activate_sandbox(state.db, sandbox_a)
    response = client.post("/api/v1/data-center/team-sync/run-once")
    assert response.status_code == 200, response.text

    assert enqueue_scopes == [("manual-a", sandbox_a, "cloud-manual-a")]
    assert stats_scopes == [("manual-a", sandbox_a, "cloud-manual-a")]
    assert run_scopes == [("manual-a", sandbox_a, "cloud-manual-a")]
    assert requests == [(f"{url_a}/api/v1/data-center/items/batch", "Bearer token-manual-a")]


def test_pending_event_lines_do_not_cross_same_org_cloud_workspaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CapturedThread.targets = {}
    monkeypatch.setattr(app_main, "Thread", _CapturedThread)
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    org_id = "shared-org"
    sandbox_a = _seed_org_workspace(
        state.db,
        org_id=org_id,
        cloud_url="https://shared-a.example.test",
        cloud_instance_id="shared-cloud-a",
    )
    sandbox_b = _seed_org_workspace(
        state.db,
        org_id=org_id,
        cloud_url="https://shared-b.example.test",
        cloud_instance_id="shared-cloud-b",
    )
    assert sandbox_a != sandbox_b
    activate_sandbox(state.db, sandbox_a)

    for line_id, sandbox_id in (("line-a", sandbox_a), ("line-b", sandbox_b)):
        state.db.execute(
            """
            INSERT INTO event_lines(
                id, sandbox_id, organization_id, name, created_at, updated_at,
                sync_status, pending_sync_action
            ) VALUES(?, ?, ?, ?, ?, ?, 'pending', 'create')
            """,
            (
                line_id,
                sandbox_id,
                org_id,
                f"Event {line_id}",
                "2026-07-16T00:00:00Z",
                "2026-07-16T00:00:00Z",
            ),
        )

    outbound_line_ids: list[str] = []
    cloud_a_url = "https://shared-a.example.test"

    def fake_http_request(
        method: str,
        url: str,
        **kwargs: Any,
    ) -> _PayloadResponse:
        assert url.startswith(cloud_a_url)
        assert kwargs["headers"]["Authorization"] == "Bearer token-shared-org"
        path = url.removeprefix(cloud_a_url)
        if method == "GET" and path.startswith("/api/v1/event-lines/"):
            outbound_line_ids.append(path.rsplit("/", 1)[-1])
            return _PayloadResponse({"detail": "not found"}, status_code=404)
        if method == "POST" and path == "/api/v1/event-lines":
            json_body = kwargs.get("json")
            assert isinstance(json_body, dict)
            line_id = str(json_body["id"])
            outbound_line_ids.append(line_id)
            return _PayloadResponse(
                {**json_body, "id": line_id, "organizationId": org_id}
            )
        if method == "PATCH" and path == "/api/v1/event-lines/line-a":
            json_body = kwargs.get("json")
            assert isinstance(json_body, dict)
            return _PayloadResponse(
                {**json_body, "id": "line-a", "organizationId": org_id}
            )
        if method == "GET" and path in {"/api/v1/clients", "/api/v1/event-lines"}:
            return _PayloadResponse([])
        raise AssertionError(f"unexpected cloud request: {method} {path}")

    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)

    response = TestClient(app).get("/api/v1/event-lines")
    assert response.status_code == 200, response.text
    assert outbound_line_ids == ["line-a", "line-a"]
    statuses = {
        row["id"]: row["sync_status"]
        for row in state.db.fetchall(
            "SELECT id, sync_status FROM event_lines WHERE id IN ('line-a', 'line-b')"
        )
    }
    assert statuses == {"line-a": "synced", "line-b": "pending"}


def test_event_line_pull_does_not_apply_same_cloud_id_tombstone_from_other_cloud(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CapturedThread.targets = {}
    monkeypatch.setattr(app_main, "Thread", _CapturedThread)
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    org_id = "shared-org"
    url_a = "https://tombstone-a.example.test"
    url_b = "https://tombstone-b.example.test"
    sandbox_a = _seed_org_workspace(
        state.db,
        org_id=org_id,
        cloud_url=url_a,
        cloud_instance_id="tombstone-cloud-a",
    )
    sandbox_b = _seed_org_workspace(
        state.db,
        org_id=org_id,
        cloud_url=url_b,
        cloud_instance_id="tombstone-cloud-b",
    )
    assert sandbox_a != sandbox_b
    state.db.execute(
        """
        INSERT INTO event_line_delete_tombstones(
            sandbox_id, organization_id, cloud_instance_id, cloud_id,
            local_id, deleted_at, last_sync_error, merged_to_id
        ) VALUES(?, ?, 'tombstone-cloud-a', 'shared-cloud-line',
                 'source-a', '2026-07-16T00:00:00Z', '', 'target-a')
        """,
        (sandbox_a, org_id),
    )
    activate_sandbox(state.db, sandbox_b)

    def fake_http_request(method: str, url: str, **_kwargs: Any) -> _PayloadResponse:
        assert method == "GET"
        assert url.startswith(url_b)
        path = url.removeprefix(url_b)
        if path == "/api/v1/auth/me":
            return _PayloadResponse(
                {
                    "id": f"user-{org_id}",
                    "organizationId": org_id,
                    "organizationName": org_id,
                    "email": f"{org_id}@example.test",
                    "fullName": f"User {org_id}",
                    "primaryRole": "admin",
                    "accountStatus": "approved",
                    "membershipStatus": "approved",
                }
            )
        if path == "/api/v1/clients":
            return _PayloadResponse([])
        if path == "/api/v1/event-lines":
            return _PayloadResponse(
                [
                    {
                        "id": "shared-cloud-line",
                        "organizationId": org_id,
                        "name": "Cloud B line with reused id",
                        "kind": "custom",
                        "status": "active",
                        "visibilityScope": "project_public",
                        "createdAt": "2026-07-16T00:00:00Z",
                        "updatedAt": "2026-07-16T00:00:00Z",
                    }
                ]
            )
        raise AssertionError(f"unexpected cloud request: {method} {path}")

    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)
    response = TestClient(app).get("/api/v1/event-lines")

    assert response.status_code == 200, response.text
    pulled = state.db.fetchone(
        """
        SELECT sandbox_id, organization_id, cloud_id, name
        FROM event_lines
        WHERE COALESCE(sandbox_id, '') = ? AND cloud_id = 'shared-cloud-line'
        """,
        (sandbox_b,),
    )
    assert pulled is not None
    assert tuple(pulled) == (
        sandbox_b,
        org_id,
        "shared-cloud-line",
        "Cloud B line with reused id",
    )


def test_event_line_merge_keeps_frozen_cloud_scope_after_active_workspace_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CapturedThread.targets = {}
    monkeypatch.setattr(app_main, "Thread", _CapturedThread)
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    org_id = "shared-org"
    url_a = "https://merge-a.example.test"
    url_b = "https://merge-b.example.test"
    sandbox_a = _seed_org_workspace(
        state.db,
        org_id=org_id,
        cloud_url=url_a,
        cloud_instance_id="merge-cloud-a",
    )
    sandbox_b = _seed_org_workspace(
        state.db,
        org_id=org_id,
        cloud_url=url_b,
        cloud_instance_id="merge-cloud-b",
    )
    assert sandbox_a != sandbox_b
    activate_sandbox(state.db, sandbox_a)
    state.db.conn.executemany(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, created_at, updated_at,
            sync_status, cloud_id
        ) VALUES(?, ?, ?, ?, '2026-07-16T00:00:00Z',
                 '2026-07-16T00:00:00Z', 'synced', ?)
        """,
        (
            ("target-a", sandbox_a, org_id, "Target A", "cloud-target-a"),
            ("source-a", sandbox_a, org_id, "Cloud Source A", "cloud-source-a"),
            ("local-source-a", sandbox_a, org_id, "Local Source A", None),
        ),
    )
    # This optional feature table is not part of a fresh core schema, while the
    # merge endpoint deliberately updates it when the feature is installed.
    state.db.execute(
        "CREATE TABLE IF NOT EXISTS experience_story_drafts(event_line_id TEXT)"
    )

    original_fetchall = state.db.fetchall
    switched = False

    def switching_fetchall(sql: str, params: tuple[object, ...] = ()):
        nonlocal switched
        rows = original_fetchall(sql, params)
        if (
            not switched
            and "FROM event_lines" in sql
            and "WHERE id IN" in sql
            and "sandbox_id" in sql
        ):
            switched = True
            activate_sandbox(state.db, sandbox_b)
        return rows

    requested: list[tuple[str, str, object]] = []

    def fake_http_request(method: str, url: str, **kwargs: Any) -> _PayloadResponse:
        requested.append((method, url, kwargs.get("json")))
        if method == "POST":
            assert url == f"{url_a}/api/v1/event-lines/cloud-target-a/merge"
            assert kwargs.get("json") == {"sourceIds": ["cloud-source-a"]}
            return _PayloadResponse({"detail": "temporary outage"}, status_code=502)
        assert method == "PATCH"
        assert url == f"{url_a}/api/v1/event-lines/cloud-target-a"
        return _PayloadResponse({})

    monkeypatch.setattr(state.db, "fetchall", switching_fetchall)
    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)
    response = TestClient(app).post(
        "/api/v1/event-lines/target-a/merge",
        json={"sourceIds": ["source-a", "local-source-a"]},
    )

    assert response.status_code == 200, response.text
    assert switched is True
    assert [(method, url) for method, url, _body in requested] == [
        ("POST", f"{url_a}/api/v1/event-lines/cloud-target-a/merge"),
        ("PATCH", f"{url_a}/api/v1/event-lines/cloud-target-a"),
    ]
    assert state.db.fetchone(
        "SELECT id FROM event_lines WHERE id = 'target-a' AND sandbox_id = ?",
        (sandbox_a,),
    ) is not None
    assert state.db.fetchone(
        "SELECT id FROM event_lines WHERE id IN ('source-a', 'local-source-a')"
    ) is None
    tombstones = state.db.fetchall(
        """
        SELECT sandbox_id, organization_id, cloud_instance_id, cloud_id, local_id
        FROM event_line_delete_tombstones
        WHERE sandbox_id = ?
        ORDER BY cloud_id
        """,
        (sandbox_a,),
    )
    assert [tuple(row) for row in tombstones] == [
        (sandbox_a, org_id, "merge-cloud-a", "cloud-source-a", "source-a")
    ]
