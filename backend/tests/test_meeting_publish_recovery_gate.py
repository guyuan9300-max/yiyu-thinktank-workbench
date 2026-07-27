from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402
from app.services import meeting_publish_operation as publish_operation_module  # noqa: E402
from app.services.meeting_publish_operation import (  # noqa: E402
    apply_meeting_publish_effect_once,
    begin_or_resume_meeting_publish,
    build_meeting_publish_plan,
)
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def _open(data_dir: Path) -> TestClient:
    return TestClient(create_app(data_dir), raise_server_exceptions=False)


def _seed_publish_case(client: TestClient) -> tuple[str, str, str, list[str]]:
    workspace = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": "会议发布恢复测试",
            "cloudApiUrl": "https://meeting-publish.example.test",
        },
    )
    assert workspace.status_code == 200, workspace.text
    sandbox_id = str(workspace.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id="org_meeting_publish_recovery",
        user_id="user_meeting_publish_recovery",
        online=False,
    )
    created_client = client.post(
        "/api/v1/clients",
        json={
            "name": "会议发布恢复客户",
            "alias": "",
            "domain": "恢复测试",
            "type": "公益组织",
            "intro": "只验证测试库发布恢复",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert created_client.status_code == 200, created_client.text
    client_id = str(created_client.json()["id"])
    event_line = client.post(
        "/api/v1/event-lines",
        json={
            "name": "会议发布恢复事件线",
            "kind": "project_line",
            "primaryClientId": client_id,
            "visibilityScope": "project_public",
        },
    )
    assert event_line.status_code == 200, event_line.text
    event_line_id = str(event_line.json()["id"])
    meeting = client.post(
        f"/api/v1/clients/{client_id}/meetings",
        json={"title": "战略周会 · 恢复测试"},
    )
    assert meeting.status_code == 200, meeting.text
    meeting_id = str(meeting.json()["meeting"]["id"])

    db = client.app.state.app_state.db
    db.execute("DELETE FROM action_items WHERE meeting_id = ?", (meeting_id,))
    db.execute("DELETE FROM decisions WHERE meeting_id = ?", (meeting_id,))
    action_ids = ["act_publish_recovery_1", "act_publish_recovery_2"]
    for index, action_id in enumerate(action_ids, start=1):
        db.execute(
            """
            INSERT INTO action_items(
                id, meeting_id, title, owner_name, due_date,
                confidence, publish_status, created_at
            ) VALUES(?, ?, ?, ?, ?, 0.9, 'draft', ?)
            """,
            (action_id, meeting_id, f"恢复行动{index}", "测试负责人", "本周", f"2026-07-20T00:00:0{index}Z"),
        )
        db.execute(
            "INSERT INTO decisions(id, meeting_id, summary, created_at) VALUES(?, ?, ?, ?)",
            (f"dec_publish_recovery_{index}", meeting_id, f"恢复决策{index}", f"2026-07-20T00:01:0{index}Z"),
        )
    db.execute("UPDATE meetings SET stage = 'resolved' WHERE id = ?", (meeting_id,))
    return sandbox_id, client_id, meeting_id, action_ids


def _receipt(db) -> dict:
    rows = db.fetchall(
        "SELECT value FROM settings WHERE key LIKE 'operation_receipt:meeting_publish:%'"
    )
    assert len(rows) == 1
    return json.loads(str(rows[0]["value"]))


def _plan(db, *, sandbox_id: str, client_id: str, meeting_id: str):
    meeting = db.fetchone("SELECT title FROM meetings WHERE id = ?", (meeting_id,))
    action_rows = [
        dict(row)
        for row in db.fetchall(
            "SELECT * FROM action_items WHERE meeting_id = ? ORDER BY created_at ASC, id ASC",
            (meeting_id,),
        )
    ]
    decision_rows = [
        dict(row)
        for row in db.fetchall(
            "SELECT * FROM decisions WHERE meeting_id = ? ORDER BY created_at ASC, id ASC",
            (meeting_id,),
        )
    ]
    event_line_ids = [
        str(row["id"])
        for row in db.fetchall(
            "SELECT id FROM event_lines WHERE primary_client_id = ? ORDER BY id ASC",
            (client_id,),
        )
    ]
    return build_meeting_publish_plan(
        sandbox_id=sandbox_id,
        organization_id="org_meeting_publish_recovery",
        client_id=client_id,
        meeting_id=meeting_id,
        meeting_title=str(meeting["title"]),
        action_items=action_rows,
        decisions=decision_rows,
        event_line_ids=event_line_ids,
    )


def test_mid_action_failure_resumes_after_restart_without_duplicate_tasks(tmp_path: Path) -> None:
    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        db.execute(
            f"""
            CREATE TRIGGER fail_second_meeting_action_publish
            BEFORE UPDATE OF publish_status ON action_items
            WHEN NEW.id = '{action_ids[1]}' AND NEW.publish_status = 'published'
            BEGIN
                SELECT RAISE(ABORT, 'injected second action failure');
            END
            """
        )

        failed = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert failed.status_code == 500
        assert db.scalar(
            "SELECT COUNT(*) FROM tasks WHERE source_type = 'meeting_action' AND source_id IN (?, ?)",
            tuple(action_ids),
        ) == 1
        assert _receipt(db)["status"] == "failed"
        db.execute("DROP TRIGGER fail_second_meeting_action_publish")

    with _open(data_dir) as restarted:
        bind_verified_organization_identity(
            restarted,
            sandbox_id,
            organization_id="org_meeting_publish_recovery",
            user_id="user_meeting_publish_recovery",
            online=False,
        )
        resumed = restarted.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert resumed.status_code == 200, resumed.text
        db = restarted.app.state.app_state.db
        assert db.scalar(
            "SELECT COUNT(*) FROM tasks WHERE source_type = 'meeting_action' AND source_id IN (?, ?)",
            tuple(action_ids),
        ) == 2
        assert db.scalar(
            "SELECT COUNT(*) FROM action_items WHERE meeting_id = ? AND publish_status = 'published'",
            (meeting_id,),
        ) == 2
        assert _receipt(db)["status"] == "completed"

        replay = restarted.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert replay.status_code == 200, replay.text
        assert db.scalar(
            "SELECT COUNT(*) FROM tasks WHERE source_type = 'meeting_action' AND source_id IN (?, ?)",
            tuple(action_ids),
        ) == 2


def test_final_receipt_failure_replays_without_duplicate_evidence_event_or_growth(tmp_path: Path) -> None:
    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        db.execute(
            """
            CREATE TRIGGER fail_meeting_publish_audit
            BEFORE INSERT ON activity_logs
            WHEN NEW.action = 'meeting.publish'
            BEGIN
                SELECT RAISE(ABORT, 'injected final publish audit failure');
            END
            """
        )

        failed = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert failed.status_code == 500
        assert db.scalar(
            "SELECT COUNT(*) FROM tasks WHERE source_type = 'meeting_action' AND source_id IN (?, ?)",
            tuple(action_ids),
        ) == 2
        assert db.scalar("SELECT COUNT(*) FROM evidence_refs WHERE meeting_id = ?", (meeting_id,)) == 2
        assert db.scalar(
            "SELECT COUNT(*) FROM event_line_activities WHERE source_type = 'meeting' AND source_id = ?",
            (meeting_id,),
        ) == 1
        assert db.scalar(
            "SELECT COUNT(*) FROM growth_signal_events WHERE source_type = 'meeting_publish' AND source_id = ?",
            (meeting_id,),
        ) == 1
        assert _receipt(db)["status"] == "failed"
        db.execute("DROP TRIGGER fail_meeting_publish_audit")

    with _open(data_dir) as restarted:
        bind_verified_organization_identity(
            restarted,
            sandbox_id,
            organization_id="org_meeting_publish_recovery",
            user_id="user_meeting_publish_recovery",
            online=False,
        )
        resumed = restarted.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert resumed.status_code == 200, resumed.text
        db = restarted.app.state.app_state.db
        assert db.scalar("SELECT COUNT(*) FROM evidence_refs WHERE meeting_id = ?", (meeting_id,)) == 2
        assert db.scalar(
            "SELECT COUNT(*) FROM event_line_activities WHERE source_type = 'meeting' AND source_id = ?",
            (meeting_id,),
        ) == 1
        assert db.scalar(
            "SELECT COUNT(*) FROM growth_signal_events WHERE source_type = 'meeting_publish' AND source_id = ?",
            (meeting_id,),
        ) == 1
        assert _receipt(db)["status"] == "completed"


def test_active_lease_and_fencing_prevent_parallel_publish_then_expired_lease_resumes(tmp_path: Path) -> None:
    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        plan = _plan(db, sandbox_id=sandbox_id, client_id=client_id, meeting_id=meeting_id)
        first_execution = begin_or_resume_meeting_publish(db, plan, owner_id="publish_owner_a")

        blocked = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert blocked.status_code == 409
        assert db.scalar(
            "SELECT COUNT(*) FROM tasks WHERE source_type = 'meeting_action' AND source_id IN (?, ?)",
            tuple(action_ids),
        ) == 0

        receipt = _receipt(db)
        receipt["lease"]["expires_at"] = "2000-01-01T00:00:00+00:00"
        db.set_setting(plan.receipt_key, json.dumps(receipt, ensure_ascii=False, sort_keys=True))
        second_execution = begin_or_resume_meeting_publish(db, plan, owner_id="publish_owner_b")
        assert second_execution.fencing_token > first_execution.fencing_token

        callback_called = False

        def stale_callback() -> dict:
            nonlocal callback_called
            callback_called = True
            return {}

        with pytest.raises(RuntimeError, match="meeting_publish_fence_lost"):
            apply_meeting_publish_effect_once(
                db,
                first_execution,
                effect_key="stale_effect",
                callback=stale_callback,
            )
        assert callback_called is False

        receipt = _receipt(db)
        receipt["lease"]["expires_at"] = "2000-01-01T00:00:00+00:00"
        db.set_setting(plan.receipt_key, json.dumps(receipt, ensure_ascii=False, sort_keys=True))
        resumed = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert resumed.status_code == 200, resumed.text
        receipt = _receipt(db)
        assert receipt["status"] == "completed"
        assert int(receipt["lease"]["fencing_token"]) > second_execution.fencing_token


def test_legacy_partial_publish_without_receipt_fails_closed(tmp_path: Path) -> None:
    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        _sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        db.execute(
            "UPDATE action_items SET publish_status = 'published' WHERE id = ?",
            (action_ids[0],),
        )

        blocked = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert blocked.status_code == 409
        assert "缺少可核对回执" in blocked.text
        assert db.scalar("SELECT COUNT(*) FROM evidence_refs WHERE meeting_id = ?", (meeting_id,)) == 0
        assert db.scalar(
            "SELECT COUNT(*) FROM tasks WHERE source_type = 'meeting_action' AND source_id IN (?, ?)",
            tuple(action_ids),
        ) == 0


def test_settings_bridge_is_scope_partitioned_size_bounded_and_capacity_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        first_plan = _plan(db, sandbox_id=sandbox_id, client_id=client_id, meeting_id=meeting_id)
        key_parts = first_plan.receipt_key.removeprefix(
            "operation_receipt:meeting_publish:"
        ).split(":")
        assert len(key_parts) == 5

        other_scope_plan = build_meeting_publish_plan(
            sandbox_id=f"{sandbox_id}_other",
            organization_id="org_meeting_publish_recovery",
            client_id=client_id,
            meeting_id=meeting_id,
            meeting_title=str(first_plan.snapshot["meeting_title"]),
            action_items=list(first_plan.snapshot["action_items"]),
            decisions=list(first_plan.snapshot["decisions"]),
            event_line_ids=list(first_plan.snapshot["event_line_ids"]),
        )
        assert other_scope_plan.receipt_key != first_plan.receipt_key

        with pytest.raises(ValueError, match="meeting_publish_snapshot_too_large"):
            build_meeting_publish_plan(
                sandbox_id=sandbox_id,
                organization_id="org_meeting_publish_recovery",
                client_id=client_id,
                meeting_id=meeting_id,
                meeting_title="超大会议",
                action_items=[{"id": "act_huge", "title": "大" * 60_000}],
                decisions=[],
                event_line_ids=[],
            )

        begin_or_resume_meeting_publish(db, first_plan, owner_id="retention_owner")
        first_receipt = _receipt(db)
        first_receipt["status"] = "completed"
        first_receipt["completed_at"] = "2000-01-01T00:00:00+00:00"
        db.set_setting(
            first_plan.receipt_key,
            json.dumps(first_receipt, ensure_ascii=False, sort_keys=True),
        )
        monkeypatch.setattr(publish_operation_module, "_MAX_BRIDGE_RECEIPTS", 1)

        second_plan = build_meeting_publish_plan(
            sandbox_id=sandbox_id,
            organization_id="org_meeting_publish_recovery",
            client_id=client_id,
            meeting_id=meeting_id,
            meeting_title="战略周会 · 恢复测试 · 第二版",
            action_items=list(first_plan.snapshot["action_items"]),
            decisions=list(first_plan.snapshot["decisions"]),
            event_line_ids=list(first_plan.snapshot["event_line_ids"]),
        )
        begin_or_resume_meeting_publish(db, second_plan, owner_id="second_owner")
        assert db.get_setting(first_plan.receipt_key, "") == ""

        capacity_blocked = client.post(
            f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish"
        )
        assert capacity_blocked.status_code == 503
        assert "临时恢复通道已达到安全容量上限" in capacity_blocked.text
        assert db.scalar(
            "SELECT COUNT(*) FROM tasks WHERE source_type = 'meeting_action' AND source_id IN (?, ?)",
            tuple(action_ids),
        ) == 0

        third_plan = build_meeting_publish_plan(
            sandbox_id=sandbox_id,
            organization_id="org_meeting_publish_recovery",
            client_id=client_id,
            meeting_id=meeting_id,
            meeting_title="战略周会 · 恢复测试 · 第三版",
            action_items=list(first_plan.snapshot["action_items"]),
            decisions=list(first_plan.snapshot["decisions"]),
            event_line_ids=list(first_plan.snapshot["event_line_ids"]),
        )
        with pytest.raises(RuntimeError, match="meeting_publish_bridge_capacity_exceeded"):
            begin_or_resume_meeting_publish(db, third_plan, owner_id="third_owner")
