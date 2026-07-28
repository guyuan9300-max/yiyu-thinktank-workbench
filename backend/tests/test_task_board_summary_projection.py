from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as main_module  # noqa: E402
from app.main import create_app, now_iso  # noqa: E402
from app.models import BackgroundReadiness, MemoryFact  # noqa: E402
from app.services.sandbox_registry import get_active_sandbox_id  # noqa: E402


def _operator_id(client: TestClient) -> str:
    db = client.app.state.app_state.db
    configured = str(db.get_setting("current_operator_id", "") or "").strip()
    if configured:
        return configured
    row = db.fetchone("SELECT id FROM operators ORDER BY created_at LIMIT 1")
    assert row is not None
    return str(row["id"])


def _insert_visible_task(client: TestClient, task_id: str, actor_id: str) -> None:
    db = client.app.state.app_state.db
    timestamp = now_iso()
    sandbox_id = get_active_sandbox_id(db)
    client_id = f"client-{task_id}"
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        )
        VALUES(?, ?, ?, '', '', 'project', '', 'active', ?, ?)
        """,
        (client_id, sandbox_id, f"{task_id}-project", timestamp, timestamp),
    )
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority,
            list_id, client_id, creator_id, owner_id, owner_name, ddl, source_type, tags_json,
            created_at, updated_at
        ) VALUES(?, ?, '', ?, ?, 'todo', 'normal', 'list-0', ?, ?, ?, ?, '待确认',
                 'manual', '[]', ?, ?)
        """,
        (
            task_id,
            sandbox_id,
            f"{task_id}-title",
            f"{task_id}-description",
            client_id,
            "creator-other",
            actor_id,
            "当前操作者",
            timestamp,
            timestamp,
        ),
    )
    db.execute(
        """
        INSERT INTO task_collaborators(
            task_id, user_id, full_name, email, order_index, is_owner,
            inbox_status, created_at, updated_at
        ) VALUES(?, ?, '当前操作者', '', 0, 1, 'accepted', ?, ?)
        """,
        (task_id, actor_id, timestamp, timestamp),
    )


def _fake_memory_enrichment(call_ids: list[str]):
    def fake(_db, *, task_id: str, client_id: str | None, event_line_id: str | None):
        call_ids.append(task_id)
        timestamp = now_iso()
        return (
            ["深度背景提示"],
            BackgroundReadiness(
                score=0.8,
                level="high",
                missingSlots=[],
                backgroundSources=["task_facts"],
            ),
            [
                MemoryFact(
                    id=f"fact-{task_id}",
                    scopeType="task",
                    scopeId=task_id,
                    factKey="description",
                    factValue="完整事实内容",
                    sourceType="task",
                    sourceId=task_id,
                    confidence=0.9,
                    freshness=1.0,
                    evidenceRefs=[],
                    createdAt=timestamp,
                    updatedAt=timestamp,
                )
            ],
        )

    return fake


def test_summary_projection_skips_heavy_context_and_keeps_authority_contract(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = create_app(tmp_path / "data")
    with TestClient(app) as client:
        actor_id = _operator_id(client)
        _insert_visible_task(client, "summary-authority-task", actor_id)
        calls: list[str] = []
        monkeypatch.setattr(main_module, "get_task_memory_enrichment", _fake_memory_enrichment(calls))

        full_response = client.get("/api/v1/tasks")
        assert full_response.status_code == 200, full_response.text
        full_payload = full_response.json()
        full_task = next(task for task in full_payload["tasks"] if task["id"] == "summary-authority-task")
        assert "summary-authority-task" in calls
        assert full_task["projectContext"] is not None
        assert full_task["memoryHints"] == ["深度背景提示"]
        assert full_task["backgroundReadiness"]["level"] == "high"
        assert full_task["linkedFactsPreview"][0]["factValue"] == "完整事实内容"

        calls.clear()
        summary_response = client.get("/api/v1/tasks?projection=summary")
        assert summary_response.status_code == 200, summary_response.text
        summary_payload = summary_response.json()
        summary_task = next(task for task in summary_payload["tasks"] if task["id"] == "summary-authority-task")
        assert calls == []
        assert summary_task["projectContext"] is None
        assert summary_task["memoryHints"] == []
        assert summary_task["backgroundReadiness"] is None
        assert summary_task["linkedFactsPreview"] == []

        authority_fields = {
            "id",
            "status",
            "listId",
            "clientId",
            "eventLineId",
            "ownerId",
            "creatorId",
            "scopeMode",
            "viewerInboxStatus",
            "viewerRoles",
            "viewerAssignmentState",
            "viewerSurfaces",
            "viewerCapabilities",
            "orgContext",
            "syncStatus",
            "localMutationSeq",
        }
        assert {key: summary_task[key] for key in authority_fields} == {
            key: full_task[key] for key in authority_fields
        }
        assert summary_payload["lists"] == full_payload["lists"]
        assert summary_payload["tags"] == full_payload["tags"]
        assert summary_payload["taskProjectionPolicyVersion"] == full_payload["taskProjectionPolicyVersion"] == 1


def test_single_task_detail_restores_full_enrichment_and_remains_visibility_scoped(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = create_app(tmp_path / "data")
    with TestClient(app) as client:
        actor_id = _operator_id(client)
        _insert_visible_task(client, "full-detail-task", actor_id)
        calls: list[str] = []
        monkeypatch.setattr(main_module, "get_task_memory_enrichment", _fake_memory_enrichment(calls))

        detail_response = client.get("/api/v1/tasks/full-detail-task/detail")
        assert detail_response.status_code == 200, detail_response.text
        detail = detail_response.json()
        assert calls == ["full-detail-task"]
        assert detail["viewerSurfaces"]["taskList"] is True
        assert "readDetail" in detail["viewerCapabilities"]
        assert detail["linkedFactsPreview"][0]["factValue"] == "完整事实内容"

        missing_response = client.get("/api/v1/tasks/not-visible-or-missing/detail")
        assert missing_response.status_code == 404


def test_unknown_task_board_projection_is_rejected(tmp_path: Path) -> None:
    app = create_app(tmp_path / "data")
    with TestClient(app) as client:
        response = client.get("/api/v1/tasks?projection=truncated")
        assert response.status_code == 422
