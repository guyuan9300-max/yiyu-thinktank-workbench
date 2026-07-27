from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.company_brain_context_builder import CompanyBrainContextPack
from app.services import plan_executor


def test_public_documents_generate_uses_unified_typed_scope_and_returns_receipt(
    tmp_path, monkeypatch,
) -> None:
    captured: dict = {}

    def fake_prepare(db, *, client_id, action, payload, plan, task_type):
        del db, action, plan, task_type
        captured.update(payload)
        receipt = {
            "contract_version": "context-source-scope-v1",
            "scope_resolved": True,
            "project": {"type": "event_line", "id": "event-a"},
            "selection_mode": "strict",
            "model_visible_document_ids": ["doc-a"],
            "model_visible_source_ids": ["source-a"],
        }
        return CompanyBrainContextPack(client_id=client_id, project_id="event-a"), [], [], receipt

    monkeypatch.setattr(plan_executor, "_prepare_documents_generate_context", fake_prepare)

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "公开文档范围客户",
                "alias": "公开文档范围客户",
                "domain": "公益",
                "type": "战略陪伴",
                "intro": "范围回执测试",
                "stage": "推进中",
            },
        )
        assert created.status_code == 200, created.text
        client_id = str(created.json()["id"])

        response = client.post(
            "/api/v1/documents/generate",
            json={
                "client_id": client_id,
                "document_type": "project_note",
                "goal": "仅使用指定项目资料生成项目纪要",
                "project": {"type": "event_line", "id": "event-a"},
                "selected_document_ids": ["doc-a"],
            },
        )

    assert response.status_code == 200, response.text
    assert captured["project"] == {"type": "event_line", "id": "event-a"}
    assert captured["selected_document_ids"] == ["doc-a"]
    assert response.json()["source_scope_receipt"]["model_visible_document_ids"] == ["doc-a"]
