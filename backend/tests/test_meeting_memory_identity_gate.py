from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402
from app.services.memory_foundation import (  # noqa: E402
    record_meeting_publish_writeback,
    validate_meeting_publish_memory_identity,
)
from tests.test_meeting_publish_recovery_gate import _seed_publish_case  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def _open(data_dir: Path) -> TestClient:
    return TestClient(create_app(data_dir), raise_server_exceptions=False)


def _seed_second_meeting(client: TestClient, client_id: str) -> tuple[str, str, str]:
    response = client.post(
        f"/api/v1/clients/{client_id}/meetings",
        json={"title": "战略周会 · 同序号第二场"},
    )
    assert response.status_code == 200, response.text
    meeting_id = str(response.json()["meeting"]["id"])
    db = client.app.state.app_state.db
    db.execute("DELETE FROM action_items WHERE meeting_id = ?", (meeting_id,))
    db.execute("DELETE FROM decisions WHERE meeting_id = ?", (meeting_id,))
    action_id = "act_second_meeting_1"
    decision_id = "dec_second_meeting_1"
    db.execute(
        """
        INSERT INTO action_items(
            id, meeting_id, title, owner_name, due_date,
            confidence, publish_status, created_at
        ) VALUES(?, ?, '第二场第一条行动', '第二负责人', '本周', 0.9, 'draft', ?)
        """,
        (action_id, meeting_id, "2026-07-20T02:00:00Z"),
    )
    db.execute(
        "INSERT INTO decisions(id, meeting_id, summary, created_at) VALUES(?, ?, ?, ?)",
        (decision_id, meeting_id, "第二场第一条决策", "2026-07-20T02:01:00Z"),
    )
    db.execute("UPDATE meetings SET stage = 'resolved' WHERE id = ?", (meeting_id,))
    return meeting_id, decision_id, action_id


def test_cross_meeting_same_position_uses_stable_entity_identity_after_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "candidate"
    with _open(data_dir) as client:
        sandbox_id, client_id, first_meeting_id, first_action_ids = _seed_publish_case(client)
        second_meeting_id, second_decision_id, second_action_id = _seed_second_meeting(client, client_id)

        first = client.post(f"/api/v1/clients/{client_id}/meetings/{first_meeting_id}/publish")
        second = client.post(f"/api/v1/clients/{client_id}/meetings/{second_meeting_id}/publish")
        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text

        db = client.app.state.app_state.db
        rows = db.fetchall(
            """
            SELECT fact_key, source_id, sandbox_id, organization_id
            FROM memory_facts
            WHERE scope_type = 'client'
              AND scope_id = ?
              AND source_type = 'meeting'
              AND (fact_key LIKE 'meeting_decision:%' OR fact_key LIKE 'meeting_action:%')
            ORDER BY fact_key ASC
            """,
            (client_id,),
        )
        keys_before_restart = {str(row["fact_key"]) for row in rows}
        assert len(keys_before_restart) == len(rows)
        assert f"meeting_decision:{second_meeting_id}:{second_decision_id}" in keys_before_restart
        assert f"meeting_action:{second_meeting_id}:{second_action_id}" in keys_before_restart
        assert f"meeting_action:{first_meeting_id}:{first_action_ids[0]}" in keys_before_restart
        assert all(str(row["sandbox_id"]) == sandbox_id for row in rows)
        assert all(str(row["organization_id"]) == "org_meeting_publish_recovery" for row in rows)
        assert not any(str(row["fact_key"]) in {"meeting_decision:1", "meeting_action:1"} for row in rows)

    with _open(data_dir) as restarted:
        bind_verified_organization_identity(
            restarted,
            sandbox_id,
            organization_id="org_meeting_publish_recovery",
            user_id="user_meeting_publish_recovery",
            online=False,
        )
        replay = restarted.post(
            f"/api/v1/clients/{client_id}/meetings/{second_meeting_id}/publish"
        )
        assert replay.status_code == 200, replay.text
        db = restarted.app.state.app_state.db
        rows_after_restart = db.fetchall(
            """
            SELECT fact_key
            FROM memory_facts
            WHERE scope_type = 'client'
              AND scope_id = ?
              AND source_type = 'meeting'
              AND (fact_key LIKE 'meeting_decision:%' OR fact_key LIKE 'meeting_action:%')
            """,
            (client_id,),
        )
        assert {str(row["fact_key"]) for row in rows_after_restart} == keys_before_restart
        assert len(rows_after_restart) == len(keys_before_restart)


def test_legacy_positional_fact_fails_closed_before_publish_side_effects(tmp_path: Path) -> None:
    with _open(tmp_path / "candidate") as client:
        sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT INTO memory_facts(
                id, scope_type, scope_id, sandbox_id, organization_id,
                fact_key, fact_value, source_type, source_id,
                confidence, freshness, evidence_refs_json, created_at, updated_at
            ) VALUES(
                'mfact_legacy_meeting_position', 'client', ?, ?, ?,
                'meeting_decision:1', '无法可靠重绑的旧决策', 'meeting', ?,
                0.8, 0.9, '[]', ?, ?
            )
            """,
            (
                client_id,
                sandbox_id,
                "org_meeting_publish_recovery",
                f"{meeting_id}:decision:1",
                "2026-07-20T00:00:00Z",
                "2026-07-20T00:00:00Z",
            ),
        )

        blocked = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish")
        assert blocked.status_code == 409
        assert "不会猜测旧记忆归属" in blocked.text
        assert db.scalar(
            "SELECT COUNT(*) FROM tasks WHERE source_type = 'meeting_action' AND source_id IN (?, ?)",
            tuple(action_ids),
        ) == 0
        assert db.scalar("SELECT COUNT(*) FROM evidence_refs WHERE meeting_id = ?", (meeting_id,)) == 0
        assert db.scalar(
            "SELECT COUNT(*) FROM action_items WHERE meeting_id = ? AND publish_status = 'published'",
            (meeting_id,),
        ) == 0
        assert db.scalar(
            "SELECT COUNT(*) FROM settings WHERE key LIKE 'operation_receipt:meeting_publish:%'"
        ) == 0
        meeting_row = db.fetchone("SELECT stage FROM meetings WHERE id = ?", (meeting_id,))
        assert meeting_row is not None
        assert str(meeting_row["stage"]) == "resolved"


def test_revoked_sandbox_blocks_memory_write_without_partial_rows(tmp_path: Path) -> None:
    with _open(tmp_path / "candidate") as client:
        sandbox_id, client_id, meeting_id, _action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        db.execute("UPDATE sandboxes SET status = 'archived' WHERE id = ?", (sandbox_id,))

        with pytest.raises(RuntimeError, match="meeting_memory_scope_unavailable"):
            validate_meeting_publish_memory_identity(
                db,
                sandbox_id=sandbox_id,
                organization_id="org_meeting_publish_recovery",
                client_id=client_id,
                meeting_id=meeting_id,
            )
        with pytest.raises(RuntimeError, match="meeting_memory_scope_unavailable"):
            record_meeting_publish_writeback(
                db,
                sandbox_id=sandbox_id,
                organization_id="org_meeting_publish_recovery",
                client_id=client_id,
                meeting_id=meeting_id,
                meeting_title="撤权后的会议",
            )
        assert db.scalar(
            "SELECT COUNT(*) FROM memory_facts WHERE source_type = 'meeting' AND source_id LIKE ?",
            (f"{meeting_id}:%",),
        ) == 0
