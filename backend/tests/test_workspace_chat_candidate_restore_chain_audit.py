from __future__ import annotations

import time
from pathlib import Path

from app.models import AiStructuredResponse
from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)
from tests.test_revoked_reimport_contract import (
    _actor_scope,
    _import_one,
    _only_document_id,
    _wait_for_generated_client_dna,
)
from tests.test_workspace_chat_legacy_value_recovery import (
    _create_client,
    _make_client,
    _wait_for_knowledge,
)


def _wait_for_semantic_receipt(client, client_id: str, document_id: str) -> int:
    db = client.app.state.app_state.db
    deadline = time.time() + 12.0
    last_error = "not_started"
    while time.time() < deadline:
        try:
            receipt = require_active_queryable_document(
                db,
                actor_scope=_actor_scope(db, client_id),
                client_id=client_id,
                document_id=document_id,
                require_semantic=True,
            )
            return receipt.semantic_generation
        except ActiveQueryableError as exc:
            last_error = exc.code
            time.sleep(0.1)
    raise AssertionError(f"semantic receipt did not become ready: {last_error}")


def _grounded_answer(*_args, **_kwargs) -> AiStructuredResponse:
    return AiStructuredResponse(
        content="心桥计划由林晓岚负责，业务节点是2026年8月15日，预算上限30万元，并按月复盘。",
        judgment="资料支持项目、人物、时间与预算的绑定关系。",
        analysis="未使用其他项目资料。",
        actions="围绕心桥计划按月复盘。",
        timeline="2026年8月15日前完成节点检查。",
    )


def _dna_answer(*_args, **_kwargs) -> AiStructuredResponse:
    return AiStructuredResponse(
        judgment="心桥计划的人物、时间和预算边界清楚。",
        content="## 心桥计划\n\n负责人林晓岚；2026年8月15日检查；预算上限30万元。",
        analysis="仍需补充月度复盘负责人。",
        actions="心桥计划执行纪要.md",
        timeline="2026年8月15日前复核。",
    )


def test_workspace_chat_answer_persists_exact_authority_snapshot(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """A published answer must persist the exact source/version authority it used."""

    client = _make_client(tmp_path)
    client_id = _create_client(client, "示例仁慈基金会回答依赖快照")
    source = tmp_path / "心桥计划执行纪要.md"
    source.write_text(
        "项目：心桥计划。负责人：林晓岚。业务时间：2026年8月15日。预算上限30万元。",
        encoding="utf-8",
    )
    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_raw_evidence_response",
        _grounded_answer,
    )

    answer = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "心桥计划由谁负责，什么时候检查，预算是多少？"},
    )
    assert answer.status_code == 200, answer.text
    answer_id = answer.json()["id"]
    db = client.app.state.app_state.db
    dependencies = db.fetchall(
        """
        SELECT dependency_type, dependency_id, dependency_version
          FROM derived_projection_source_dependencies
         WHERE projection_type='chat_message' AND projection_id=?
         ORDER BY dependency_type, dependency_id
        """,
        (answer_id,),
    )
    assert dependencies, "published workspace answer has no exact source/version snapshot"


def test_chat_candidate_preview_revoke_restore_full_non_import_chain(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """A restored source must enable a new answer/candidate, never resurrect an old answer."""

    client = _make_client(tmp_path)
    client_id = _create_client(client, "示例仁慈基金会非导入闭环")
    source = tmp_path / "心桥计划执行纪要.md"
    source.write_text(
        "# 心桥计划执行纪要\n"
        "项目：心桥计划。负责人：林晓岚。业务时间：2026年8月15日。"
        "预算上限30万元，必须按月复盘，不得与星河计划混用。",
        encoding="utf-8",
    )
    _import_one(client, client_id, source)
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"

    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_raw_evidence_response",
        _grounded_answer,
    )
    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_fast_structured",
        _dna_answer,
    )

    db = client.app.state.app_state.db
    document_id = _only_document_id(db, client_id, title=source.name)
    assert _wait_for_semantic_receipt(client, client_id, document_id) > 0

    first_answer = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "心桥计划由谁负责，什么时候检查，预算和复盘节奏是什么？"},
    )
    assert first_answer.status_code == 200, first_answer.text
    first_payload = first_answer.json()
    assert first_payload["answerMode"] == "grounded_answer", first_payload
    assert first_payload["evidence"], first_payload
    assert all(token in first_payload["content"] for token in ("心桥计划", "林晓岚", "2026年8月15日", "30万元"))
    first_candidate = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert first_candidate.status_code == 200, first_candidate.text
    assert _wait_for_generated_client_dna(client, client_id) >= 1
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"

    preview = client.get(
        f"/api/v1/clients/{client_id}/documents/{document_id}/reading-preview"
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["availableForChat"] is True

    deleted = client.delete(f"/api/v1/clients/{client_id}/documents/{document_id}")
    assert deleted.status_code == 200, deleted.text
    assert client.get(
        f"/api/v1/clients/{client_id}/documents/{document_id}/reading-preview"
    ).status_code == 404

    revoked_answer = client.get(
        f"/api/v1/clients/{client_id}/workspace/chat/messages/{first_payload['id']}"
    )
    assert revoked_answer.status_code == 200, revoked_answer.text
    assert revoked_answer.json()["status"] == "failed"
    assert revoked_answer.json()["failureReason"] == "source_evidence_invalidated"

    restored = client.post(
        f"/api/v1/clients/{client_id}/documents/{document_id}/restore",
        json={"revokeCommandId": deleted.json()["lifecycleCommandId"]},
        headers={"Idempotency-Key": f"non-import-chain-restore-{document_id}"},
    )
    assert restored.status_code == 200, restored.text
    restored_generation = int(restored.json()["vectorProjectionGeneration"])
    assert _wait_for_semantic_receipt(client, client_id, document_id) >= restored_generation

    restored_preview = client.get(
        f"/api/v1/clients/{client_id}/documents/{document_id}/reading-preview"
    )
    assert restored_preview.status_code == 200, restored_preview.text
    assert restored_preview.json()["availableForChat"] is True

    second_answer = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "恢复后再次核对：心桥计划的人物、时间、预算和复盘节奏是什么？"},
    )
    assert second_answer.status_code == 200, second_answer.text
    second_payload = second_answer.json()
    assert second_payload["id"] != first_payload["id"]
    assert second_payload["answerMode"] == "grounded_answer", second_payload
    assert second_payload["evidence"], second_payload
    assert all(token in second_payload["content"] for token in ("心桥计划", "林晓岚", "2026年8月15日", "30万元"))

    second_candidate = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert second_candidate.status_code == 200, second_candidate.text
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    assert db.scalar(
        """
        SELECT COUNT(1)
          FROM derived_projection_source_dependencies
         WHERE projection_type = 'client_dna_document'
           AND client_id = ?
           AND dependency_type = 'source_registry'
        """,
        (client_id,),
    ) >= 1

    # Restoring the source creates new authority. It must not republish the old answer.
    old_after_restore = client.get(
        f"/api/v1/clients/{client_id}/workspace/chat/messages/{first_payload['id']}"
    )
    assert old_after_restore.status_code == 200, old_after_restore.text
    assert old_after_restore.json()["status"] == "failed"
