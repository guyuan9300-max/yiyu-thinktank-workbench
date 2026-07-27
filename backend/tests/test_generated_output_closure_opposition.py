from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services import meeting_minute_processor, plan_executor, story_card_generator
from app.services.company_brain_context_builder import CompanyBrainContextPack
from tests.verified_workspace import bind_verified_organization_identity


def _create_verified_workspace(client: TestClient, suffix: str) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": f"生成结果闭环反对测试-{suffix}",
            "cloudApiUrl": f"https://closure-{suffix}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org_closure_{suffix}",
        user_id=f"user_closure_{suffix}",
        online=False,
    )
    return sandbox_id


def _create_client(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": name,
            "domain": "数据库闭环反对测试",
            "type": "战略陪伴",
            "intro": "仅使用临时数据库验证生成结果能否沉淀",
            "stage": "推进中",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def test_story_card_is_generated_but_dropped_at_http_boundary(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sentinel = "STORY-CARD-CLOSURE-SENTINEL-7F7D"
    monkeypatch.setattr(meeting_minute_processor, "_call_ollama", lambda _prompt: "{}")
    monkeypatch.setattr(
        story_card_generator,
        "generate_story_card",
        lambda _db, _client_id: sentinel,
    )

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_verified_workspace(client, "story")
        client_id = _create_client(client, "故事卡闭环客户")
        db = client.app.state.app_state.db
        documents_before = int(
            db.scalar("SELECT COUNT(1) FROM documents WHERE client_id = ?", (client_id,)) or 0
        )

        response = client.post(
            "/api/v1/meeting-minutes/process",
            json={"client_id": client_id, "meeting_text": "会议确认继续推进故事卡闭环验证。"},
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert "story_card_md" not in body
        assert sentinel not in json.dumps(body, ensure_ascii=False)
        assert int(
            db.scalar("SELECT COUNT(1) FROM documents WHERE client_id = ?", (client_id,)) or 0
        ) == documents_before


def test_public_documents_generate_returns_markdown_without_persisting_document(
    tmp_path: Path,
    monkeypatch,
) -> None:
    def fake_prepare(db, *, client_id, action, payload, plan, task_type):
        del db, action, payload, plan, task_type
        receipt = {
            "contract_version": "context-source-scope-v1",
            "scope_resolved": True,
            "project": None,
            "selection_mode": "strict",
            "model_visible_document_ids": [],
            "model_visible_source_ids": [],
        }
        return CompanyBrainContextPack(client_id=client_id), [], [], receipt

    monkeypatch.setattr(plan_executor, "_prepare_documents_generate_context", fake_prepare)

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_verified_workspace(client, "document")
        client_id = _create_client(client, "公开文档闭环客户")
        db = client.app.state.app_state.db
        documents_before = int(
            db.scalar("SELECT COUNT(1) FROM documents WHERE client_id = ?", (client_id,)) or 0
        )

        response = client.post(
            "/api/v1/documents/generate",
            json={
                "client_id": client_id,
                "document_type": "project_note",
                "goal": "生成一份可以在工作台继续读取的项目纪要",
            },
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "draft"
        assert str(body.get("markdown") or "").strip()
        assert not body.get("document_id")
        assert int(
            db.scalar("SELECT COUNT(1) FROM documents WHERE client_id = ?", (client_id,)) or 0
        ) == documents_before


def test_internal_plan_document_handler_can_persist_but_is_a_different_chain(
    tmp_path: Path,
    monkeypatch,
) -> None:
    def fake_prepare(db, *, client_id, action, payload, plan, task_type):
        del db, action, payload, plan, task_type
        receipt = {
            "contract_version": "context-source-scope-v1",
            "scope_resolved": True,
            "project": None,
            "selection_mode": "automatic",
            "model_visible_document_ids": [],
            "model_visible_source_ids": [],
            "organization_id": "org_closure_internal_document",
        }
        return CompanyBrainContextPack(client_id=client_id), [], [], receipt

    def fail_docx(*_args, **_kwargs):
        raise RuntimeError("反对测试故意禁用 docx 文件写入")

    monkeypatch.setattr(plan_executor, "_prepare_documents_generate_context", fake_prepare)
    monkeypatch.setattr(plan_executor, "get_ai_service", lambda: None)
    monkeypatch.setattr(plan_executor, "markdown_to_docx", fail_docx)

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_verified_workspace(client, "internal-document")
        client_id = _create_client(client, "内部计划文档闭环客户")
        db = client.app.state.app_state.db

        outcome = plan_executor._handler_documents_generate(
            db,
            payload={
                "client_id": client_id,
                "action": "生成一份项目复盘",
                "expected_result": "项目复盘文档",
            },
            bot={
                "id": "bot-closure-test",
                "actor_id": "bot-closure-test",
                "display_name": "闭环测试机器人",
                "handle": "closure-test",
            },
            plan={
                "id": "plan-closure-test",
                "client_id": client_id,
                "plan_title": "闭环测试计划",
                "plan_text": "生成一份项目复盘",
                "human_initiator_id": "user_closure_internal-document",
            },
        )

        assert outcome["document_id"]
        document = db.fetchone(
            "SELECT id, client_id, source_entity_type, source_entity_id, lifecycle_status "
            "FROM documents WHERE id = ?",
            (outcome["document_id"],),
        )
        assert document is not None
        assert str(document["client_id"]) == client_id
        assert str(document["source_entity_type"]) == "ai_task_plan"
        assert str(document["source_entity_id"]) == "plan-closure-test"
        assert str(document["lifecycle_status"]) == "active"
        assert db.fetchone("SELECT id, status FROM tasks WHERE id = ?", (outcome["task_id"],)) is not None
