from __future__ import annotations

import time
from pathlib import Path

from app.models import AiStructuredResponse
from tests.test_workspace_chat_legacy_value_recovery import (
    _create_client,
    _make_client,
    _wait_for_knowledge,
)


def _wait_for_job(db, job_id: str, timeout_seconds: float = 20.0) -> dict:
    deadline = time.time() + timeout_seconds
    row = None
    while time.time() < deadline:
        row = db.fetchone(
            "SELECT status, processed_items, last_error FROM knowledge_jobs WHERE id = ?",
            (job_id,),
        )
        if row is not None and str(row["status"]) not in {"queued", "running"}:
            return dict(row)
        time.sleep(0.05)
    raise AssertionError(f"knowledge job did not settle: {dict(row) if row else None}")


def test_revoked_document_cannot_reenter_client_dna_candidate_generation(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户DNA撤权红队")
    source = tmp_path / "source.md"
    marker = "REVOKED-DNA-SOURCE-MUST-NOT-REENTER"
    source.write_text(
        f"# 心桥计划二期\n项目负责人：林晓岚。内部标记：{marker}。",
        encoding="utf-8",
    )

    imported = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
    )
    assert imported.status_code == 200, imported.text
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"

    db = client.app.state.app_state.db
    document_row = db.fetchone(
        "SELECT id FROM documents WHERE client_id = ? AND title = ?",
        (client_id, source.name),
    )
    assert document_row is not None
    document_id = str(document_row["id"])
    revoked = client.delete(f"/api/v1/clients/{client_id}/documents/{document_id}")
    assert revoked.status_code == 200, revoked.text

    model_prompts: list[str] = []

    def _must_not_run(prompt: str, *_args, **_kwargs):
        model_prompts.append(prompt)
        raise AssertionError("revoked document reached the DNA model prompt")

    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_fast_structured",
        _must_not_run,
    )

    generated = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert generated.status_code == 200, generated.text
    status = _wait_for_job(db, str(generated.json()["id"]))

    assert status["status"] == "failed"
    assert (
        "还没有可用于生成候选文档的资料" in str(status["last_error"])
        or "资料快照未通过授权检查" in str(status["last_error"])
    )
    assert not model_prompts


def test_generated_client_dna_disappears_when_any_recorded_source_is_revoked(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户DNA投影撤权红队")
    source = tmp_path / "source.md"
    source.write_text("# 心桥计划二期\n项目负责人：林晓岚。", encoding="utf-8")

    imported = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
    )
    assert imported.status_code == 200, imported.text
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"

    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_fast_structured",
        lambda *_args, **_kwargs: AiStructuredResponse(
            judgment="心桥计划二期资料。",
            content="## 心桥计划二期\n\n项目负责人为林晓岚。",
            analysis="",
            actions=source.name,
            timeline="资料待持续更新。",
        ),
    )
    generated = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert generated.status_code == 200, generated.text

    db = client.app.state.app_state.db
    assert _wait_for_job(db, str(generated.json()["id"]))["status"] == "completed"
    generated_count = int(
        db.scalar(
            "SELECT COUNT(1) FROM client_dna_documents WHERE client_id = ? AND source_kind = 'generated'",
            (client_id,),
        )
        or 0
    )
    assert generated_count >= 1

    document_row = db.fetchone(
        "SELECT id FROM documents WHERE client_id = ? AND title = ?",
        (client_id, source.name),
    )
    assert document_row is not None
    document_id = str(document_row["id"])
    revoked = client.delete(f"/api/v1/clients/{client_id}/documents/{document_id}")
    assert revoked.status_code == 200, revoked.text

    response = client.get(f"/api/v1/clients/{client_id}/dna-documents")
    assert response.status_code == 200, response.text
    assert all(not item["hasDocument"] for item in response.json()["modules"])
