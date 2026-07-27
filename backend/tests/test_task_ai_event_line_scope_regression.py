from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.analysis_context import build_task_page_context_pack


def _create_client(client: TestClient) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "任务 AI 范围客户",
            "alias": "任务 AI 范围客户",
            "domain": "公益",
            "type": "战略陪伴",
            "intro": "同一客户包含两个互不相干的事件线。",
            "stage": "推进中",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_event_line(client: TestClient, client_id: str, name: str) -> str:
    response = client.post(
        "/api/v1/event-lines",
        json={"name": name, "kind": "project_line", "primaryClientId": client_id},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_task(client: TestClient, client_id: str, event_line_id: str, title: str) -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": title,
            "desc": f"{title} 的独立任务材料。",
            "priority": "normal",
            "listId": "list-0",
            "clientId": client_id,
            "eventLineId": event_line_id,
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def test_task_page_context_never_reads_sibling_event_line_tasks_or_meetings(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        client_id = _create_client(client)
        line_a = _create_event_line(client, client_id, "事件线 A")
        line_b = _create_event_line(client, client_id, "事件线 B")
        task_a = _create_task(client, client_id, line_a, "事件线 A 目标任务")
        _create_task(client, client_id, line_b, "事件线 B 任务诱饵")

        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT INTO meetings(
                id, client_id, title, stage, notes, transcript_text, created_at, updated_at
            ) VALUES(
                'meeting_b_lure', ?, '事件线 B 会议诱饵', 'done',
                '本会议只属于事件线 B。', '不得进入事件线 A 的任务 AI。',
                '2026-07-20T10:00:00', '2026-07-20T10:00:00'
            )
            """,
            (client_id,),
        )
        db.execute(
            """
            INSERT INTO event_line_activities(
                id, event_line_id, source_type, source_id, happened_at,
                title, summary, created_at
            ) VALUES(
                'activity_meeting_b_lure', ?, 'meeting', 'meeting_b_lure',
                '2026-07-20T10:00:00', '事件线 B 会议诱饵',
                '权威关系明确属于事件线 B。', '2026-07-20T10:00:00'
            )
            """,
            (line_b,),
        )

        response = client.get(f"/api/v1/tasks/{task_a}/page-context?page=task_ai")
        assert response.status_code == 200, response.text
        payload = response.json()

        task_titles = {str(item.get("title") or "") for item in payload.get("relatedTasks", [])}
        meeting_titles = {str(item.get("title") or "") for item in payload.get("relatedMeetings", [])}
        assert "事件线 B 任务诱饵" not in task_titles
        assert "事件线 B 会议诱饵" not in meeting_titles


def test_task_page_raw_evidence_uses_typed_event_line_document_allowlist(
    tmp_path: Path, monkeypatch
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        client_id = _create_client(client)
        line_a = _create_event_line(client, client_id, "事件线 A")
        line_b = _create_event_line(client, client_id, "事件线 B")
        task_a = _create_task(client, client_id, line_a, "事件线 A 证据任务")
        db = client.app.state.app_state.db
        for document_id, event_line_id in (
            ("task_doc_a", line_a),
            ("task_doc_sibling_lure", line_b),
        ):
            db.execute(
                """
                INSERT INTO documents(
                    id, client_id, title, path, kind, source, excerpt, tags_json,
                    created_at, source_entity_type, source_entity_id
                ) VALUES(?, ?, ?, ?, 'txt', 'file', '同名项目诱饵', '[]',
                         '2026-07-20T10:00:00', 'event_line', ?)
                """,
                (
                    document_id,
                    client_id,
                    document_id,
                    f"/tmp/{document_id}.txt",
                    event_line_id,
                ),
            )

        captured_allowed_ids: list[str] = []

        def fake_fetch_document_cards(*_args, **_kwargs):
            return [
                {"documentId": "task_doc_a", "title": "事件线 A 文档"},
                {"documentId": "task_doc_sibling_lure", "title": "兄弟项目诱饵"},
            ]

        def fake_retrieve(*_args, **kwargs):
            captured_allowed_ids.extend(kwargs.get("allowed_document_ids") or [])
            return SimpleNamespace(citations=[], coverage={})

        # This test isolates the typed event-line boundary.  The production
        # read path now intersects that boundary with the separate
        # active/queryable authority receipt, whose full projection contract
        # is covered by the active-queryable suites.  Mark both candidates as
        # authority-valid here so the assertion below proves that the sibling
        # event-line document is removed by the task scope itself.
        monkeypatch.setattr(
            "app.services.analysis_context.active_queryable_document_allowlist",
            lambda *_args, **_kwargs: (
                ["task_doc_a", "task_doc_sibling_lure"],
                {},
            ),
        )
        monkeypatch.setattr(
            "app.services.analysis_context.fetch_document_cards",
            fake_fetch_document_cards,
        )
        monkeypatch.setattr(
            "app.services.analysis_context.retrieve_knowledge_bundle",
            fake_retrieve,
        )

        pack = build_task_page_context_pack(
            db,
            data_dir=tmp_path / "data",
            task_id=task_a,
            prompt="请根据原始资料说明下一步",
            include_raw_evidence=True,
        )
        payload = pack.model_dump(mode="json")

        assert captured_allowed_ids
        assert set(captured_allowed_ids) == {"task_doc_a"}
        related_document_ids = [
            item.get("documentId")
            for item in payload["relatedDocuments"]
            if item.get("documentId")
        ]
        assert related_document_ids == ["task_doc_a"]
        assert "task_doc_sibling_lure" not in related_document_ids
        receipt = payload["contextPack"]["documentScopeReceipt"]
        assert receipt["eventLineIds"] == [line_a]
        assert receipt["allowedDocumentIds"] == ["task_doc_a"]
