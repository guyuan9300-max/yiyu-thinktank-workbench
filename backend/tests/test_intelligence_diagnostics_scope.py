from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.main import create_app, now_iso  # noqa: E402
from app.services.sandbox_registry import activate_sandbox, set_sandbox_setting  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def _create_workspace(client: TestClient, key: str) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": f"情报隔离-{key}",
            "cloudApiUrl": f"https://{key}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org_intelligence_{key}",
        online=False,
    )
    return sandbox_id


def _create_client(client: TestClient, key: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": f"情报客户-{key}",
            "alias": "",
            "domain": "公益服务",
            "type": "foundation",
            "intro": f"仅属于 {key} 工作区的情报材料",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _seed_source_and_fetch_job(client: TestClient, client_id: str, secret: str) -> None:
    db = client.app.state.app_state.db
    timestamp = now_iso()
    config_id = f"source_{secret}"
    db.execute(
        """
        INSERT INTO intelligence_source_configs(
            id, scope_type, scope_id, client_id, project_module_id,
            source_type, source_name, source_url_template, content_kinds_json,
            reliability_tier, enabled, last_status, created_at, updated_at
        ) VALUES(?, 'client', ?, ?, NULL, 'official_site', ?, ?,
                 '["timely_intelligence"]', 'official', 1, 'success', ?, ?)
        """,
        (
            config_id,
            client_id,
            client_id,
            f"{secret}-机密来源",
            f"https://{secret}.example.test/private-feed",
            timestamp,
            timestamp,
        ),
    )
    db.execute(
        """
        INSERT INTO intelligence_fetch_jobs(
            id, scope_type, scope_id, client_id, project_module_id,
            content_kind, trigger_source, provider, source_config_id, query,
            status, raw_count, deduped_count, candidate_count,
            sample_hits_json, failure_reason, duration_ms, created_at
        ) VALUES(?, 'client', ?, ?, NULL, 'timely_intelligence', 'manual',
                 'official_site', ?, ?, 'success', 1, 1, 1, ?, '', 15, ?)
        """,
        (
            f"fetch_{secret}",
            client_id,
            client_id,
            config_id,
            f"{secret}-机密查询",
            json.dumps([{"title": f"{secret}-机密命中"}], ensure_ascii=False),
            timestamp,
        ),
    )


def _create_project_module(client: TestClient, client_id: str, key: str) -> str:
    response = client.post(
        f"/api/v1/clients/{client_id}/project-modules",
        json={"name": f"{key}-项目", "description": f"只属于 {key} 工作区的项目情报"},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _seed_project_source_and_fetch_job(
    client: TestClient,
    *,
    client_id: str,
    project_module_id: str,
    secret: str,
) -> None:
    db = client.app.state.app_state.db
    timestamp = now_iso()
    config_id = f"project_source_{secret}"
    db.execute(
        """
        INSERT INTO intelligence_source_configs(
            id, scope_type, scope_id, client_id, project_module_id,
            source_type, source_name, source_url_template, content_kinds_json,
            reliability_tier, enabled, last_status, created_at, updated_at
        ) VALUES(?, 'project_module', ?, ?, ?, 'official_site', ?, ?,
                 '["timely_intelligence"]', 'official', 1, 'success', ?, ?)
        """,
        (
            config_id,
            project_module_id,
            client_id,
            project_module_id,
            f"{secret}-项目机密来源",
            f"https://{secret}.example.test/private-project-feed",
            timestamp,
            timestamp,
        ),
    )
    db.execute(
        """
        INSERT INTO intelligence_fetch_jobs(
            id, scope_type, scope_id, client_id, project_module_id,
            content_kind, trigger_source, provider, source_config_id, query,
            status, raw_count, deduped_count, candidate_count,
            sample_hits_json, failure_reason, duration_ms, created_at
        ) VALUES(?, 'project_module', ?, ?, ?, 'timely_intelligence', 'manual',
                 'official_site', ?, ?, 'success', 1, 1, 1, ?, '', 18, ?)
        """,
        (
            f"project_fetch_{secret}",
            project_module_id,
            client_id,
            project_module_id,
            config_id,
            f"{secret}-项目机密查询",
            json.dumps([{"title": f"{secret}-项目机密命中"}], ensure_ascii=False),
            timestamp,
        ),
    )


def test_source_diagnostics_rejects_foreign_client_scope_before_sqlite_read(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_a = _create_workspace(client, "a")
        client_a = _create_client(client, "a")
        _seed_source_and_fetch_job(client, client_a, "TENANT_A_SECRET")

        own = client.get(
            "/api/v1/intelligence/source-diagnostics",
            params={
                "scopeType": "client",
                "scopeId": client_a,
                "contentKind": "timely_intelligence",
            },
        )
        assert own.status_code == 200, own.text
        assert own.json()["sources"][0]["sourceName"] == "TENANT_A_SECRET-机密来源"
        assert own.json()["recentFetchJobs"][0]["query"] == "TENANT_A_SECRET-机密查询"

        sandbox_b = _create_workspace(client, "b")
        assert sandbox_b != sandbox_a
        client_b = _create_client(client, "b")
        _seed_source_and_fetch_job(client, client_b, "TENANT_B_SECRET")

        foreign = client.get(
            "/api/v1/intelligence/source-diagnostics",
            params={
                "scopeType": "client",
                "scopeId": client_a,
                "contentKind": "timely_intelligence",
            },
        )
        assert foreign.status_code == 404, foreign.text
        assert "TENANT_A_SECRET" not in foreign.text

        own_b = client.get(
            "/api/v1/intelligence/source-diagnostics",
            params={
                "scopeType": "client",
                "scopeId": client_b,
                "contentKind": "timely_intelligence",
            },
        )
        assert own_b.status_code == 200, own_b.text
        assert "TENANT_B_SECRET" in own_b.text
        assert "TENANT_A_SECRET" not in own_b.text


def test_source_diagnostics_rejects_foreign_project_scope_before_sqlite_read(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_a = _create_workspace(client, "project-a")
        client_a = _create_client(client, "project-a")
        project_a = _create_project_module(client, client_a, "PROJECT_A_SECRET")
        _seed_project_source_and_fetch_job(
            client,
            client_id=client_a,
            project_module_id=project_a,
            secret="PROJECT_A_SECRET",
        )

        own = client.get(
            "/api/v1/intelligence/source-diagnostics",
            params={
                "scopeType": "project_module",
                "scopeId": project_a,
                "contentKind": "timely_intelligence",
            },
        )
        assert own.status_code == 200, own.text
        assert "PROJECT_A_SECRET-项目机密来源" in own.text
        assert "PROJECT_A_SECRET-项目机密查询" in own.text

        sandbox_b = _create_workspace(client, "project-b")
        assert sandbox_b != sandbox_a
        client_b = _create_client(client, "project-b")
        project_b = _create_project_module(client, client_b, "PROJECT_B_SECRET")
        _seed_project_source_and_fetch_job(
            client,
            client_id=client_b,
            project_module_id=project_b,
            secret="PROJECT_B_SECRET",
        )

        foreign = client.get(
            "/api/v1/intelligence/source-diagnostics",
            params={
                "scopeType": "project_module",
                "scopeId": project_a,
                "contentKind": "timely_intelligence",
            },
        )
        assert foreign.status_code == 404, foreign.text
        assert "PROJECT_A_SECRET" not in foreign.text

        own_b = client.get(
            "/api/v1/intelligence/source-diagnostics",
            params={
                "scopeType": "project",
                "scopeId": project_b,
                "contentKind": "timely_intelligence",
            },
        )
        assert own_b.status_code == 200, own_b.text
        assert "PROJECT_B_SECRET" in own_b.text
        assert "PROJECT_A_SECRET" not in own_b.text


def test_source_diagnostics_fails_closed_for_unknown_missing_alias_and_invalid_org_claim(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id = _create_workspace(client, "shape-and-identity")
        client_id = _create_client(client, "shape-and-identity")
        project_id = _create_project_module(client, client_id, "SHAPE_SECRET")
        _seed_project_source_and_fetch_job(
            client,
            client_id=client_id,
            project_module_id=project_id,
            secret="SHAPE_SECRET",
        )

        for params in (
            {},
            {"scopeType": "client"},
            {"scopeType": "all", "scopeId": client_id},
            {"scopeType": "unknown", "scopeId": client_id},
        ):
            rejected = client.get("/api/v1/intelligence/source-diagnostics", params=params)
            assert rejected.status_code == 400, rejected.text
            assert "SHAPE_SECRET" not in rejected.text

        module_alias = client.get(
            "/api/v1/intelligence/source-diagnostics",
            params={"scopeType": "module", "scopeId": project_id},
        )
        assert module_alias.status_code == 200, module_alias.text
        assert "SHAPE_SECRET" in module_alias.text

        # Keep the session's organization claim but remove the workspace's
        # organization binding. Both direct client and project aliases must
        # stop before the diagnostics service can read source/fetch secrets.
        client.app.state.app_state.db.execute(
            "UPDATE sandboxes SET organization_id = '' WHERE id = ?",
            (sandbox_id,),
        )
        for scope_type, scope_id in (("client", client_id), ("project", project_id)):
            invalid_identity = client.get(
                "/api/v1/intelligence/source-diagnostics",
                params={"scopeType": scope_type, "scopeId": scope_id},
            )
            assert invalid_identity.status_code == 404, invalid_identity.text
            assert "SHAPE_SECRET" not in invalid_identity.text

        # A bare organization shell with no session material must not regain
        # access merely because the historical policy treats it as locally
        # usable before cloud binding.
        for key in (
            "cloud_access_token",
            "cloud_refresh_token",
            "cloud_session_user",
            "cloud_session_user_snapshot",
        ):
            set_sandbox_setting(client.app.state.app_state.db, sandbox_id, key, "")
        bare_org = client.get(
            "/api/v1/intelligence/source-diagnostics",
            params={"scopeType": "client", "scopeId": client_id},
        )
        assert bare_org.status_code == 404, bare_org.text
        assert "SHAPE_SECRET" not in bare_org.text


def test_source_diagnostics_keeps_validated_scope_when_active_workspace_switches_mid_read(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_a = _create_workspace(client, "switch-a")
        client_a = _create_client(client, "switch-a")
        _seed_source_and_fetch_job(client, client_a, "SWITCH_A_SECRET")

        sandbox_b = _create_workspace(client, "switch-b")
        client_b = _create_client(client, "switch-b")
        _seed_source_and_fetch_job(client, client_b, "SWITCH_B_SECRET")
        assert client.post(f"/api/v1/workspaces/{sandbox_a}/activate").status_code == 200

        real_get_source_diagnostics = app_main.get_source_diagnostics

        def switch_then_read(db, **kwargs):
            activate_sandbox(db, sandbox_b)
            return real_get_source_diagnostics(db, **kwargs)

        monkeypatch.setattr(app_main, "get_source_diagnostics", switch_then_read)
        response = client.get(
            "/api/v1/intelligence/source-diagnostics",
            params={"scopeType": "client", "scopeId": client_a},
        )

        assert response.status_code == 200, response.text
        assert "SWITCH_A_SECRET" in response.text
        assert "SWITCH_B_SECRET" not in response.text
