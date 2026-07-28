from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app


def test_manual_event_line_note_persists_canonical_operator_attribution(tmp_path) -> None:
    app = create_app(tmp_path / "data")
    with TestClient(app) as client:
        project = client.post(
            "/api/v1/clients",
            json={
                "name": "Synthetic attribution project",
                "alias": "",
                "domain": "",
                "type": "internal",
                "intro": "",
                "stage": "active",
                "color": "#5B7BFE",
            },
        )
        assert project.status_code == 200, project.text
        created = client.post(
            "/api/v1/event-lines",
            json={
                "name": "Synthetic note attribution line",
                "primaryClientId": project.json()["id"],
            },
        )
        assert created.status_code == 200, created.text
        event_line_id = created.json()["id"]

        note = client.post(
            f"/api/v1/event-lines/{event_line_id}/notes",
            json={"text": "Synthetic progress note"},
        )
        assert note.status_code == 200, note.text

        db = client.app.state.app_state.db
        operator_id = str(db.get_setting("current_operator_id", "") or "")
        operator = db.fetchone("SELECT id, name FROM operators WHERE id = ?", (operator_id,))
        activity = db.fetchone(
            """
            SELECT actor_id, actor_name, summary
            FROM event_line_activities
            WHERE id = ?
            """,
            (note.json()["id"],),
        )

        assert operator is not None
        assert activity is not None
        assert activity["actor_id"] == operator["id"]
        assert activity["actor_name"] == operator["name"]
        assert activity["summary"] == "Synthetic progress note"
