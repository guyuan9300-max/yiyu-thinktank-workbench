from __future__ import annotations

import copy
from pathlib import Path

import pytest

from tests.test_meeting_publish_recovery_gate import _open, _receipt, _seed_publish_case
from tests.verified_workspace import bind_verified_organization_identity


def _published_counts(db, *, meeting_id: str, action_ids: list[str]) -> dict[str, int]:
    return {
        "tasks": int(
            db.scalar(
                "SELECT COUNT(*) FROM tasks "
                "WHERE source_type = 'meeting_action' AND source_id IN (?, ?)",
                tuple(action_ids),
            )
            or 0
        ),
        "evidence": int(
            db.scalar("SELECT COUNT(*) FROM evidence_refs WHERE meeting_id = ?", (meeting_id,))
            or 0
        ),
        "events": int(
            db.scalar(
                "SELECT COUNT(*) FROM event_line_activities "
                "WHERE source_type = 'meeting' AND source_id = ?",
                (meeting_id,),
            )
            or 0
        ),
        "growth": int(
            db.scalar(
                "SELECT COUNT(*) FROM growth_signal_events "
                "WHERE source_type = 'meeting_publish' AND source_id = ?",
                (meeting_id,),
            )
            or 0
        ),
        "audit": int(
            db.scalar(
                "SELECT COUNT(*) FROM activity_logs "
                "WHERE action = 'meeting.publish' AND entity_id = ?",
                (meeting_id,),
            )
            or 0
        ),
    }


def test_completed_receipt_covers_every_business_effect_and_replay_is_identical_after_restart(
    tmp_path: Path,
) -> None:
    """OPP-MP-001: 成功发布必须逐项留回执，重启后同一提交不得产生第二份结果。"""

    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        published = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert published.status_code == 200, published.text
        db = client.app.state.app_state.db
        first_receipt = copy.deepcopy(_receipt(db))
        event_line_ids = list(first_receipt["snapshot"]["event_line_ids"])
        expected_effects = {
            *(f"task:{action_id}" for action_id in action_ids),
            "evidence:dec_publish_recovery_1",
            "evidence:dec_publish_recovery_2",
            "meeting_authority_and_memory",
            "data_center_projection",
            "growth_projection",
            *(f"event_line:{event_line_id}" for event_line_id in event_line_ids),
            "audit_log",
            "workspace_refresh",
        }
        assert first_receipt["status"] == "completed"
        assert set(first_receipt["effects"]) == expected_effects
        assert all(
            effect.get("status") == "completed" and isinstance(effect.get("result"), dict)
            for effect in first_receipt["effects"].values()
        )
        for action_id in action_ids:
            task_id = str(first_receipt["effects"][f"task:{action_id}"]["result"]["task_id"])
            task_row = db.fetchone(
                "SELECT source_type, source_id FROM tasks WHERE id = ?",
                (task_id,),
            )
            assert task_row is not None
            assert (str(task_row["source_type"]), str(task_row["source_id"])) == (
                "meeting_action",
                action_id,
            )
        for index in (1, 2):
            decision_id = f"dec_publish_recovery_{index}"
            evidence_id = str(
                first_receipt["effects"][f"evidence:{decision_id}"]["result"]["evidence_id"]
            )
            assert db.fetchone("SELECT id FROM evidence_refs WHERE id = ?", (evidence_id,)) is not None
        for event_line_id in event_line_ids:
            activity_id = str(
                first_receipt["effects"][f"event_line:{event_line_id}"]["result"][
                    "activity_id"
                ]
            )
            assert (
                db.fetchone("SELECT id FROM event_line_activities WHERE id = ?", (activity_id,))
                is not None
            )
        first_counts = _published_counts(db, meeting_id=meeting_id, action_ids=action_ids)
        assert first_counts == {"tasks": 2, "evidence": 2, "events": 1, "growth": 1, "audit": 1}

    with _open(data_dir) as restarted:
        bind_verified_organization_identity(
            restarted,
            sandbox_id,
            organization_id="org_meeting_publish_recovery",
            user_id="user_meeting_publish_recovery",
            online=False,
        )
        replay = restarted.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert replay.status_code == 200, replay.text
        db = restarted.app.state.app_state.db
        assert _receipt(db) == first_receipt
        assert _published_counts(db, meeting_id=meeting_id, action_ids=action_ids) == first_counts


def test_growth_effect_receipt_identifies_the_exact_persisted_growth_result(tmp_path: Path) -> None:
    """OPP-MP-001B: 成长结果必须像任务/证据/事件一样能由回执精确反查。"""

    with _open(tmp_path / "candidate") as client:
        _sandbox_id, client_id, meeting_id, _action_ids = _seed_publish_case(client)
        published = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert published.status_code == 200, published.text
        db = client.app.state.app_state.db
        result = _receipt(db)["effects"]["growth_projection"]["result"]
        growth_event_id = str(result.get("growth_event_id") or "")
        assert growth_event_id
        row = db.fetchone(
            "SELECT source_type, source_id FROM growth_signal_events WHERE id = ?",
            (growth_event_id,),
        )
        assert row is not None
        assert (str(row["source_type"]), str(row["source_id"])) == (
            "meeting_publish",
            meeting_id,
        )


def test_data_center_projection_completion_has_no_hidden_meeting_writeback_failure(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """OPP-MP-001C: 投影回执为完成时，内部兼容写回不能只记警告后继续。"""

    with _open(tmp_path / "candidate") as client:
        _sandbox_id, client_id, meeting_id, _action_ids = _seed_publish_case(client)
        published = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert published.status_code == 200, published.text
        receipt = _receipt(client.app.state.app_state.db)
        assert receipt["effects"]["data_center_projection"]["status"] == "completed"
        assert not any(
            "legacy meeting writeback failed after DataCenterIngest" in record.getMessage()
            for record in caplog.records
        )


def test_wrong_client_and_different_active_organization_cannot_publish_meeting(
    tmp_path: Path,
) -> None:
    """OPP-MP-002: 客户路径和当前组织/沙箱必须同时属于会议。"""

    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        _sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        wrong_client = client.post(f"/api/v1/clients/client_other/meetings/{meeting_id}/publish")
        assert wrong_client.status_code == 404

        other_workspace = client.post(
            "/api/v1/workspaces",
            json={
                "kind": "organization",
                "name": "另一个组织",
                "cloudApiUrl": "https://meeting-publish-other.example.test",
            },
        )
        assert other_workspace.status_code == 200, other_workspace.text
        other_sandbox_id = str(other_workspace.json()["activeSandboxId"])
        bind_verified_organization_identity(
            client,
            other_sandbox_id,
            organization_id="org_meeting_publish_other",
            user_id="user_meeting_publish_other",
            online=False,
        )
        wrong_scope = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert wrong_scope.status_code in {404, 409}
        db = client.app.state.app_state.db
        assert _published_counts(db, meeting_id=meeting_id, action_ids=action_ids) == {
            "tasks": 0,
            "evidence": 0,
            "events": 0,
            "growth": 0,
            "audit": 0,
        }


def test_read_only_business_role_cannot_start_meeting_publish(tmp_path: Path) -> None:
    """OPP-MP-002B: 只读角色不能启动会改变任务、证据和成长记录的发布。"""

    with _open(tmp_path / "candidate") as client:
        sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id="org_meeting_publish_recovery",
            user_id="user_meeting_publish_viewer",
            primary_role="viewer",
            online=False,
        )
        blocked = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert blocked.status_code in {403, 409}
        db = client.app.state.app_state.db
        assert _published_counts(db, meeting_id=meeting_id, action_ids=action_ids) == {
            "tasks": 0,
            "evidence": 0,
            "events": 0,
            "growth": 0,
            "audit": 0,
        }


def test_retry_after_business_role_loses_publish_capability_stops_before_more_effects(
    tmp_path: Path,
) -> None:
    """OPP-MP-003: 中断后重试必须按当前业务角色重新核对发布能力。"""

    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        db.execute(
            f"""
            CREATE TRIGGER fail_second_action_before_role_change
            BEFORE UPDATE OF publish_status ON action_items
            WHEN NEW.id = '{action_ids[1]}' AND NEW.publish_status = 'published'
            BEGIN
                SELECT RAISE(ABORT, 'injected second action failure');
            END
            """
        )
        failed = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert failed.status_code == 500
        db.execute("DROP TRIGGER fail_second_action_before_role_change")

    with _open(data_dir) as restarted:
        bind_verified_organization_identity(
            restarted,
            sandbox_id,
            organization_id="org_meeting_publish_recovery",
            user_id="user_meeting_publish_recovery",
            primary_role="viewer",
            online=False,
        )
        blocked = restarted.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert blocked.status_code in {403, 409}
        db = restarted.app.state.app_state.db
        assert _published_counts(db, meeting_id=meeting_id, action_ids=action_ids) == {
            "tasks": 1,
            "evidence": 0,
            "events": 0,
            "growth": 0,
            "audit": 0,
        }


def test_retry_after_meeting_source_revision_changes_rejects_stale_plan(tmp_path: Path) -> None:
    """OPP-MP-004: 原文版本变化后，旧发布计划必须失效而不是继续补写。"""

    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        _sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        db.execute(
            f"""
            CREATE TRIGGER fail_second_action_before_source_change
            BEFORE UPDATE OF publish_status ON action_items
            WHEN NEW.id = '{action_ids[1]}' AND NEW.publish_status = 'published'
            BEGIN
                SELECT RAISE(ABORT, 'injected second action failure');
            END
            """
        )
        failed = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert failed.status_code == 500
        db.execute("DROP TRIGGER fail_second_action_before_source_change")

        changed = client.post(
            f"/api/v1/clients/{client_id}/meetings/{meeting_id}/ingest",
            json={
                "transcriptText": "这是更新后的会议原文，旧行动项已经不再代表当前会议版本。",
                "notes": "要求重新抽取并重新确认。",
            },
        )
        assert changed.status_code == 200, changed.text
        stale_retry = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert stale_retry.status_code == 409
        assert _published_counts(db, meeting_id=meeting_id, action_ids=action_ids) == {
            "tasks": 1,
            "evidence": 0,
            "events": 0,
            "growth": 0,
            "audit": 0,
        }


def test_effect_and_receipt_write_roll_back_together_then_resume_once_after_restart(
    tmp_path: Path,
) -> None:
    """OPP-MP-005: 本地结果与回执同事务失败时必须一起回滚，续跑后只写一次。"""

    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        db.execute(
            """
            CREATE TRIGGER fail_audit_effect_receipt_once
            BEFORE UPDATE ON settings
            WHEN NEW.key LIKE 'operation_receipt:meeting_publish:%'
             AND instr(NEW.value, '"audit_log"') > 0
             AND instr(OLD.value, '"audit_log"') = 0
            BEGIN
                SELECT RAISE(ABORT, 'injected audit receipt failure');
            END
            """
        )
        failed = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert failed.status_code == 500
        assert _published_counts(db, meeting_id=meeting_id, action_ids=action_ids)["audit"] == 0
        assert "audit_log" not in _receipt(db)["effects"]
        db.execute("DROP TRIGGER fail_audit_effect_receipt_once")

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
        assert _published_counts(db, meeting_id=meeting_id, action_ids=action_ids)["audit"] == 1


def test_reextract_after_completed_publish_requires_explicit_retract_or_supersede(
    tmp_path: Path,
) -> None:
    """OPP-MP-006: 重新抽取形成新版本时，不能在旧结果仍有效的情况下静默二次发布。"""

    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        _sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        first = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert first.status_code == 200, first.text
        db = client.app.state.app_state.db
        assert _published_counts(db, meeting_id=meeting_id, action_ids=action_ids)["tasks"] == 2

        ingested = client.post(
            f"/api/v1/clients/{client_id}/meetings/{meeting_id}/ingest",
            json={
                "transcriptText": "决定：采用新版方案。\n行动项：新版负责人完成新版行动。",
                "notes": "旧版行动不再有效。",
            },
        )
        assert ingested.status_code == 200, ingested.text
        extracted = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/extract")
        assert extracted.status_code == 200, extracted.text
        resolved = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/resolve")
        assert resolved.status_code == 200, resolved.text
        republish = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert republish.status_code == 409
