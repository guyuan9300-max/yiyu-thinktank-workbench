from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app, now_iso
from app.services.memory_foundation import refresh_organization_notebook_snapshot
from app.services.report_context_builder import build_report_prompt_context
from tests.test_narrative_mirror_reauthorization import (
    _create_workspace_and_client,
    _seed_public_document,
)


SMART_BRIEF_SECRET = "OPPOSITION_SMART_BRIEF_REVOKED_771"
STRATEGIC_SECRET = "OPPOSITION_STRATEGIC_REVOKED_4F2"


def _seed_generated_dna(db, client_id: str, marker: str, *, module_key: str) -> None:
    # A future timestamp keeps the active legacy projection readable before the
    # source revoke.  Revocation must still win because status is authoritative.
    stamp = "2099-01-01T00:00:00"
    db.execute(
        """
        INSERT INTO client_dna_documents(
            client_id, module_key, title, markdown_content, normalized_text,
            summary, file_name, content_hash, source_kind, missing_info_json,
            updated_at, updated_by
        ) VALUES(?, ?, 'opposition-generated-dna', ?, ?, ?,
                 'opposition-generated.md', ?, 'generated', '[]', ?, 'opposition')
        """,
        (client_id, module_key, marker, marker, marker, f"hash-{module_key}", stamp),
    )


def _create_task(client: TestClient, client_id: str) -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": "撤权边界审查任务",
            "desc": "请说明当前背景和下一步",
            "priority": "normal",
            "listId": "",
            "clientId": client_id,
            "sourceType": "manual",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def test_task_smart_brief_never_promotes_reviewable_ai_dna_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    data_dir = tmp_path / "data"
    with TestClient(create_app(data_dir), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, owner_user_id, client_id = _create_workspace_and_client(client)
        db = client.app.state.app_state.db
        source_id = _seed_public_document(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
        )
        db.execute("UPDATE clients SET intro = '' WHERE id = ?", (client_id,))
        _seed_generated_dna(db, client_id, SMART_BRIEF_SECRET, module_key="organization_intro")
        refresh_organization_notebook_snapshot(db, client_id)
        snapshot = db.fetchone(
            "SELECT organization_intro FROM organization_notebook_snapshots WHERE client_id = ?",
            (client_id,),
        )
        assert snapshot is not None
        assert SMART_BRIEF_SECRET not in str(snapshot["organization_intro"])
        review_surface = client.get(f"/api/v1/clients/{client_id}/dna-documents")
        assert review_surface.status_code == 200, review_surface.text
        assert SMART_BRIEF_SECRET in review_surface.text
        task_id = _create_task(client, client_id)
        before_revoke = client.get(f"/api/v1/tasks/{task_id}/smart-brief")
        assert before_revoke.status_code == 200, before_revoke.text
        assert SMART_BRIEF_SECRET not in before_revoke.text

        db.execute(
            "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
            (now_iso(), source_id),
        )
        current = client.get(f"/api/v1/tasks/{task_id}/smart-brief")
        assert current.status_code == 200, current.text
        assert SMART_BRIEF_SECRET not in current.text

    with TestClient(create_app(data_dir), raise_server_exceptions=False) as restarted:
        after_restart = restarted.get(f"/api/v1/tasks/{task_id}/smart-brief")
        assert after_restart.status_code == 200, after_restart.text
        assert SMART_BRIEF_SECRET not in after_restart.text


def test_report_notebook_never_promotes_reviewable_ai_dna_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    data_dir = tmp_path / "data"
    with TestClient(create_app(data_dir), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, owner_user_id, client_id = _create_workspace_and_client(client)
        db = client.app.state.app_state.db
        source_id = _seed_public_document(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
        )
        db.execute("UPDATE clients SET intro = '' WHERE id = ?", (client_id,))
        _seed_generated_dna(db, client_id, SMART_BRIEF_SECRET, module_key="organization_intro")
        refresh_organization_notebook_snapshot(db, client_id)

        before = build_report_prompt_context(
            db,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
        )
        assert SMART_BRIEF_SECRET not in before.org_intro

        db.execute(
            "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
            (now_iso(), source_id),
        )
        current = build_report_prompt_context(
            db,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
        )
        assert current.org_intro == ""

    with TestClient(create_app(data_dir), raise_server_exceptions=False) as restarted:
        state = restarted.app.state.app_state
        after_restart = build_report_prompt_context(
            state.db,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
        )
        assert after_restart.org_intro == ""


def test_strategic_refresh_never_sends_revoked_document_or_generated_dna_to_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    data_dir = tmp_path / "data"
    with TestClient(create_app(data_dir), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, owner_user_id, client_id = _create_workspace_and_client(client)
        db = client.app.state.app_state.db
        source_id = _seed_public_document(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
        )
        db.execute(
            "UPDATE v2_documents SET preview_text = ?, doc_index_text = ? WHERE client_id = ?",
            (STRATEGIC_SECRET, STRATEGIC_SECRET, client_id),
        )
        _seed_generated_dna(db, client_id, STRATEGIC_SECRET, module_key="team_intro")
        _create_task(client, client_id)
        db.execute(
            "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
            (now_iso(), source_id),
        )

        captured: list[dict[str, object]] = []

        def capture_context(*, context_pack: dict[str, object], limit: int) -> dict[str, object]:
            captured.append(context_pack)
            return {"insights": []}

        client.app.state.app_state.ai.generate_strategic_insights = capture_context
        response = client.post(
            "/api/v1/strategic/thoughts/refresh",
            json={"clientId": client_id, "limit": 8},
        )
        assert response.status_code == 200, response.text
        assert STRATEGIC_SECRET not in json.dumps(captured, ensure_ascii=False)

    with TestClient(create_app(data_dir), raise_server_exceptions=False) as restarted:
        captured_after_restart: list[dict[str, object]] = []

        def capture_after_restart(*, context_pack: dict[str, object], limit: int) -> dict[str, object]:
            captured_after_restart.append(context_pack)
            return {"insights": []}

        restarted.app.state.app_state.ai.generate_strategic_insights = capture_after_restart
        response = restarted.post(
            "/api/v1/strategic/thoughts/refresh",
            json={"clientId": client_id, "limit": 8},
        )
        assert response.status_code == 200, response.text
        assert STRATEGIC_SECRET not in json.dumps(captured_after_restart, ensure_ascii=False)
