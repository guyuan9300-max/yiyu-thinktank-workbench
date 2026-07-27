from __future__ import annotations

import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.db import Database  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.sandbox_registry import ensure_organization_sandbox_for_session  # noqa: E402
from verified_workspace import bind_verified_organization_identity  # noqa: E402


BASE_URL = "http://127.0.0.1:47830"


def make_client(tmp_path: Path) -> TestClient:
    client = TestClient(create_app(tmp_path / "data"))
    client.__enter__()
    return client


def activate_org(client: TestClient, organization_id: str, token: str) -> str:
    state = client.app.state.app_state
    workspace = ensure_organization_sandbox_for_session(
        state.db,
        organization_id=organization_id,
        organization_name=f"组织 {organization_id}",
        cloud_api_url=BASE_URL,
        cloud_instance_id="cloud_scope_contract",
        defer_local_draft_migration=True,
    )
    bind_verified_organization_identity(
        client,
        workspace.id,
        organization_id=organization_id,
        organization_name=f"组织 {organization_id}",
        cloud_instance_id="cloud_scope_contract",
        user_id=f"user_{organization_id}",
        access_token=token,
    )
    state.cloud_api_url = BASE_URL
    return workspace.id


def org_model_payload(organization_id: str) -> dict[str, object]:
    return {
        "organization": {
            "organizationId": organization_id,
            "name": f"组织 {organization_id}",
            "annualGoal": f"{organization_id} 的年度目标",
            "annualStrategyYear": "2026",
            "annualStrategy": f"{organization_id} 的独立战略",
            "quarterPlans": [],
            "quarterlyFocus": [f"{organization_id} 的重点"],
            "leaderUserId": f"user_{organization_id}",
            "leaderName": "负责人",
            "introDocument": None,
            "managementUserIds": [],
            "updatedAt": "2026-07-20T00:00:00Z",
        },
        "departments": [],
        "roles": [],
        "bindings": [],
        "reportingLines": [],
        "taskControlRules": [],
        "roleProcessTemplates": [],
        "focusItems": [],
        "departmentPlans": [],
        "updatedAt": "2026-07-20T00:00:00Z",
    }


def seed_task(client: TestClient, sandbox_id: str, organization_id: str, title: str) -> None:
    state = client.app.state.app_state
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    list_id = f"list_{organization_id}"
    state.db.execute(
        """
        INSERT INTO task_lists(
            id, sandbox_id, organization_id, name, color, is_default, scope
        ) VALUES(?, ?, ?, '组织 DNA 测试', '#2563eb', 1, 'org')
        """,
        (list_id, sandbox_id, organization_id),
    )
    state.db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority,
            list_id, creator_id, owner_id, owner_name, progress_status, ddl,
            source_type, tags_json, current_blocker, next_action, recent_decision,
            created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, 'todo', 'high', ?, ?, ?, '负责人', 'doing', '',
                 'manual', '[]', '', ?, ?, ?, ?)
        """,
        (
            f"task_{organization_id}",
            sandbox_id,
            organization_id,
            title,
            f"这是只属于 {organization_id} 的完整任务背景，不得被另一个组织读取。",
            list_id,
            f"user_{organization_id}",
            f"user_{organization_id}",
            f"执行 {organization_id} 的下一步",
            f"保留 {organization_id} 的决策边界",
            timestamp,
            timestamp,
        ),
    )


def insert_legacy_unscoped_item(db: Database) -> None:
    timestamp = "2026-07-20T00:00:00Z"
    db.execute(
        """
        INSERT INTO organization_dna_v2_items(
            id, module_kind, title, content_markdown, summary, status, evidence_level,
            source_type, source_id, source_label, observed_at, last_seen_at,
            confidence_score, created_at, updated_at
        ) VALUES(
            'legacy_unscoped', 'stable_dna', '旧数据不得猜归属', '# 旧数据', '',
            'confirmed', 'internal', 'legacy', 'legacy', 'legacy', ?, ?, 99, ?, ?
        )
        """,
        (timestamp, timestamp, timestamp, timestamp),
    )


def test_organization_dna_refresh_and_read_are_strictly_tenant_scoped(tmp_path: Path, monkeypatch) -> None:
    client = make_client(tmp_path)
    state = client.app.state.app_state

    def fake_request(method: str, url: str, headers=None, **kwargs):
        assert method.upper() == "GET"
        assert url.endswith("/api/v1/settings/org-model/profile")
        token = str((headers or {}).get("Authorization") or "").removeprefix("Bearer ")
        organization_id = {"token_a": "org_a", "token_b": "org_b"}[token]
        return httpx.Response(200, json=org_model_payload(organization_id))

    monkeypatch.setattr(app_main.httpx, "request", fake_request)

    sandbox_a = activate_org(client, "org_a", "token_a")
    seed_task(client, sandbox_a, "org_a", "只属于甲组织的任务")
    refreshed_a = client.post(
        "/api/v1/digital-assets/organization-dna/refresh",
        json={"triggerSource": "scope-contract-a"},
    )
    assert refreshed_a.status_code == 200, refreshed_a.text
    assert refreshed_a.json()["status"] == "completed"
    snapshot_a = client.get("/api/v1/digital-assets/organization-dna").json()
    text_a = "\n".join(item["contentMarkdown"] for item in snapshot_a["evolvingItems"])
    assert "只属于甲组织的任务" in text_a

    insert_legacy_unscoped_item(state.db)
    sandbox_b = activate_org(client, "org_b", "token_b")
    seed_task(client, sandbox_b, "org_b", "只属于乙组织的任务")

    before_refresh_b = client.get("/api/v1/digital-assets/organization-dna")
    assert before_refresh_b.status_code == 200, before_refresh_b.text
    assert before_refresh_b.json()["stableItems"] == []
    assert before_refresh_b.json()["evolvingItems"] == []

    refreshed_b = client.post(
        "/api/v1/digital-assets/organization-dna/refresh",
        json={"triggerSource": "scope-contract-b"},
    )
    assert refreshed_b.status_code == 200, refreshed_b.text
    assert refreshed_b.json()["status"] == "completed"
    snapshot_b = client.get("/api/v1/digital-assets/organization-dna").json()
    text_b = "\n".join(item["contentMarkdown"] for item in snapshot_b["evolvingItems"])
    assert "只属于乙组织的任务" in text_b
    assert "只属于甲组织的任务" not in text_b
    assert "旧数据不得猜归属" not in "\n".join(
        item["title"] for key in ("stableItems", "evolvingItems", "gapItems", "riskItems")
        for item in snapshot_b[key]
    )

    item_scopes = {
        (str(row["sandbox_id"]), str(row["organization_id"]))
        for row in state.db.fetchall(
            "SELECT DISTINCT sandbox_id, organization_id FROM organization_dna_v2_items WHERE id != 'legacy_unscoped'"
        )
    }
    assert item_scopes == {(sandbox_a, "org_a"), (sandbox_b, "org_b")}
    assert {
        (str(row["sandbox_id"]), str(row["organization_id"]))
        for row in state.db.fetchall("SELECT DISTINCT sandbox_id, organization_id FROM organization_dna_refresh_runs")
    } == {(sandbox_a, "org_a"), (sandbox_b, "org_b")}
    assert {
        (str(row["sandbox_id"]), str(row["organization_id"]))
        for row in state.db.fetchall("SELECT DISTINCT sandbox_id, organization_id FROM organization_dna_refresh_events")
    } == {(sandbox_a, "org_a"), (sandbox_b, "org_b")}


def test_legacy_org_dna_rows_gain_scope_columns_but_remain_quarantined(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-org-dna.db"
    current = Database(db_path)
    current.conn.close()
    with closing(sqlite3.connect(db_path)) as conn, conn:
        for table_name in (
            "organization_dna_v2_items",
            "organization_dna_refresh_runs",
            "organization_dna_refresh_events",
        ):
            conn.execute(f"ALTER TABLE {table_name} RENAME TO {table_name}_current")
        conn.executescript(
            """
            CREATE TABLE organization_dna_v2_items AS
                SELECT id, module_kind, title, content_markdown, summary, status,
                       evidence_level, source_type, source_id, source_label, observed_at,
                       source_created_at, last_seen_at, valid_until, confidence_score,
                       created_at, updated_at
                FROM organization_dna_v2_items_current WHERE 0;
            CREATE TABLE organization_dna_refresh_runs AS
                SELECT id, job_type, status, trigger_source, total_items, processed_items,
                       error, created_at, started_at, finished_at, updated_at
                FROM organization_dna_refresh_runs_current WHERE 0;
            CREATE TABLE organization_dna_refresh_events AS
                SELECT id, run_id, level, message, detail_json, created_at
                FROM organization_dna_refresh_events_current WHERE 0;
            INSERT INTO organization_dna_v2_items VALUES(
                'legacy-item', 'stable_dna', '历史 DNA', '# 历史 DNA', '', 'confirmed',
                'internal', 'legacy', 'legacy-source', '历史来源', '2026-07-01T00:00:00Z',
                NULL, '2026-07-01T00:00:00Z', NULL, 80,
                '2026-07-01T00:00:00Z', '2026-07-01T00:00:00Z'
            );
            DROP TABLE organization_dna_v2_items_current;
            DROP TABLE organization_dna_refresh_events_current;
            DROP TABLE organization_dna_refresh_runs_current;
            """
        )

    migrated = Database(db_path)
    try:
        for table_name in (
            "organization_dna_v2_items",
            "organization_dna_refresh_runs",
            "organization_dna_refresh_events",
        ):
            columns = {
                str(row["name"])
                for row in migrated.conn.execute(f"PRAGMA table_info({table_name})")
            }
            assert {"sandbox_id", "organization_id"}.issubset(columns)
        legacy = migrated.conn.execute(
            "SELECT sandbox_id, organization_id, title FROM organization_dna_v2_items WHERE id = 'legacy-item'"
        ).fetchone()
        assert tuple(legacy) == ("", "", "历史 DNA")
    finally:
        migrated.conn.close()
