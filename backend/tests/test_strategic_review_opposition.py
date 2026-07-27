from __future__ import annotations

import json
from pathlib import Path

import pytest

import app.main as main_module
from app.services.memory_foundation import record_weekly_review_writeback
from app.services.sandbox_registry import (
    activate_sandbox,
    ensure_organization_sandbox_for_session,
    get_active_sandbox,
    set_sandbox_setting,
)
from tests.test_strategic_review_legacy_intent_recovery import (
    _create_client,
    _create_task,
    _open_desktop,
    _review_payload,
    real_cloud,
)
from tests.verified_workspace import bind_verified_organization_identity


def _create_event_line(client, client_id: str, name: str) -> str:
    response = client.post(
        "/api/v1/event-lines",
        json={
            "name": name,
            "kind": "project_line",
            "primaryClientId": client_id,
            "summary": f"{name} 的独立事实范围。",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def test_weekly_review_memory_writeback_is_tenant_bound_and_rejects_cross_client_snapshot(
    tmp_path: Path,
    real_cloud: dict[str, str],
) -> None:
    client = _open_desktop(tmp_path, real_cloud)
    try:
        db = client.app.state.app_state.db
        home_workspace = get_active_sandbox(db)
        home_sandbox_id = home_workspace.id
        home_organization_id = home_workspace.organizationId or ""

        client_a = _create_client(client, "周复盘权威客户甲")
        line_a = _create_event_line(client, client_a, "周复盘权威事件线甲")
        task_id = _create_task(
            client,
            client_id=client_a,
            event_line_id=line_a,
            title="完成客户甲的真实推进",
        )
        submitted = client.post("/api/v1/reviews/weekly", json=_review_payload("2026-W21", task_id))
        assert submitted.status_code == 200, submitted.text

        review_row = db.fetchone(
            "SELECT id FROM weekly_reviews WHERE week_label = ? ORDER BY updated_at DESC LIMIT 1",
            ("2026-W21",),
        )
        assert review_row is not None
        review_id = str(review_row["id"])
        facts = db.fetchall(
            "SELECT sandbox_id, organization_id, scope_type, scope_id FROM memory_facts "
            "WHERE source_type = 'weekly_review' AND source_id LIKE ?",
            (f"{review_id}:%",),
        )
        assert facts
        assert {
            (str(row["sandbox_id"] or ""), str(row["organization_id"] or ""))
            for row in facts
        } == {(home_sandbox_id, home_organization_id)}

        client_b = _create_client(client, "周复盘隔离客户乙")
        line_b = _create_event_line(client, client_b, "周复盘隔离事件线乙")
        entry = db.fetchone(
            "SELECT id, task_snapshot_json FROM weekly_review_task_entries WHERE review_id = ?",
            (review_id,),
        )
        assert entry is not None
        corrupted_snapshot = json.loads(str(entry["task_snapshot_json"]))
        corrupted_snapshot["clientId"] = client_b
        corrupted_snapshot["eventLineId"] = line_b
        db.execute(
            "UPDATE weekly_review_task_entries SET task_snapshot_json = ? WHERE id = ?",
            (json.dumps(corrupted_snapshot, ensure_ascii=False), str(entry["id"])),
        )
        before_foreign = int(
            db.scalar(
                "SELECT COUNT(1) FROM memory_facts WHERE source_type = 'weekly_review' "
                "AND scope_id IN (?, ?)",
                (client_b, line_b),
            )
        )
        with pytest.raises(RuntimeError, match="weekly_review_memory_scope_mismatch"):
            db.run_in_transaction(lambda _conn: record_weekly_review_writeback(db, review_id=review_id))
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM memory_facts WHERE source_type = 'weekly_review' "
                "AND scope_id IN (?, ?)",
                (client_b, line_b),
            )
        ) == before_foreign
    finally:
        client.__exit__(None, None, None)


def test_meeting_apply_rejects_foreign_workspace_event_line_before_any_authority_changes(
    tmp_path: Path,
    real_cloud: dict[str, str],
) -> None:
    client = _open_desktop(tmp_path, real_cloud)
    try:
        db = client.app.state.app_state.db
        client_id = _create_client(client, "战略回填隔离客户甲")
        home_workspace_id = get_active_sandbox(db).id

        confirmed = client.post(
            f"/api/v1/clients/{client_id}/strategic-cockpit/confirm",
            json={"weekSummary": "隔离测试初始快照"},
        )
        assert confirmed.status_code == 200, confirmed.text
        pack = client.post(f"/api/v1/clients/{client_id}/strategic-cockpit/meeting-pack")
        assert pack.status_code == 200, pack.text
        meeting_id = str(pack.json()["meeting"]["id"])
        assert client.post(
            f"/api/v1/clients/{client_id}/meetings/{meeting_id}/ingest",
            json={"transcriptText": "决定：推进客户甲。\n行动项：补齐客户甲材料。"},
        ).status_code == 200
        assert client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/extract").status_code == 200

        foreign = ensure_organization_sandbox_for_session(
            db,
            organization_id="org_strategic_opposition_foreign",
            organization_name="战略隔离组织乙",
            cloud_api_url="https://foreign.invalid",
            cloud_instance_id="cli_strategic_opposition_foreign",
        )
        activate_sandbox(db, foreign.id)
        bind_verified_organization_identity(
            client,
            foreign.id,
            organization_id="org_strategic_opposition_foreign",
            user_id="foreign_admin",
            primary_role="admin",
            online=False,
        )
        foreign_client = _create_client(client, "战略隔离客户乙")
        foreign_line = _create_event_line(client, foreign_client, "不得被客户甲污染的事件线")
        activate_sandbox(db, home_workspace_id)
        bind_verified_organization_identity(
            client,
            home_workspace_id,
            organization_id=real_cloud["organization_id"],
            organization_name=real_cloud["organization_name"],
            cloud_instance_id=real_cloud["cloud_instance_id"],
            user_id=real_cloud["user_id"],
            full_name=real_cloud["user_name"],
            access_token=real_cloud["token"],
            primary_role="admin",
            online=True,
        )

        poison_task = _create_task(
            client,
            client_id=client_id,
            event_line_id=_create_event_line(client, client_id, "客户甲正常事件线"),
            title="遗留错误关联模拟",
        )
        db.execute(
            "UPDATE tasks SET source_type = 'meeting', source_id = ?, event_line_id = ? WHERE id = ?",
            (meeting_id, foreign_line, poison_task),
        )
        before_snapshot = db.fetchone(
            "SELECT week_summary, updated_at FROM strategic_cockpit_snapshots WHERE client_id = ?",
            (client_id,),
        )
        before_foreign_facts = int(
            db.scalar("SELECT COUNT(1) FROM memory_facts WHERE scope_type = 'event_line' AND scope_id = ?", (foreign_line,))
        )

        applied = client.post(
            f"/api/v1/clients/{client_id}/strategic-cockpit/meeting-pack/{meeting_id}/apply"
        )
        assert applied.status_code == 500
        after_snapshot = db.fetchone(
            "SELECT week_summary, updated_at FROM strategic_cockpit_snapshots WHERE client_id = ?",
            (client_id,),
        )
        assert dict(after_snapshot) == dict(before_snapshot)
        meeting_row = db.fetchone("SELECT stage FROM meetings WHERE id = ?", (meeting_id,))
        assert meeting_row is not None
        assert str(meeting_row["stage"]) == "extracted"
        assert int(
            db.scalar("SELECT COUNT(1) FROM memory_facts WHERE scope_type = 'event_line' AND scope_id = ?", (foreign_line,))
        ) == before_foreign_facts
    finally:
        client.__exit__(None, None, None)


def test_weekly_review_analysis_failure_never_settles_and_retry_converges(
    tmp_path: Path,
    real_cloud: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _open_desktop(tmp_path, real_cloud)
    try:
        db = client.app.state.app_state.db
        # Force the local authoritative route so the test controls the whole chain.
        set_sandbox_setting(db, get_active_sandbox(db).id, "cloud_access_token", "")
        client_id = _create_client(client, "周复盘失败收敛客户")
        line_id = _create_event_line(client, client_id, "周复盘失败收敛事件线")
        task_id = _create_task(client, client_id=client_id, event_line_id=line_id, title="失败重试事实任务")

        original_builder = main_module.build_weekly_review_analysis

        def fail_analysis(*_args, **_kwargs):
            raise RuntimeError("injected weekly analysis failure")

        monkeypatch.setattr(main_module, "build_weekly_review_analysis", fail_analysis)
        failed = client.post("/api/v1/reviews/weekly", json=_review_payload("2026-W22", task_id))
        assert failed.status_code == 503
        assert failed.json()["detail"]["code"] == "weekly_review_analysis_pending"
        review_row = db.fetchone(
            "SELECT id FROM weekly_reviews WHERE week_label = ? ORDER BY updated_at DESC LIMIT 1",
            ("2026-W22",),
        )
        assert review_row is None
        draft_row = db.fetchone(
            "SELECT payload_json FROM weekly_review_drafts WHERE week_label = ?",
            ("2026-W22",),
        )
        assert draft_row is not None
        assert json.loads(str(draft_row["payload_json"]))["taskEntries"][0]["taskId"] == task_id
        assert int(db.scalar("SELECT COUNT(1) FROM weekly_review_versions WHERE week_label = ?", ("2026-W22",))) == 0
        assert int(db.scalar("SELECT COUNT(1) FROM data_center_ingest_outbox WHERE job_type = 'weekly_review'")) == 0
        assert int(
            db.scalar("SELECT COUNT(1) FROM memory_facts WHERE source_type = 'weekly_review'")
        ) == 0
        assert int(
            db.scalar("SELECT COUNT(1) FROM data_center_ingest_events WHERE source_type = 'weekly_review'")
        ) == 0

        monkeypatch.setattr(main_module, "build_weekly_review_analysis", original_builder)
        retried = client.post("/api/v1/reviews/weekly", json=_review_payload("2026-W22", task_id))
        assert retried.status_code == 200, retried.text
        payload = retried.json()
        assert payload["workAnalysis"] is not None
        assert payload["workAnalysis"]["eventLineSummaries"]
        review_id = str(payload["currentReview"]["id"])
        assert db.fetchone("SELECT 1 FROM weekly_review_drafts WHERE week_label = ?", ("2026-W22",)) is None
        assert int(
            db.scalar("SELECT COUNT(1) FROM memory_facts WHERE source_type = 'weekly_review' AND source_id LIKE ?", (f"{review_id}:%",))
        ) > 0
    finally:
        client.__exit__(None, None, None)
