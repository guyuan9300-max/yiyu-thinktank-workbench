from __future__ import annotations

import sys
from dataclasses import asdict
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402
from app.services.data_center_access import DataCenterAccessContext  # noqa: E402
from app.services.narrative_collector import collect_client_fact_bundle  # noqa: E402
from app.services.weekly_review_material_pack import (  # noqa: E402
    build_weekly_review_material_pack,
)
from tests.test_meeting_publish_recovery_gate import _seed_publish_case  # noqa: E402


def test_single_worldline_meeting_action_reaches_calendar_review_and_actor_context(
    tmp_path: Path,
) -> None:
    """Repair a legacy omission without inventing a multi-line association.

    Legacy meeting publishing wrote one meeting activity to a related worldline,
    but created an unlinked task.  For the unambiguous one-worldline case the
    existing task contract already has ``eventLineId``; publishing must preserve
    it so later calendar, weekly-review, and actor-authorized context consumers
    share one path.
    """

    data_dir = tmp_path / "candidate"
    with TestClient(create_app(data_dir), raise_server_exceptions=False) as client:
        sandbox_id, client_id, meeting_id, action_ids = _seed_publish_case(client)
        db = client.app.state.app_state.db
        db.execute(
            "UPDATE action_items SET due_date = '2026-07-22' WHERE meeting_id = ?",
            (meeting_id,),
        )
        event_line_row = db.fetchone(
            "SELECT id FROM event_lines WHERE primary_client_id = ?",
            (client_id,),
        )
        assert event_line_row is not None
        event_line_id = str(event_line_row["id"])

        published = client.post(
            f"/api/v1/clients/{client_id}/meetings/{meeting_id}/publish"
        )
        assert published.status_code == 200, published.text

        task_rows = db.fetchall(
            """
            SELECT id, source_id, event_line_id, due_date
            FROM tasks
            WHERE source_type = 'meeting_action'
              AND source_id IN (?, ?)
            ORDER BY source_id
            """,
            tuple(action_ids),
        )
        assert len(task_rows) == 2
        assert {str(row["event_line_id"] or "") for row in task_rows} == {event_line_id}

        # Calendar is a projection of the authoritative task, not a second copy.
        task_board = client.get("/api/v1/tasks", params={"syncMode": "blocking"})
        assert task_board.status_code == 200, task_board.text
        published_ids = {str(row["id"]) for row in task_rows}
        calendar_tasks = [
            task
            for task in task_board.json()["tasks"]
            if str(task.get("id") or "") in published_ids
        ]
        assert len(calendar_tasks) == 2
        assert {str(task.get("eventLineId") or "") for task in calendar_tasks} == {
            event_line_id
        }
        assert {str(task.get("dueDate") or task.get("ddl") or "") for task in calendar_tasks} == {
            "2026-07-22"
        }

        access = DataCenterAccessContext(
            sandbox_id=sandbox_id,
            organization_id="org_meeting_publish_recovery",
            viewer_user_id="user_meeting_publish_recovery",
            role="organization_admin",
        )
        task_ids = sorted(published_ids)
        weekly_pack = build_weekly_review_material_pack(
            db=db,
            data_dir=data_dir,
            access_context=access,
            week_label="2026-W30",
            task_ids=task_ids,
        )
        assert {task["taskId"] for task in weekly_pack["tasks"]} == published_ids
        assert {task["eventLineId"] for task in weekly_pack["tasks"]} == {
            event_line_id
        }
        assert {line["eventLineId"] for line in weekly_pack["eventLines"]} == {
            event_line_id
        }

        actor_bundle = collect_client_fact_bundle(
            db,
            client_id,
            viewer_user_id=access.viewer_user_id,
            sandbox_id=access.sandbox_id,
            organization_id=access.organization_id,
            access_context=access,
            shared_narrative=False,
        )
        actor_serialized = asdict(actor_bundle)
        assert {task["id"] for task in actor_serialized["tasks"]} >= published_ids
        assert any(
            activity["source_type"] == "meeting"
            and activity["source_id"] == meeting_id
            and activity["event_line_id"] == event_line_id
            for activity in actor_serialized["activities"]
        )

        # The persisted client-wide strategic narrative must not launder
        # actor-scoped task or meeting detail.  Until a meeting visibility
        # contract proves organization sharing, both stay out of this projection.
        strategic_bundle = collect_client_fact_bundle(
            db,
            client_id,
            viewer_user_id=access.viewer_user_id,
            sandbox_id=access.sandbox_id,
            organization_id=access.organization_id,
            access_context=access,
            shared_narrative=True,
        )
        serialized = asdict(strategic_bundle)
        assert serialized["tasks"] == []
        assert not any(
            activity["source_type"] == "meeting"
            and activity["source_id"] == meeting_id
            and activity["event_line_id"] == event_line_id
            for activity in serialized["activities"]
        )
