from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from tests.test_authority_surfaces_independent_opposition import (
    _client_record,
    _make_client,
    _seed_entity,
    _seed_source,
    _seed_task,
    _seed_thought,
    _workspace,
)


def _entity_state(client, entity_id: str) -> tuple[str, str, str, str]:
    row = client.app.state.app_state.db.fetchone(
        """
        SELECT status, COALESCE(verified_status, ''), COALESCE(verified_by, ''),
               COALESCE(verified_at, '')
        FROM entities WHERE id=?
        """,
        (entity_id,),
    )
    return tuple(str(row[index] or "") for index in range(4))  # type: ignore[return-value]


def test_entity_self_alias_failure_preserves_exact_state_after_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    entity_id = f"entity_{uuid4().hex}"
    with _make_client(data_dir) as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _seed_entity(client, client_id, entity_id, "甲")
        before = _entity_state(client, entity_id)

        response = client.post(
            f"/api/v1/entities/{entity_id}/verify",
            json={"status": "alias_of", "alias_target_id": entity_id},
        )

        assert response.status_code == 400
        assert _entity_state(client, entity_id) == before

    with _make_client(data_dir) as restarted:
        assert _entity_state(restarted, entity_id) == before


def test_entity_old_workspace_command_preserves_exact_state_after_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    entity_id = f"entity_{uuid4().hex}"
    with _make_client(data_dir) as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _seed_entity(client, client_id, entity_id, "甲")
        before = _entity_state(client, entity_id)
        _workspace(client, "b", user_id="user_b")

        response = client.post(
            f"/api/v1/entities/{entity_id}/verify",
            json={"status": "noise", "reason": "切换后旧页面操作"},
        )

        assert response.status_code == 404
        assert _entity_state(client, entity_id) == before

    with _make_client(data_dir) as restarted:
        assert _entity_state(restarted, entity_id) == before


def test_entity_verifier_is_frozen_workspace_user_not_local_first_row(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        entity_id = f"entity_{uuid4().hex}"
        _seed_entity(client, client_id, entity_id, "甲")

        response = client.post(
            f"/api/v1/entities/{entity_id}/verify",
            json={"status": "canonical", "reason": "人工确认"},
        )

        assert response.status_code == 200, response.text
        row = client.app.state.app_state.db.fetchone(
            "SELECT verified_status, verified_by FROM entities WHERE id=?", (entity_id,)
        )
        assert str(row["verified_status"]) == "verified_canonical"
        assert str(row["verified_by"]) == "user_a"


def test_strategic_review_returns_revision_and_terminal_confirmation_is_not_overwritten(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        thought_id = f"thought_{uuid4().hex}"
        _seed_thought(client, client_id, thought_id)

        first = client.post(
            f"/api/v1/strategic/thoughts/{thought_id}/review",
            json={"action": "confirm", "note": "人工确认", "createJudgment": False, "revision": 1},
        )
        assert first.status_code == 200, first.text
        revision = str((first.json().get("review") or {}).get("revision") or "")
        assert revision
        stale = client.post(
            f"/api/v1/strategic/thoughts/{thought_id}/review",
            json={"action": "dismiss", "note": "覆盖", "revision": revision},
        )
        assert stale.status_code == 409
        row = client.app.state.app_state.db.fetchone(
            "SELECT status, note, reviewed_by_id FROM strategic_thought_reviews WHERE thought_id=?",
            (thought_id,),
        )
        assert (str(row["status"]), str(row["note"]), str(row["reviewed_by_id"])) == (
            "confirmed",
            "人工确认",
            "user_a",
        )


def test_strategic_active_source_and_same_client_task_can_cross_command_gate(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        sandbox_id, organization_id = _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        source_id = f"src_{uuid4().hex}"
        _seed_source(
            client,
            source_id=source_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            raw_reference="active-thought-evidence",
            status="active",
        )
        thought_id = f"thought_{uuid4().hex}"
        _seed_thought(client, client_id, thought_id, source_id)
        task_id = _seed_task(client, client_id, "本客户任务")

        response = client.post(
            f"/api/v1/strategic/thoughts/{thought_id}/review",
            json={"action": "mark_task_created", "taskId": task_id, "note": "已建立任务"},
        )

        assert response.status_code == 200, response.text
        row = client.app.state.app_state.db.fetchone(
            "SELECT status, task_id, reviewed_by_id FROM strategic_thought_reviews WHERE thought_id=?",
            (thought_id,),
        )
        assert (str(row["status"]), str(row["task_id"]), str(row["reviewed_by_id"])) == (
            "task_created",
            task_id,
            "user_a",
        )
