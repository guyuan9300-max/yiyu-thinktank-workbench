from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import app.main as main_module
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import plan_executor
from app.services.source_registry_store import register_source


NOW = "2026-07-20T10:00:00+00:00"


def _create_client(client: TestClient) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "统一业务范围反对审查客户",
            "alias": "统一业务范围反对审查客户",
            "domain": "公益",
            "type": "战略陪伴",
            "intro": "同一客户内存在互不相干的项目与事件线。",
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


def _create_task(
    client: TestClient, client_id: str, event_line_id: str, title: str, due_date: str
) -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": title,
            "desc": f"{title} 的独立范围材料。",
            "priority": "normal",
            "listId": "list-0",
            "clientId": client_id,
            "eventLineId": event_line_id,
            "dueDate": due_date,
        },
    )
    assert response.status_code == 200, response.text
    task_id = str(response.json()["id"])
    client.app.state.app_state.db.execute(
        "UPDATE tasks SET due_date = ? WHERE id = ?", (due_date, task_id)
    )
    return task_id


def _insert_meeting(db, *, client_id: str, event_line_id: str, suffix: str, token: str) -> None:
    meeting_id = f"meeting_{suffix}"
    db.execute(
        """
        INSERT INTO meetings(id, client_id, title, stage, notes, transcript_text, created_at, updated_at)
        VALUES(?, ?, ?, 'done', ?, ?, ?, ?)
        """,
        (meeting_id, client_id, f"会议 {suffix} {token}", token, token, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO event_line_activities(
            id, event_line_id, source_type, source_id, happened_at, title, summary, created_at
        ) VALUES(?, ?, 'meeting', ?, ?, ?, ?, ?)
        """,
        (f"activity_{suffix}", event_line_id, meeting_id, NOW, f"会议 {suffix}", token, NOW),
    )


def _insert_document(
    db,
    *,
    client_id: str,
    event_line_id: str,
    suffix: str,
    token: str,
    created_at: str = NOW,
) -> str:
    document_id = f"doc_{suffix}"
    v2_id = f"v2_{suffix}"
    sandbox = db.fetchone(
        "SELECT id, organization_id FROM sandboxes WHERE id=(SELECT value FROM settings WHERE key='active_sandbox_id')"
    )
    sandbox_id = str(sandbox["id"])
    organization_id = str(sandbox["organization_id"] or "")
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            canonical_kind, is_searchable, organization_id, owner_user_id,
            source_entity_type, source_entity_id, visibility_scope, content_domain,
            lifecycle_status
        ) VALUES(?, ?, ?, ?, 'txt', 'test', ?, '[]', ?, 'raw_file', 1, ?,
                 'test_local_operator', 'event_line', ?, 'project_public', 'work', 'active')
        """,
        (
            document_id,
            client_id,
            f"资料 {suffix} {token}",
            f"/tmp/{suffix}.txt",
            token,
            created_at,
            organization_id,
            event_line_id,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, doc_index_text, section_count, chunk_count,
            imported_at, updated_at, canonical_kind, is_searchable, organization_id,
            owner_user_id, source_entity_type, source_entity_id, visibility_scope,
            content_domain, lifecycle_status
        ) VALUES(?, ?, ?, ?, ?, ?, 'txt', 'ready', ?, ?, 1, 1, ?, ?, 'raw_file', 1,
                 ?, 'test_local_operator', 'event_line', ?, 'project_public', 'work', 'active')
        """,
        (
            v2_id,
            client_id,
            document_id,
            f"/tmp/{suffix}.txt",
            f"/tmp/{suffix}.md",
            f"{suffix}.txt",
            token,
            token,
            created_at,
            created_at,
            organization_id,
            event_line_id,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_sections(id, v2_document_id, section_index, title, content, searchable_text, created_at)
        VALUES(?, ?, 0, ?, ?, ?, ?)
        """,
        (f"section_{suffix}", v2_id, suffix, token, token, created_at),
    )
    db.execute(
        """
        INSERT INTO v2_chunks(id, v2_document_id, v2_section_id, chunk_index, content, searchable_text, created_at)
        VALUES(?, ?, ?, 0, ?, ?, ?)
        """,
        (f"chunk_{suffix}", v2_id, f"section_{suffix}", token, token, created_at),
    )
    register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner="test_local_operator",
        client_id=client_id,
        project_id=event_line_id,
        user_id="test_local_operator",
        org_id=organization_id,
        sandbox_id=sandbox_id,
        visibility_scope="project_public",
        content=token,
        source_role="file",
        raw_reference=document_id,
        strict_4_required=False,
    )
    return document_id


def test_weekly_review_real_endpoint_keeps_target_week_and_project_boundary(
    tmp_path: Path, monkeypatch
) -> None:
    good = "WEEK_A_CURRENT_GOOD_7F1C"
    future = "WEEK_A_FUTURE_LURE_9B2D"
    sibling = "WEEK_B_DOCUMENT_LURE_4E3A"
    captured: dict[str, object] = {}
    original = main_module.build_weekly_mainline_evidence_pack

    def capture_pack(*args, **kwargs):
        pack = original(*args, **kwargs)
        captured["pack"] = pack
        return pack

    monkeypatch.setattr(main_module, "build_weekly_mainline_evidence_pack", capture_pack)

    def fake_bundle(db, *args, **kwargs):
        del args
        ids = list(kwargs.get("allowed_document_ids") or [])
        citations = []
        for document_id in ids:
            row = db.fetchone("SELECT title, excerpt FROM documents WHERE id=?", (document_id,))
            if row:
                citations.append(
                    SimpleNamespace(
                        title=str(row["title"]),
                        excerpt=str(row["excerpt"]),
                        knowledge_document_id=document_id,
                        canonical_kind="raw_file",
                        origin_type="document",
                        origin_id=document_id,
                        score=1.0,
                    )
                )
        return SimpleNamespace(citations=citations)

    monkeypatch.setattr(
        "app.services.weekly_review_material_pack.retrieve_knowledge_bundle", fake_bundle
    )
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        client_id = _create_client(client)
        line_a = _create_event_line(client, client_id, "周复盘项目 A")
        line_b = _create_event_line(client, client_id, "周复盘项目 B")
        _create_task(client, client_id, line_a, good, "2026-07-22")
        _create_task(client, client_id, line_a, future, "2026-07-29")
        db = client.app.state.app_state.db
        _insert_document(db, client_id=client_id, event_line_id=line_a, suffix="week_a", token=good)
        _insert_document(db, client_id=client_id, event_line_id=line_b, suffix="week_b", token=sibling)

        response = client.get("/api/v1/reviews?weekLabel=2026-W30")
        assert response.status_code == 200, response.text
        serialized = json.dumps(captured.get("pack") or {}, ensure_ascii=False)
        assert good in serialized
        assert future not in serialized
        assert sibling not in serialized


def test_task_ai_real_endpoint_keeps_event_line_and_rejects_client_wide_document(
    tmp_path: Path,
) -> None:
    good = "TASK_AI_LINE_A_GOOD_2F4A"
    sibling_task = "TASK_AI_LINE_B_TASK_LURE_5D6B"
    sibling_meeting = "TASK_AI_LINE_B_MEETING_LURE_7C8E"
    sibling_doc = "TASK_AI_LINE_B_DOCUMENT_LURE_1A9F"
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        client_id = _create_client(client)
        line_a = _create_event_line(client, client_id, "任务 AI 事件线 A")
        line_b = _create_event_line(client, client_id, "任务 AI 事件线 B")
        target = _create_task(client, client_id, line_a, "任务 AI 目标", "2026-07-22")
        _create_task(client, client_id, line_a, good, "2026-07-23")
        _create_task(client, client_id, line_b, sibling_task, "2026-07-23")
        db = client.app.state.app_state.db
        _insert_meeting(db, client_id=client_id, event_line_id=line_a, suffix="task_ai_a", token=good)
        _insert_meeting(
            db,
            client_id=client_id,
            event_line_id=line_b,
            suffix="task_ai_b",
            token=sibling_meeting,
        )
        _insert_document(
            db,
            client_id=client_id,
            event_line_id=line_b,
            suffix="task_ai_b",
            token=sibling_doc,
        )

        response = client.get(
            f"/api/v1/tasks/{target}/page-context",
            params={"page": "task_ai", "prompt": sibling_doc, "includeRawEvidence": "true"},
        )
        assert response.status_code == 200, response.text
        serialized = json.dumps(response.json(), ensure_ascii=False)
        assert good in serialized
        assert sibling_task not in serialized
        assert sibling_meeting not in serialized
        assert sibling_doc not in serialized


def test_documents_generate_real_endpoint_honors_camel_scope_and_empty_whitelist(
    tmp_path: Path, monkeypatch
) -> None:
    good = "DOCUMENT_GENERATE_A_GOOD_31AC_" * 8
    lure = "DOCUMENT_GENERATE_B_LURE_62BD_" * 8
    captured: list[dict] = []
    original = plan_executor._prepare_documents_generate_context

    def capture_prepare(*args, **kwargs):
        result = original(*args, **kwargs)
        captured.append({"documents": result[1] + result[2], "receipt": result[3]})
        return result

    monkeypatch.setattr(plan_executor, "_prepare_documents_generate_context", capture_prepare)
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        client_id = _create_client(client)
        line_a = _create_event_line(client, client_id, "生成文档项目 A")
        line_b = _create_event_line(client, client_id, "生成文档项目 B")
        db = client.app.state.app_state.db
        doc_a = _insert_document(
            db, client_id=client_id, event_line_id=line_a, suffix="generate_a", token=good
        )
        _insert_document(
            db, client_id=client_id, event_line_id=line_b, suffix="generate_b", token=lure
        )

        typed_selected = client.post(
            "/api/v1/documents/generate",
            json={
                "client_id": client_id,
                "document_type": "project_note",
                "goal": "严格使用项目 A 的唯一指定资料",
                "project": {"type": "event_line", "id": line_a},
                "selectedDocumentIds": [doc_a],
            },
        )
        assert typed_selected.status_code == 200, typed_selected.text
        visible = json.dumps(captured[-1], ensure_ascii=False)
        assert good in visible
        assert lure not in visible
        assert captured[-1]["receipt"]["model_visible_document_ids"] == [doc_a]

        camel_selected = client.post(
            "/api/v1/documents/generate",
            json={
                "client_id": client_id,
                "document_type": "project_note",
                "goal": "驼峰项目字段也必须严格使用项目 A 的资料",
                "projectId": line_a,
                "selectedDocumentIds": [doc_a],
            },
        )
        empty = client.post(
            "/api/v1/documents/generate",
            json={
                "client_id": client_id,
                "document_type": "project_note",
                "goal": "空白名单必须停止",
                "project": {"type": "event_line", "id": line_a},
                "selectedDocumentIds": [],
            },
        )
        assert (camel_selected.status_code, empty.status_code) == (200, 422), (
            f"camel={camel_selected.status_code}:{camel_selected.text}; "
            f"empty={empty.status_code}:{empty.text}"
        )
        assert "strict_selection_empty" in json.dumps(empty.json(), ensure_ascii=False)
